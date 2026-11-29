import json

import httpx
import pytest
from test_apify import setup

from clearprice.cloud.actor import defaults, input_payload
from clearprice.cloud.adapter import import_job
from clearprice.cloud.client import Client, charge
from clearprice.cloud.plan import ACTOR_ID
from clearprice.cloud.runner import Runner
from clearprice.directory.importer import parse_directory
from clearprice.directory.store import Store


def snapshot():
    return dict(
        actor_id=ACTOR_ID,
        actor_name="apify/web-scraper",
        batch_max=100,
        pilot_size=10,
        schema_max_urls=None,
        build="3.0.28",
        build_id="official-build",
        pricing_fingerprint="usage",
        pricing_model="PAY_PER_USAGE",
        input_defaults=defaults(),
    )


def test_official_schema_has_no_maximum_and_accepts_100_urls(tmp_path):
    _, _, cfg, _ = setup(tmp_path)
    cfg["memory_mb"] = 2048
    seen = []
    schema = {
        "properties": {
            "startUrls": {"type": "array"},
            "pageFunction": {"type": "string"},
            "proxyConfiguration": {"type": "object"},
        }
    }

    def response(request):
        seen.append(request)
        assert ACTOR_ID in request.url.path
        if request.method == "POST":
            return httpx.Response(201, json={"data": {"id": "official-run"}})
        if request.url.path.endswith("/builds/default"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": "official-build",
                        "buildNumber": "3.0.28",
                        "inputSchema": json.dumps(schema),
                    }
                },
            )
        return httpx.Response(200, json={"data": {"id": ACTOR_ID}})

    client = Client("secret", httpx.MockTransport(response))
    saved = client.inspect()
    assert saved["schema_max_urls"] is None and saved["batch_max"] == 100
    assert saved["pricing_model"] == "PAY_PER_USAGE"
    client.start([f"https://example.com/{i}" for i in range(100)], saved, cfg)
    payload = json.loads(seen[-1].content)
    assert len(payload["startUrls"]) == 100
    assert payload["pageFunction"] == defaults()["pageFunction"]
    assert payload["runMode"] == "PRODUCTION" and payload["proxyConfiguration"] == {
        "useApifyProxy": True
    }
    assert payload["maxPagesPerCrawl"] == payload["maxResultsPerCrawl"] == 100
    assert payload["linkSelector"] == "" and payload["maxConcurrency"] == 4
    assert (
        seen[-1].url.params["memory"] == "2048"
        and seen[-1].url.params["maxTotalChargeUsd"] == "0.1"
    )
    with pytest.raises(ValueError):
        client.start(["https://example.com"] * 101, saved, cfg)
    cfg["memory_mb"] = 128
    with pytest.raises(ValueError, match="1024"):
        client.start(["https://example.com"], saved, cfg)


def test_pilot_ten_then_hundred_no_overlap_and_distinct_from_legacy(tmp_path):
    ledger, old, cfg, _ = setup(tmp_path, 1994)
    manifest = ledger.job(old)["manifest"]
    key = ledger.prepare(manifest, snapshot(), cfg)
    rows = ledger.list_batches(key)
    assert key != old and len(rows) == 21
    assert (
        len(rows[0]["entries"]) == 10
        and len(rows[1]["entries"]) == 100
        and len(rows[-1]["entries"]) == 84
    )
    urls = [e["url"] for b in rows for e in b["entries"]]
    assert len(urls) == len(set(urls)) == 1994
    ledger.update_batch(rows[0]["id"], run_id="existing", state="downloaded")
    assert ledger.prepare(manifest, snapshot(), cfg) == key
    assert ledger.list_batches(key)[0]["run_id"] == "existing"
    assert len(ledger.list_batches(old)) == 200


