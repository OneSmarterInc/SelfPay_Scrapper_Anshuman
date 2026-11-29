"""Queue extra directory URLs behind an existing Clearprice Apify crawl."""

import argparse
import asyncio
import csv
import json
import re
import sqlite3
import time
import zipfile
from collections import defaultdict
from pathlib import Path

import httpx

from clearprice.cloud.plan import batches, public_url
from clearprice.cloud.store import Ledger, RunnerLock

TERMINAL_BATCHES = {"downloaded", "failed", "submission_rejected", "output_error"}
END_STATES = {"finished", "needs_attention"}


def prepare(ledger, parent, archive, output):
    job = ledger.job(parent)
    owners = {r["record_id"]: r for entry in job["manifest"]["entries"] for r in entry["records"]}
    primary = {entry["url"] for entry in job["manifest"]["entries"]}
    with zipfile.ZipFile(archive) as source:
        urls = {
            public_url(row["url"])
            for name in source.namelist()
            if name.endswith(".json")
            for row in json.loads(source.read(name))["startUrls"]
        }
    if not primary <= urls:
        raise ValueError("The archive does not contain the full primary URL set.")
    extra = urls - primary
    by_url = defaultdict(dict)
    records = json.loads((ledger.folder.parent / "directory.json").read_text(encoding="utf-8-sig"))[
        "records"
    ]
    for record in records:
        owner = owners.get(record["id"])
        if owner is None:
            continue
        for value in record["source"].values():
            for link in re.findall(r"""https?://[^\s<>"')]+""", str(value)):
                for match in {link, link.rstrip(";,")} & extra:
                    by_url[match][record["id"]] = owner
    unmapped = extra - by_url.keys()
    if unmapped:
        raise ValueError(f"{len(unmapped)} URLs cannot be matched to original source records.")
    entries = [{"url": url, "records": list(by_url[url].values())} for url in sorted(extra)]
    output.mkdir(parents=True, exist_ok=True)
    manifest = {
        "campaign": f"additional-source-links-after-{parent}",
        "parent": parent,
        "source_sha256": job["manifest"]["source_sha256"],
        "source_records": len({r["record_id"] for e in entries for r in e["records"]}),
        "unique_primary_urls": len(entries),
        "entries": entries,
    }
    (output / "candidates.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    with zipfile.ZipFile(
        output / "candidate_batches_of_100.zip", "w", zipfile.ZIP_DEFLATED
    ) as target:
        for number, batch in enumerate(batches(manifest), 1):
            target.writestr(
                f"batch_{number:03}.json",
                json.dumps({"startUrls": [{"url": e["url"]} for e in batch]}, ensure_ascii=False),
            )
    return manifest


def covered_urls(ledger, parent):
    covered = set()
    for _, _, item in ledger.items(parent):
        debug = item.get("#debug") or {}
        status = debug.get("statusCode") or 200
        if item.get("error") or item.get("#error") or (isinstance(status, int) and status >= 400):
            continue
        if not item.get("local_prices") and not str(item.get("content") or "").strip():
            continue
        if re.search(
            r"^(?:404\b|access denied\b|page not found\b|just a moment\b|verify you are human\b)",
            str(item.get("title") or "").strip(),
            re.I,
        ):
            continue
        for url in (
            item.get("requestedUrl") or debug.get("url"),
            item.get("url") or debug.get("loadedUrl"),
        ):
            if url:
                covered.add(url)
    return covered


def related_jobs(ledger, parent):
    with ledger.db() as db:
        return [
            job
            for row in db.execute("SELECT body FROM jobs")
            if (job := json.loads(row[0]))["id"] == parent or job.get("followup_of") == parent
        ]


def coverage(ledger, candidates, output):
    jobs = related_jobs(ledger, candidates["parent"])
    requested = defaultdict(dict)
    covered = set()
    attempts = defaultdict(int)
    for entries in [candidates["entries"], *(job["manifest"]["entries"] for job in jobs)]:
        for entry in entries:
            requested[entry["url"]].update((r["record_id"], r) for r in entry["records"])
    for job in jobs:
        covered.update(covered_urls(ledger, job["id"]))
        for batch in ledger.list_batches(job["id"]):
            for entry in batch["entries"]:
                url = entry["url"]
                requested[url].update((r["record_id"], r) for r in entry["records"])
                if batch.get("run_id") or batch.get("kind") == "local":
                    attempts[url] += 1
    remaining = [
        {"url": url, "records": list(owners.values())}
        for url, owners in sorted(requested.items())
        if url not in covered
    ]
    tmp = output / "coverage.tmp"
    with tmp.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["URL", "Status", "Fetch attempts", "Source record IDs"])
        for url, owners in sorted(requested.items()):
            status = (
                "Usable content"
                if url in covered
                else "Unresolved"
                if attempts[url]
                else "Awaiting fetch"
            )
            writer.writerow([url, status, attempts[url], ", ".join(sorted(owners))])
    tmp.replace(output / "coverage.csv")
    return jobs, remaining, len(requested)


