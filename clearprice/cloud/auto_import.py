"""Import downloaded batches through the portal without submitting cloud runs."""

import argparse
import ctypes
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import httpx

from clearprice.cloud.store import RunnerLock


def inspect(data, key):
    with closing(
        sqlite3.connect(
            (data / "apify/jobs.sqlite3").resolve().as_uri() + "?mode=ro", uri=True, timeout=30
        )
    ) as db:
        job = json.loads(db.execute("SELECT body FROM jobs WHERE id=?", (key,)).fetchone()[0])
        batches = [
            (batch_id, json.loads(body))
            for batch_id, body in db.execute("SELECT id,body FROM batches WHERE job_id=?", (key,))
        ]
        job["_batch_states"] = [
            row[0] for row in db.execute("SELECT state FROM batches WHERE job_id=?", (key,))
        ]
        job["_recent_events"] = [
            row[0]
            for row in db.execute(
                "SELECT message FROM events WHERE job_id=? ORDER BY id DESC LIMIT 6", (key,)
            )
        ]
        job["_active_batches"] = db.execute(
            "SELECT count(*) FROM batches WHERE job_id=? AND state IN ('running','downloading','billing_pending','submitting')",
            (key,),
        ).fetchone()[0]
    saved = data / ("apify-" + key + ".json")
    imported = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {}
    offsets = imported.get("apify_import_offsets", {})
    completed = {batch_id: body for batch_id, body in batches if body.get("download_complete")}
    pending = [
        batch_id
        for batch_id, body in completed.items()
        if batch_id not in offsets or body.get("offset", 0) > offsets[batch_id]
    ]
    return (
        job,
        pending,
        len(completed),
        sum(
            bid in offsets and offsets[bid] >= body.get("offset", 0)
            for bid, body in completed.items()
        ),
    )


def import_ready(client, data, key):
    job, pending, completed, imported = inspect(data, key)
    if pending:
        token = client.get("/api/session").raise_for_status().json()["token"]
        response = client.post("/api/apify/jobs/" + key + "/import", headers={"x-app-token": token})
        response.raise_for_status()
        job, pending, completed, imported = inspect(data, key)
    return job, pending, completed, imported


def recoverable(job):
    states = job.get("_batch_states", [])
    if job.get("status") != "needs_attention" or not any(
        s in {"pending", "running", "downloading", "billing_pending"} for s in states
    ):
        return False
    if any(
        s in {"submitting", "submission_unknown", "submission_rejected", "failed", "output_error"}
        for s in states
    ):
        return False
    if job.get("scheduler_error_type"):
        return bool(job.get("scheduler_retryable"))
    # Compatibility with the already-running portal's older scheduler.
    events = job.get("_recent_events", [])
    return bool(
        events
        and events[0].startswith("Scheduler stopped unexpectedly.")
        and any(
            "Apify request failed (connection/response error)" in e
            or any(f"(HTTP {code})" in e for code in (408, 429, 500, 502, 503, 504))
            for e in events[1:]
        )
    )


def resume_connection_failure(client, data, key, job):
    if not recoverable(job):
        return False
    portal = client.get("/api/apify/portal").raise_for_status().json()
    if portal.get("running") or portal.get("pause_requested") or not portal.get("configured"):
        return False
    # Recheck persisted state after the network request to respect user changes.
    if not recoverable(inspect(data, key)[0]):
        return False
    token = client.get("/api/session").raise_for_status().json()["token"]
    response = client.post(
        "/api/apify/jobs/" + key + "/bulk",
        headers={"x-app-token": token},
        json={"confirm_paid": True},
    )
    response.raise_for_status()
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument(
        "--auto-resume",
        action="store_true",
        help="Resume this authorized job after recoverable connection failures.",
    )
    parser.add_argument("--portal", default="http://127.0.0.1:8765")
    args = parser.parse_args()
    folder = args.data / "apify" / ("auto-import-" + args.job)
    folder.mkdir(exist_ok=True)
    with (
        RunnerLock(folder),
        httpx.Client(base_url=args.portal, timeout=300, trust_env=False) as client,
    ):
        fingerprint = inspect(args.data, args.job)[0]["created_at"]

        def report(**values):
            values.update(
                updated_at=datetime.now(timezone.utc).isoformat(), pid=os.getpid(), job_id=args.job
            )
            temporary = folder / "status.tmp"
            temporary.write_text(json.dumps(values, indent=2), encoding="utf-8")
            temporary.replace(folder / "status.json")

        if os.name == "nt":
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        report(status="watching", imported_batches=0)
        print("Automatic batch importer ready.", flush=True)
        try:
            while True:
                try:
                    if inspect(args.data, args.job)[0]["created_at"] != fingerprint:
                        report(status="stopped", reason="Scan was reset.")
                        return
                    job, pending, completed, imported = import_ready(client, args.data, args.job)
                    if args.auto_resume and resume_connection_failure(
                        client, args.data, args.job, job
                    ):
                        job, pending, completed, imported = inspect(args.data, args.job)
                    terminal = job["status"] in {"completed", "finished", "cancelled"}
                    done = terminal and not pending and not job["_active_batches"]
                    report(
                        status="finished" if done else "watching",
                        scan_status=job["status"],
                        completed_batches=completed,
                        imported_batches=imported,
                        pending_imports=len(pending),
                        automatic_resume=args.auto_resume,
                    )
                    if done:
                        print(
                            f"Importer finished: {imported} batches saved; scan {job['status']}.",
                            flush=True,
                        )
                        return
                except (httpx.HTTPError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
                    # Do not log request headers or credentials. Retrying the import is idempotent.
                    report(status="retrying", error_type=type(exc).__name__)
                time.sleep(2 if "pending" in locals() and pending else 15)
        finally:
            if os.name == "nt":
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)


if __name__ == "__main__":
    main()