def test_usage_billing_is_total_without_double_counting():
    assert charge({"actId": ACTOR_ID, "pricingInfo": None}) is None
    assert charge({"actId": ACTOR_ID, "pricingInfo": None, "usageTotalUsd": 0}) == 0
    assert (
        charge({"actId": ACTOR_ID, "usageTotalUsd": 0.03742, "externalChargedTotalUsd": 5}) == 37420
    )
    assert (
        charge(
            {
                "usageTotalUsd": 0.02,
                "pricingInfo": {"pricingModel": "PAY_PER_EVENT"},
                "chargedEventCounts": {"start": 1000},
            }
        )
        == 20000
    )


def test_official_run_billing_and_output_resume(tmp_path):
    ledger, old, cfg, _ = setup(tmp_path, 1)
    key = ledger.prepare(ledger.job(old)["manifest"], snapshot(), cfg)
    first = ledger.list_batches(key)[0]
    ledger.reserve(first, cfg)
    ledger.update_batch(first["id"], run_id="official-run", state="running")

    def response(request):
        if "/actor-runs/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": "official-run",
                        "actId": ACTOR_ID,
                        "status": "SUCCEEDED",
                        "defaultDatasetId": "d",
                        "usageTotalUsd": 0.025,
                    }
                },
            )
        if request.url.path.endswith("/items"):
            return httpx.Response(
                200,
                json=[
                    {
                        "requestedUrl": "https://example.com/0",
                        "url": "https://example.com/0",
                        "html": "<p>Self-pay MRI $399</p>",
                        "#error": False,
                    }
                ],
            )
        return httpx.Response(200, json={"data": {"itemCount": 1}})

    client = Client("secret", httpx.MockTransport(response))
    runner = Runner(ledger, client)
    assert not runner.tick(key, "pilot", False)
    assert ledger.list_batches(key)[0]["state"] == "downloaded"
    assert ledger.summary(key)["money"] == {
        "actual_usd": 0.025,
        "reserved_usd": 0.0,
        "exposure_usd": 0.025,
    }


def test_debug_failure_and_redirect_preserve_source_mapping(tmp_path):
    ledger, old, cfg, _ = setup(tmp_path, 2)
    key = ledger.prepare(ledger.job(old)["manifest"], snapshot(), cfg)
    first = ledger.list_batches(key)[0]
    ledger.update_batch(first["id"], run_id="run", download_complete=True)
    ledger.store_items(
        first,
        [
            {
                "#error": True,
                "#debug": {"url": "https://example.com/0", "statusCode": 500},
                "html": "<p>MRI self pay $99</p>",
            },
            {
                "requestedUrl": "https://example.com/1",
                "url": "https://example.com/pricing",
                "html": "<p>Self-pay MRI $399</p>",
                "#error": False,
                "#debug": {"statusCode": 200},
            },
        ],
    )
    (tmp_path / "directory.json").write_text(
        json.dumps(
            parse_directory(
                "Center or operator,Stable source record ID\nTest Imaging,D-1\nTest Imaging,D-2\n"
            )
        )
    )
    job = import_job(ledger, key, Store(tmp_path))
    assert job["apify_quality"]["missing_urls"] == 1 and job["apify_quality"]["usable_urls"] == 1
    assert any(p["status"] == "error" and p["record_id"] == "D-1" for p in job["pages"])
    assert any(
        p["status"] == "read" and p["record_id"] == "D-2" and p["url"].endswith("/pricing")
        for p in job["pages"]
    )


def test_official_attach_matches_entire_frozen_payload(tmp_path):
    ledger, old, cfg, _ = setup(tmp_path, 1)
    key = ledger.prepare(ledger.job(old)["manifest"], snapshot(), cfg)
    first = ledger.list_batches(key)[0]
    ledger.reserve(first, cfg)
    ledger.recover_unknown(key)
    expected = input_payload([e["url"] for e in first["entries"]], snapshot())

    def response(request):
        if "/actor-runs/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "actId": ACTOR_ID,
                        "buildId": "official-build",
                        "startedAt": "2099-01-01",
                        "defaultKeyValueStoreId": "kv",
                    }
                },
            )
        return httpx.Response(200, json=expected)

    client = Client("secret", httpx.MockTransport(response))
    Runner(ledger, client).attach(key, first["id"], "existing")
    assert ledger.list_batches(key)[0]["run_id"] == "existing"