def prepare_recovery(ledger, parent, entries, round_number=None):
    from clearprice.cloud.discovery import document_kind

    original = ledger.job(parent)
    documents = [e for e in entries if document_kind(e["url"])]
    cloud = [e for e in entries if not document_kind(e["url"])]
    label = "timed-out-batches" if round_number is None else f"coverage-recovery-{round_number}"
    manifest = {
        "campaign": f"{label}-{parent}",
        "source_sha256": original["manifest"]["source_sha256"],
        "source_records": len({r["record_id"] for e in entries for r in e["records"]}),
        "unique_primary_urls": len(entries),
        "entries": cloud,
    }
    snapshot = dict(
        original["snapshot"], batch_max=min(25, original["snapshot"]["batch_max"]), pilot_size=None
    )
    key = ledger.prepare(manifest, snapshot, original["config"])
    ledger.update_job(
        key,
        followup_of=parent,
        coverage_round=round_number,
        timeout_recovery=round_number is None,
        recovery_documents=documents,
        pilot_approved=True,
    )
    finish_recovery_documents(ledger, key)
    return key


def finish_recovery_documents(ledger, key):
    from clearprice.cloud.discovery import add_batch, read_document

    job = ledger.job(key)
    saved = {
        e["url"] for b in ledger.list_batches(key) if b.get("kind") == "local" for e in b["entries"]
    }
    for entry in job.get("recovery_documents", []):
        if entry["url"] in saved:
            continue
        try:
            item = asyncio.run(read_document(entry["url"], entry["url"]))
        except Exception as exc:
            item = {
                "requestedUrl": entry["url"],
                "error": f"{type(exc).__name__}: document unavailable",
            }
        add_batch(ledger, key, [entry], "bulk", local=True, item=item)
    if not job["manifest"]["entries"]:
        ledger.update_job(key, phase="bulk", status="finished")


def start_bulk(client, key):
    session = client.get("/api/session")
    session.raise_for_status()
    response = client.post(
        f"/api/apify/jobs/{key}/bulk",
        json={"confirm_paid": True},
        headers={"x-app-token": session.json()["token"]},
    )
    response.raise_for_status()


def reconcile(ledger, candidates, output, client):
    parent = candidates["parent"]
    while True:
        try:
            response = client.get("/api/apify/portal")
            response.raise_for_status()
        except httpx.HTTPError:
            time.sleep(60)
            continue
        status = response.json()
        jobs, remaining, total = coverage(ledger, candidates, output)
        print(f"Coverage: {total - len(remaining)}/{total} usable URLs.", flush=True)
        if not remaining:
            return
        if not status["running"] and status["configured"]:
            rounds = [job for job in jobs if job.get("coverage_round")]
            pending_round = next((job for job in rounds if job["status"] == "prepared"), None)
            if pending_round:
                key = pending_round["id"]
                with RunnerLock(ledger.folder):
                    finish_recovery_documents(ledger, key)
                if ledger.job(key)["status"] == "prepared":
                    start_bulk(client, key)
            elif all(
                job["status"] in END_STATES
                and all(b["state"] in TERMINAL_BATCHES for b in ledger.list_batches(job["id"]))
                for job in jobs
            ):
                if len(rounds) >= 2:
                    print(
                        "Recovery attempts finished. Remaining gaps are in coverage.csv.",
                        flush=True,
                    )
                    return
                with RunnerLock(ledger.folder):
                    key = prepare_recovery(ledger, parent, remaining, len(rounds) + 1)
                if ledger.job(key)["status"] == "prepared":
                    start_bulk(client, key)
        time.sleep(60)


def primary_finished(ledger, parent):
    job = ledger.job(parent)
    centers = job.get("crawl_state", {}).get("centers", {})
    return (
        job.get("phase") == "bulk"
        and job["status"] in END_STATES
        and len(centers) == job["manifest"]["unique_primary_urls"]
        and all(c.get("stop_reason") for c in centers.values())
        and all(b["state"] in TERMINAL_BATCHES for b in ledger.list_batches(parent))
    )


