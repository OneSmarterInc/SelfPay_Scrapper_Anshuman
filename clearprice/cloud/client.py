"""Server-only Apify transport. Only safe reads retry automatically."""

import json
import os
import random
import time
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

import httpx

from clearprice.cloud.actor import defaults, input_payload
from clearprice.cloud.plan import ACTOR_ID, LEGACY_ACTOR_ID, digest

BASE = "https://api.apify.com/v2"
TERMINAL = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}


def micros(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("USD amounts must be finite and nonnegative")
    return int((amount * 1000000).to_integral_value(rounding=ROUND_CEILING))


def load_environment(root):
    path = Path(root) / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.startswith("APIFY_"):
                os.environ.setdefault(key, value.strip().strip("\"'"))


def settings(root):
    load_environment(root)
    cfg = dict(
        concurrency=int(os.getenv("APIFY_CONCURRENCY", "5")),
        budget=micros(os.getenv("APIFY_BUDGET_USD", "30")),
        reserve=micros(os.getenv("APIFY_RESERVE_USD", "3")),
        run_cap=micros(os.getenv("APIFY_RUN_CAP_USD", "0")),
        memory_mb=int(os.getenv("APIFY_MEMORY_MB", "2048")),
        timeout_secs=int(os.getenv("APIFY_TIMEOUT_SECS", "0")),
    )
    if not 1 <= cfg["concurrency"] <= 32:
        raise ValueError("APIFY_CONCURRENCY must be between 1 and 32; account limits may reduce it")
    if not 0 < cfg["budget"] <= 30000000 or not 0 < cfg["reserve"] < cfg["budget"]:
        raise ValueError("Budget must be at most $30 with a positive reserve below the budget")
    if not 0 <= cfg["run_cap"] <= cfg["budget"] - cfg["reserve"]:
        raise ValueError("Run charge cap must fit within budget minus reserve")
    if cfg["memory_mb"] not in (128, 256, 512, 1024, 2048, 4096):
        raise ValueError("APIFY_MEMORY_MB must be 128, 256, 512, 1024, 2048 or 4096")
    if cfg["timeout_secs"] != 0 and not 60 <= cfg["timeout_secs"] <= 3600:
        raise ValueError("Run timeout must be 0 (unlimited) or 60–3600 seconds")
    return cfg


class ApiError(RuntimeError):
    def __init__(self, status=None):
        self.status = status
        super().__init__(
            "Apify request failed"
            + (f" (HTTP {status})" if status else " (connection/response error)")
        )
        if status == 403:
            self.args = (
                str(self)
                + ": access denied. Check the token permissions for this actor and your Apify account access.",
            )


class Client:
    def __init__(self, token=None, transport=None, sleep=time.sleep):
        self.token = token or os.getenv("APIFY_API_TOKEN", "")
        self.http = httpx.Client(
            base_url=BASE,
            headers={"Authorization": "Bearer " + self.token} if self.token else {},
            timeout=30,
            follow_redirects=False,
            transport=transport,
        )
        self.sleep = sleep

    def close(self):
        self.http.close()

    def request(self, method, path, **kwargs):
        for attempt in range(4 if method == "GET" else 1):
            try:
                r = self.http.request(method, path, **kwargs)
                if r.status_code < 400:
                    try:
                        return r.json()
                    except ValueError:
                        raise ApiError() from None
                status = r.status_code
            except httpx.HTTPError:
                status = None
            if (
                method != "GET"
                or attempt == 3
                or status not in (None, 408, 429, 500, 502, 503, 504)
            ):
                raise ApiError(status) from None
            self.sleep(min(30, 2**attempt + random.random()))
        raise ApiError()

    def data(self, path, **kwargs):
        return self.request("GET", path, **kwargs)["data"]

    def inspect(self, actor_id=ACTOR_ID):
        if actor_id not in (ACTOR_ID, LEGACY_ACTOR_ID):
            raise ValueError("Unsupported actor")
        actor = self.data("/acts/" + actor_id)
        build = self.data("/acts/" + actor_id + "/builds/default")
        schema = build["inputSchema"]
        if isinstance(schema, str):
            schema = json.loads(schema)
        maximum = schema["properties"]["startUrls"].get("maxItems")
        if maximum is not None and (type(maximum) is not int or maximum < 1):
            raise ValueError("Actor does not publish a verifiable startUrls maximum")
        current = datetime.now(timezone.utc).isoformat()
        prices = [p for p in (actor.get("pricingInfos") or []) if p.get("startedAt", "") <= current]
        price = max(prices, key=lambda p: p.get("startedAt", "")) if prices else None
        if actor.get("id") != actor_id:
            raise ValueError("Actor identity changed")
        if actor_id == ACTOR_ID:
            if price and price.get("pricingModel") not in ("FREE", "PAY_PER_USAGE"):
                raise ValueError("Official actor billing model changed; review before paying")
            required = {"startUrls", "pageFunction", "proxyConfiguration"}
            if not required.issubset(schema["properties"]):
                raise ValueError("Official actor input contract changed")
            return dict(
                actor_id=actor_id,
                actor_name="apify/web-scraper",
                build_id=build["id"],
                build=build["buildNumber"],
                schema_max_urls=maximum,
                batch_max=min(100, maximum or 100),
                pilot_size=min(10, maximum or 10),
                input_schema=schema,
                input_defaults=defaults(),
                pricing_model="PAY_PER_USAGE",
                pricing_fingerprint=digest(price or {"pricingModel": "PAY_PER_USAGE"}),
                checked_at=current,
            )
        if maximum is None or not price or price.get("pricingModel") != "PAY_PER_EVENT":
            raise ValueError("Actor identity or billing model changed; review before paying")
        if price.get("isPPEPlatformUsagePaidByUser"):
            raise ValueError("Platform costs are no longer included; review budget assumptions")
        events = price.get("pricingPerEvent", {}).get("actorChargeEvents", {})
        if not events or any("eventPriceUsd" not in e for e in events.values()):
            raise ValueError("Missing event prices; paid scheduling is disabled")
        rates = {k: micros(v["eventPriceUsd"]) for k, v in events.items()}
        return dict(
            actor_id=actor["id"],
            build_id=build["id"],
            build=build["buildNumber"],
            schema_max_urls=maximum,
            batch_max=min(10, maximum),
            input_schema=schema,
            pricing_model="PAY_PER_EVENT",
            event_rates_microusd=rates,
            pricing_fingerprint=digest(price),
            checked_at=current,
        )

    def account_limits(self):
        if not self.token:
            raise ValueError("Set APIFY_API_TOKEN in the server environment or local .env")
        data = self.data("/users/me/limits")
        limits = data["limits"]
        current = data["current"]
        jobs = int(limits["maxConcurrentActorJobs"]) - int(current["activeActorJobCount"])
        memory = float(limits["maxActorMemoryGbytes"]) - float(current["actorMemoryGbytes"])
        return dict(
            max_runs=int(limits["maxConcurrentActorJobs"]),
            active_runs=int(current["activeActorJobCount"]),
            available_runs=max(0, jobs),
            available_memory_gb=max(0, memory),
            max_memory_gb=float(limits["maxActorMemoryGbytes"]),
            monthly_usage_limit_usd=limits.get("maxMonthlyUsageUsd"),
            usage_cycle_end=data.get("monthlyUsageCycle", {}).get("endAt"),
        )

    def slots(self, cfg):
        limits = self.account_limits()
        if cfg.get("account_budget_cycle_end"):
            end = limits.get("usage_cycle_end")
            ceiling = limits.get("monthly_usage_limit_usd")
            if (
                end != cfg["account_budget_cycle_end"]
                or not isinstance(ceiling, (int, float))
                or not 0 < ceiling <= cfg["budget"] / 1_000_000
            ):
                return 0
        return min(
            limits["available_runs"], int(limits["available_memory_gb"] * 1024 // cfg["memory_mb"])
        )

    def start(self, urls, snapshot, cfg):
        if not self.token:
            raise ValueError("APIFY_API_TOKEN is not configured")
        actor = snapshot.get("actor_id", LEGACY_ACTOR_ID)
        payload = input_payload(urls, snapshot)
        if actor == ACTOR_ID and cfg["memory_mb"] < 1024:
            raise ValueError(
                "Browser actor needs at least 1024 MB; prepare a new plan with APIFY_MEMORY_MB=2048"
            )
        params = {
            "build": snapshot["build"],
            "memory": cfg["memory_mb"],
            "timeout": cfg["timeout_secs"],
            "restartOnError": "false",
            "waitForFinish": 0,
        }
        if cfg.get("run_cap", 0) > 0 and not cfg.get("account_budget_cycle_end"):
            params["maxTotalChargeUsd"] = str(Decimal(cfg["run_cap"]) / 1_000_000)
        return self.request("POST", "/acts/" + actor + "/runs", json=payload, params=params).get(
            "data", {}
        )


def charge(run):
    """Use reported event billing, never assume missing billing means a free run."""
    # Apify documents this as the owner's total charge, including applicable usage/events.
    if run.get("usageTotalUsd") is not None:
        return micros(run["usageTotalUsd"])
    pricing = run.get("pricingInfo") or {}
    if pricing.get("pricingModel") != "PAY_PER_EVENT" or pricing.get(
        "isPPEPlatformUsagePaidByUser"
    ):
        return None
    rates = pricing.get("pricingPerEvent", {}).get("actorChargeEvents", {})
    counts = run.get("chargedEventCounts")
    if not isinstance(counts, dict) or not counts or any(k not in rates for k in counts):
        return None
    event_total = sum(micros(rates[k]["eventPriceUsd"]) * int(count) for k, count in counts.items())
    # usageTotalUsd may include the same events; never add the same charge twice.
    totals = [event_total]
    if run.get("usageTotalUsd") is not None:
        totals.append(micros(run["usageTotalUsd"]))
    if run.get("eventUsage") and all(
        isinstance(v, (int, float)) for v in run["eventUsage"].values()
    ):
        totals.append(sum(micros(v) for v in run["eventUsage"].values()))
    return max(totals)
