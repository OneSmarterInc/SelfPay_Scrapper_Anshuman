"""Session-only credentials and one scheduler for concurrent remote batches."""

import os
import sqlite3
import threading

from clearprice.cloud.client import ApiError, Client, settings
from clearprice.cloud.plan import ACTOR_ID
from clearprice.cloud.runner import Runner
from clearprice.cloud.store import Ledger, RunnerLock


class Portal:
    def __init__(self, root, data):
        self.root = root
        self.data = data
        self._token = ""
        self._guard = threading.Lock()
        self.thread = None
        self.active_job = None
        self.error = ""
        self.phase = "pilot"
        self.pause_requested = threading.Event()

    def credential(self):
        settings(self.root)
        return self._token or os.getenv("APIFY_API_TOKEN", "")

    def configure(self, value):
        if (
            not isinstance(value, str)
            or not 10 <= len(value.strip()) <= 512
            or any(c.isspace() for c in value.strip())
        ):
            raise ValueError("Enter a valid Apify API token.")
        with self._guard:
            if self.thread and self.thread.is_alive():
                raise ValueError("Wait for active batches to finish before changing the token.")
            client = Client(token=value.strip())
            try:
                client.data("/users/me")
            except ApiError:
                raise ValueError(
                    "Token could not be verified. Check the token and internet connection."
                ) from None
            finally:
                client.close()
            self._token = value.strip()

    def prepare_workbook(self, manifest):
        cfg = settings(self.root)
        client = Client(token=self.credential())
        try:
            snapshot = client.inspect()
        finally:
            client.close()
        ledger = Ledger(self.data)
        key = ledger.prepare(manifest, snapshot, cfg, crawl_mode="pricing-first-v1")
        rows = ledger.list_batches(key)
        return dict(
            job_id=key,
            source_records=manifest["source_records"],
            unique_urls=manifest["unique_primary_urls"],
            bulk_size=snapshot["batch_max"],
            pilot_urls=len(rows[0]["entries"]),
            seed_batches=sum(not row.get("crawl_phase") for row in rows),
        )

    def activity(self):
        if not (self.data / "apify" / "jobs.sqlite3").exists():
            return []
        active = self.active_job if self.thread and self.thread.is_alive() else None
        return Ledger(self.data).activity(active, self.pause_requested.is_set())

    def status(self):
        ledger = Ledger(self.data)
        with ledger.db() as db:
            keys = [r["id"] for r in db.execute("SELECT id FROM jobs ORDER BY rowid DESC")]
        jobs = []
        for key in keys:
            job = ledger.job(key)
            if job["snapshot"].get("actor_id", ACTOR_ID) != ACTOR_ID:
                continue
            rows = ledger.list_batches(key)
            first = rows[0]
            summary = ledger.summary(key, job=job, rows=rows)
            summary.update(
                crawl_mode=job.get("crawl_mode", ""),
                crawl_pilot_complete=job.get("crawl_pilot_complete", False),
                crawl_centers=len(job.get("crawl_state", {}).get("centers", {})),
                crawl_finished=sum(
                    bool(c.get("stop_reason"))
                    for c in job.get("crawl_state", {}).get("centers", {}).values()
                ),
                pilot_urls=len(first["entries"]),
                pilot_state=first["state"],
                actor_name=job["snapshot"].get("actor_name", "apify/web-scraper"),
                batch_max=job["snapshot"]["batch_max"],
                concurrency=job["config"]["concurrency"],
                memory_mb=job["config"]["memory_mb"],
                page_workers=job["snapshot"].get("input_defaults", {}).get("maxConcurrency", 4),
                pilot_ready=(not job.get("crawl_mode") or job.get("crawl_pilot_complete"))
                and first["state"] == "downloaded"
                and first["actual"] is not None
                and bool(first.get("item_count")),
                run_cap_usd=None
                if job["config"].get("account_budget_cycle_end") or not job["config"].get("run_cap")
                else job["config"]["run_cap"] / 1000000,
                account_budget_verified=bool(job["config"].get("account_budget_cycle_end")),
                import_ready=any(b.get("download_complete") for b in rows),
            )
            jobs.append(summary)
        return dict(
            configured=bool(self.credential()),
            running=bool(self.thread and self.thread.is_alive()),
            active_job=self.active_job,
            phase=self.phase,
            pause_requested=self.pause_requested.is_set(),
            error=self.error,
            jobs=jobs,
        )

    def capacity(self):
        secret = self.credential()
        if not secret:
            raise ValueError("Connect a token to check account capacity.")
        client = Client(token=secret)
        try:
            return client.account_limits()
        finally:
            client.close()

    def set_concurrency(self, key, value):
        if type(value) is not int or not 1 <= value <= 32:
            raise ValueError("Enter a whole number from 1 to 32. Account limits still apply.")
        with self._guard:
            ledger = Ledger(self.data)
            job = ledger.job(key)
            cfg = dict(job["config"], concurrency=value)
            ledger.update_job(key, config=cfg)
            ledger.event(
                key, f"Batch concurrency set to {value}; active runs are allowed to finish"
            )
        return {"concurrency": value}

    def approve_pilot(self, key):
        with self._guard:
            ledger = Ledger(self.data)
            with RunnerLock(ledger.folder):
                first = ledger.list_batches(key)[0]
                job = ledger.job(key)
                if job.get("crawl_mode") and not job.get("crawl_pilot_complete"):
                    raise ValueError("Complete the discovery pilot before approving bulk.")
                if (
                    first["state"] != "downloaded"
                    or first["actual"] is None
                    or not first.get("item_count")
                ):
                    raise ValueError("Pilot output and billing must be available before approval.")
                ledger.update_job(key, pilot_approved=True)
                ledger.event(
                    key, "Operator confirmed pilot quality and actual billing in the portal"
                )
        return {"pilot_approved": True}

    def pause(self, key):
        with self._guard:
            if not self.thread or not self.thread.is_alive() or key != self.active_job:
                raise ValueError("No active scheduler for this job.")
            self.pause_requested.set()
        return {"status": "pausing", "message": "No new batches; active cloud runs will finish."}

    def start(self, key, phase="pilot"):
        if phase not in ("pilot", "bulk"):
            raise ValueError("Invalid scan phase.")
        with self._guard:
            if self.thread and self.thread.is_alive():
                raise ValueError("An Apify scheduler is already running.")
            secret = self.credential()
            if not secret:
                raise ValueError("Connect your Apify token first.")
            ledger = Ledger(self.data)
            rows = ledger.list_batches(key)
            if not rows:
                raise ValueError("Prepared Apify job not found.")
            if ledger.job(key)["snapshot"].get("actor_id", ACTOR_ID) != ACTOR_ID:
                raise ValueError(
                    "Choose the prepared apify/web-scraper plan; the previous actor is no longer selected."
                )
            if (
                phase == "pilot"
                and not ledger.job(key).get("crawl_mode")
                and rows[0]["state"] in ("downloaded", "failed", "output_error")
            ):
                raise ValueError(
                    "This pilot has finished. Import and review its results before bulk execution."
                )
            lock = RunnerLock(ledger.folder)
            lock.__enter__()
            client = Client(token=secret)
            try:
                runner = Runner(ledger, client)
                first = ledger.list_batches(key)[0]
                retry_rejected = phase == "pilot" and first["state"] == "submission_rejected"
                if retry_rejected and (
                    first.get("run_id") or first.get("cap") or first.get("actual")
                ):
                    raise ValueError("This submission needs reconciliation before retrying.")
                runner.preflight(key, phase)
                if retry_rejected:
                    ledger.event(
                        key,
                        "Operator requested retry after rejected submission: "
                        + first.get("error", ""),
                    )
                    ledger.update_batch(
                        first["id"],
                        state="pending",
                        actual=None,
                        settled=0,
                        error="",
                        retry_count=0,
                        retry_at=0,
                    )
                self.active_job = key
                self.error = ""
                self.phase = phase
                self.pause_requested.clear()
                self.thread = threading.Thread(
                    target=self._work,
                    args=(runner, key, client, lock, phase),
                    daemon=True,
                    name="apify-scheduler",
                )
                self.thread.start()
            except BaseException:
                client.close()
                lock.__exit__()
                raise

    def _work(self, runner, key, client, lock, phase):
        failures = 0
        try:
            while True:
                try:
                    more = runner.tick(
                        key, phase, allow_submit=lambda: not self.pause_requested.is_set()
                    )
                except ApiError as exc:
                    if exc.status not in (None, 408, 429, 500, 502, 503, 504):
                        raise
                    failures += 1
                    delay = min(60, 5 * 2 ** min(failures - 1, 4))
                    self.error = f"Apify connection temporarily unavailable. Retrying saved progress in {delay}s."
                    runner.ledger.update_job(
                        key,
                        status="running",
                        scheduler_retryable=True,
                        scheduler_error_type="ApiError",
                        scheduler_retry_seconds=delay,
                    )
                    runner.ledger.event(key, self.error)
                    threading.Event().wait(delay)
                    continue
                except sqlite3.OperationalError as exc:
                    if (getattr(exc, "sqlite_errorcode", 0) & 255) not in {
                        sqlite3.SQLITE_BUSY,
                        sqlite3.SQLITE_LOCKED,
                    }:
                        raise
                    self.error = "The scan ledger is busy. Retrying saved work shortly."
                    threading.Event().wait(5)
                    continue
                if failures:
                    runner.ledger.update_job(
                        key, scheduler_retryable=False, scheduler_retry_seconds=0
                    )
                    runner.ledger.event(
                        key, "Apify connection recovered; continuing saved batches."
                    )
                failures = 0
                self.error = ""
                if self.pause_requested.is_set():
                    rows = runner.ledger.list_batches(key)
                    active = any(
                        b["state"] in ("running", "downloading", "billing_pending")
                        for b in rows
                        if phase == "bulk" or b["position"] == 0 or b.get("crawl_phase") == "pilot"
                    )
                    if not active:
                        if more:
                            runner.ledger.update_job(key, status="paused")
                        break
                if not more:
                    break
                threading.Event().wait(5)
        except Exception as exc:
            self.error = "Scheduler stopped unexpectedly. Saved progress is retained; check status before resuming."
            runner.ledger.event(key, self.error)
            runner.ledger.update_job(
                key,
                status="needs_attention",
                scheduler_retryable=False,
                scheduler_error_type=type(exc).__name__,
            )
        finally:
            client.close()
            lock.__exit__()
