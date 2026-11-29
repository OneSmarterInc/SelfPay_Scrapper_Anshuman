"""Bounded remote orchestration with fail-closed submission and billing recovery."""

import time

from clearprice.cloud.actor import input_payload
from clearprice.cloud.client import TERMINAL, ApiError, charge
from clearprice.cloud.plan import LEGACY_ACTOR_ID, digest
from clearprice.cloud.store import now


class Runner:
    def __init__(self, ledger, client):
        self.ledger = ledger
        self.client = client

    def require_pilot(self, job, phase):
        if phase == "bulk" and (
            not job.get("pilot_approved")
            or (job.get("crawl_mode") and not job.get("crawl_pilot_complete"))
        ):
            raise ValueError(
                "Pilot results and billing must be reviewed and approved before bulk execution."
            )

    def preflight(self, key, phase):
        job = self.ledger.job(key)
        self.require_pilot(job, phase)
        if not self.client.token:
            raise ValueError("APIFY_API_TOKEN is not configured")
        saved = job["snapshot"]
        current = self.client.inspect(saved.get("actor_id", LEGACY_ACTOR_ID))
        if any(
            current[k] != saved[k] for k in ("build_id", "pricing_fingerprint", "schema_max_urls")
        ):
            raise ValueError(
                "Actor build, schema or pricing changed since preparation; review and prepare a new campaign"
            )
        self.ledger.recover_unknown(key)
        self.ledger.update_job(key, status="running", phase=phase)
        return job

    def submit(self, batch, job):
        if not self.ledger.reserve(batch, job["config"]):
            return "budget"
        try:
            run = self.client.start(
                [e["url"] for e in batch["entries"]], job["snapshot"], job["config"]
            )
            if not isinstance(run, dict) or not isinstance(run.get("id"), str):
                raise ApiError()
        except ApiError as exc:
            # Even a timeout can mean Apify accepted the paid run. Do not resend it.
            if exc.status == 429:
                retries = batch.get("retry_count", 0) + 1
                self.ledger.update_batch(
                    batch["id"],
                    state="pending" if retries < 4 else "submission_rejected",
                    cap=0,
                    retry_count=retries,
                    retry_at=time.time() + min(120, 5 * 2**retries),
                    error=str(exc),
                )
            elif exc.status and 400 <= exc.status < 500 and exc.status not in (408,):
                self.ledger.update_batch(
                    batch["id"],
                    state="submission_rejected",
                    cap=0,
                    actual=0,
                    settled=1,
                    error=str(exc),
                )
            else:
                self.ledger.update_batch(
                    batch["id"],
                    state="submission_unknown",
                    error="Submission response uncertain. Attach its verified run ID; never resubmit blindly.",
                )
            self.ledger.event(job["id"], "Submission requires attention: " + batch["id"])
            return "blocked"
        self.ledger.update_batch(
            batch["id"],
            state="running",
            run_id=run["id"],
            remote_status=run.get("status", "READY"),
            error="",
        )
        self.ledger.event(job["id"], "Started " + batch["id"] + " / run " + run["id"])
        return "started"

    def poll(self, batch, job):
        run = self.client.data("/actor-runs/" + batch["run_id"])
        if run.get("actId") != job["snapshot"].get("actor_id", LEGACY_ACTOR_ID):
            raise ValueError("Run actor identity mismatch")
        cost = charge(run)
        terminal = run["status"] in TERMINAL
        changes = dict(
            remote_status=run["status"],
            dataset_id=run.get("defaultDatasetId"),
            actual=max(batch.get("actual") or 0, cost) if cost is not None else batch.get("actual"),
            settled=int(terminal and cost is not None),
        )
        if terminal:
            changes["state"] = (
                ("downloaded" if run["status"] == "SUCCEEDED" else "failed")
                if batch.get("download_complete")
                else ("downloading" if run.get("defaultDatasetId") else "failed")
            )
            if cost is None:
                changes["state"] = "billing_pending"
            if run["status"] != "SUCCEEDED":
                changes["error"] = "Remote run " + run["status"] + "; no automatic paid retry"
        self.ledger.update_batch(batch["id"], **changes)
        if terminal and run.get("defaultDatasetId"):
            current = next(b for b in self.ledger.list_batches(job["id"]) if b["id"] == batch["id"])
            self.download(current, run["status"])
        elif terminal and run["status"] == "SUCCEEDED":
            self.ledger.update_batch(
                batch["id"], state="output_error", error="Run succeeded without a dataset ID"
            )

    def download(self, batch, remote_status):
        if batch.get("download_complete"):
            return
        data = self.client.data("/datasets/" + batch["dataset_id"])
        total = int(data["itemCount"])
        if total > 100000:
            raise ValueError("Unexpected dataset size; review output before downloading")
        offset = batch["offset"]
        while offset < total:
            items = self.client.request(
                "GET",
                "/datasets/" + batch["dataset_id"] + "/items",
                params={"offset": offset, "limit": 100, "format": "json", "clean": "false"},
            )
            if (
                not isinstance(items, list)
                or not items
                or any(not isinstance(i, dict) for i in items)
            ):
                raise ValueError(
                    "Unexpected dataset shape or incomplete page; stored offsets preserved"
                )
            self.ledger.store_items(batch, items)
            offset += len(items)
        state = (
            ("downloaded" if remote_status == "SUCCEEDED" else "failed")
            if batch["settled"]
            else "billing_pending"
        )
        self.ledger.update_batch(
            batch["id"], state=state, download_complete=True, item_count=total, retrieved_at=now()
        )

    def tick(self, key, phase, allow_submit=True):
        can_submit = allow_submit if callable(allow_submit) else lambda: allow_submit
        job = self.ledger.job(key)
        if can_submit():
            self.require_pilot(job, phase)

        def selected(batch):
            return (
                phase == "bulk"
                or batch["position"] == 0
                or (job.get("crawl_mode") and batch.get("crawl_phase") == "pilot")
            )

        for batch in self.ledger.list_batches(key):
            if not selected(batch):
                continue
            if batch["state"] in ("running", "downloading", "billing_pending"):
                try:
                    self.poll(batch, job)
                except (ApiError, ValueError) as exc:
                    self.ledger.update_batch(batch["id"], error=str(exc))
                    self.ledger.event(
                        key, "Polling/download deferred: " + batch["id"] + "; " + str(exc)
                    )
        from clearprice.cloud.discovery import advance

        discovery_more = (
            advance(self.ledger, key, phase, allow_schedule=can_submit())
            if job.get("crawl_mode")
            else False
        )
        rows = [b for b in self.ledger.list_batches(key) if selected(b)]
        unknown = any(b["state"] in ("submitting", "submission_unknown") for b in rows)
        active = sum(b["state"] in ("running", "downloading", "billing_pending") for b in rows)
        if unknown:
            self.ledger.update_job(key, status="needs_reconciliation")
            return bool(active)
        pending = [b for b in rows if b["state"] == "pending"]
        retry_enabled = phase == "bulk" and job["config"].get("retry_timeouts_as_slots_open")
        if can_submit() and (pending or retry_enabled):
            free = max(0, job["config"]["concurrency"] - active)
            slots = min(free, self.client.slots(job["config"])) if free else 0
            if slots and retry_enabled and can_submit():
                from clearprice.cloud.timeout_retry import next_timeout_retry

                retry = next_timeout_retry(self.ledger, key, rows)
                pending = [batch for batch in pending if not batch.get("early_retry_of")]
                if retry:
                    pending.insert(0, retry)
            for batch in pending[:slots]:
                if not can_submit():
                    break
                if batch.get("retry_at", 0) > time.time():
                    continue
                outcome = self.submit(batch, job)
                if outcome == "budget":
                    self.ledger.update_job(key, status="budget_stopped")
                    return any(
                        b["state"] in ("running", "downloading", "billing_pending")
                        for b in self.ledger.list_batches(key)
                    )
                if outcome == "blocked":
                    return True
        rows = [b for b in self.ledger.list_batches(key) if selected(b)]
        if not discovery_more and all(
            b["state"] in ("downloaded", "failed", "submission_rejected", "output_error")
            for b in rows
        ):
            self.ledger.update_job(
                key,
                status="needs_attention"
                if any(b["state"] != "downloaded" for b in rows)
                else ("pilot_review" if phase == "pilot" else "finished"),
            )
            return False
        return True

    def attach(self, key, batch_id, run_id):
        batch = next((b for b in self.ledger.list_batches(key) if b["id"] == batch_id), None)
        if not batch or batch["state"] != "submission_unknown":
            raise ValueError("Only an uncertain submission can be attached")
        run = self.client.data("/actor-runs/" + run_id)
        job = self.ledger.job(key)
        if (
            run.get("actId") != job["snapshot"].get("actor_id", LEGACY_ACTOR_ID)
            or run.get("buildId") != job["snapshot"]["build_id"]
        ):
            raise ValueError("Actor/build does not match the prepared batch")
        if run.get("startedAt", "") < batch["submitted_at"]:
            raise ValueError("Run predates this submission")
        original = self.client.request(
            "GET", "/key-value-stores/" + run["defaultKeyValueStoreId"] + "/records/INPUT"
        )
        expected = input_payload([e["url"] for e in batch["entries"]], job["snapshot"])
        if digest(original) != digest(expected):
            raise ValueError("Run input does not match the exact batch")
        self.ledger.update_batch(batch_id, run_id=run_id, state="running", error="")
        self.ledger.event(
            key, "Attached manually verified run " + run_id + "; no new run submitted"
        )