def missing_from_timeouts(ledger, parent, covered):
    owners = defaultdict(dict)
    for batch in ledger.list_batches(parent):
        if batch.get("remote_status") == "TIMED-OUT":
            for entry in batch["entries"]:
                if entry["url"] not in covered:
                    owners[entry["url"]].update((r["record_id"], r) for r in entry["records"])
    return [
        {"url": url, "records": list(records.values())} for url, records in sorted(owners.items())
    ]


def stage_timeouts(ledger, parent):
    if not primary_finished(ledger, parent):
        return None
    existing = next((j for j in related_jobs(ledger, parent) if j.get("timeout_recovery")), None)
    if existing:
        key = existing["id"]
        if existing["status"] == "prepared":
            finish_recovery_documents(ledger, key)
        if ledger.job(key)["status"] in END_STATES and all(
            b["state"] in TERMINAL_BATCHES for b in ledger.list_batches(key)
        ):
            return ""
        return key
    remaining = missing_from_timeouts(ledger, parent, covered_urls(ledger, parent))
    return prepare_recovery(ledger, parent, remaining) if remaining else ""


def stage(ledger, candidates):
    parent = candidates["parent"]
    if not primary_finished(ledger, parent):
        return None
    jobs = related_jobs(ledger, parent)
    existing = next(
        (j for j in jobs if j["manifest"].get("campaign") == candidates["campaign"]), None
    )
    if existing:
        return existing["id"], existing["manifest"]["unique_primary_urls"]
    covered = set().union(*(covered_urls(ledger, job["id"]) for job in jobs))
    entries = [e for e in candidates["entries"] if e["url"] not in covered]
    if not entries:
        return "", 0
    manifest = dict(
        candidates,
        entries=entries,
        unique_primary_urls=len(entries),
        source_records=len({r["record_id"] for e in entries for r in e["records"]}),
    )
    job = ledger.job(parent)
    snapshot = dict(
        job["snapshot"], batch_max=min(100, job["snapshot"]["batch_max"]), pilot_size=None
    )
    key = ledger.prepare(manifest, snapshot, job["config"])
    if ledger.job(key)["status"] == "prepared":
        ledger.update_job(key, pilot_approved=True, followup_of=parent)
    return key, len(entries)


def wait_and_start(ledger, output, portal):
    candidates = json.loads((output / "candidates.json").read_text(encoding="utf-8"))
    next_report = 0
    with httpx.Client(base_url=portal, timeout=30, trust_env=False) as client:
        while True:
            if time.monotonic() >= next_report:
                _, remaining, total = coverage(ledger, candidates, output)
                print(
                    f"Coverage while waiting: {total - len(remaining)}/{total} usable URLs.",
                    flush=True,
                )
                next_report = time.monotonic() + 120
            result = None
            retry_key = None
            try:
                response = client.get("/api/apify/portal")
                response.raise_for_status()
                status = response.json()
                if status["configured"] and not status["running"]:
                    with RunnerLock(ledger.folder):
                        retry_key = stage_timeouts(ledger, candidates["parent"])
                        if retry_key == "":
                            result = stage(ledger, candidates)
            except (httpx.HTTPError, ValueError, sqlite3.Error):
                pass  # The portal or its ledger may be busy or temporarily unavailable.
            if retry_key and ledger.job(retry_key)["status"] == "prepared":
                start_bulk(client, retry_key)
                print(f"Timed-out URL recovery accepted by the portal: {retry_key}.", flush=True)
            if result is not None:
                key, count = result
                print(f"Final queue: {count} extra URLs, job {key or 'none'}.", flush=True)
                if key and ledger.job(key)["status"] == "prepared":
                    start_bulk(client, key)
                    print("Follow-up accepted by the portal.", flush=True)
                reconcile(ledger, candidates, output, client)
                return
            time.sleep(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--parent")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--wait-and-start", action="store_true")
    args = parser.parse_args()
    ledger = Ledger(args.data)
    if args.wait_and_start:
        print("Follow-up queued. Waiting for the primary crawl to finish.", flush=True)
        wait_and_start(ledger, args.output, "http://127.0.0.1:8765")
    else:
        if not args.parent or not args.archive:
            parser.error("--parent and --archive are required to prepare candidates")
        manifest = prepare(ledger, args.parent, args.archive, args.output)
        print(
            f"Prepared {manifest['unique_primary_urls']} URLs in {len(batches(manifest))} candidate batches."
        )
