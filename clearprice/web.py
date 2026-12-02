import asyncio
import csv
import io
import json
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from functools import wraps

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from clearprice.directory.comparison import audit_values, describe, signals
from clearprice.directory.exports import MIME, directory_workbook, scan_workbook
from clearprice.directory.importer import parse_directory
from clearprice.directory.matching import FacilityIndex
from clearprice.directory.store import Store, build_proposals, has_numeric_price, missing
from clearprice.directory.workbooks import MAX_SCAN_PROVIDERS, read_file, template, validate_files
from clearprice.imports.routes import router as provider_import_router
from clearprice.paths import DATA_DIR, PROJECT_ROOT, STATIC_DIR
from clearprice.scraping.crawler import canonical, crawl
from clearprice.storage.catalog import read_summary, summarize_job, write_summary
from clearprice.storage.checkpoints import load_snapshot, revision, write_checkpoint, write_snapshot

ROOT = PROJECT_ROOT
DATA = DATA_DIR
DATA.mkdir(exist_ok=True)
JOBS = {}
SAVED_SCANS = {}
CATALOG_TASK = None
TASKS = set()
TOKEN = secrets.token_urlsafe(32)
SAVE_LOCK = threading.RLock()
APIFY_PORTAL = None
APIFY_IMPORT_LOCK = asyncio.Lock()


def apify_portal():
    global APIFY_PORTAL
    from clearprice.cloud.portal import Portal

    if APIFY_PORTAL is None:
        APIFY_PORTAL = Portal(ROOT, DATA)
    return APIFY_PORTAL


def store():
    return Store(DATA)


def save(job):
    with SAVE_LOCK:
        dest = DATA / (job["id"] + ".json")
        write_snapshot(dest, job)
        summary = summarize_job(job)
        SAVED_SCANS[job["id"]] = summary
        try:
            write_summary(dest, summary)
        except OSError:
            pass


def save_checkpoint(job, changed):
    with SAVE_LOCK:
        write_checkpoint(DATA / (job["id"] + ".json"), job, changed)


save.checkpoint = save_checkpoint


async def run_scan(job):
    await crawl(job, save)
    if job["status"] == "paused":
        return

    job["enrichment_status"] = "preparing"
    await asyncio.to_thread(finish_scan, job)


def finish_scan(job):
    try:
        repository = store()
        proposals = build_proposals(job, repository.directory()["records"])
        repository.add_proposals(proposals)
        job["enrichment_status"] = "ready"
        job["proposal_count"] = len(proposals)
    except Exception as exc:
        job["enrichment_status"] = "failed"
        job["warnings"].append("Enrichment proposals could not be saved: " + str(exc))
    save(job)


def restore_catalog(files):
    for file in files:
        try:
            job = load_snapshot(file)
            if job["status"] in ("queued", "running"):
                job["status"] = "paused" if job.get("checkpoint") else "interrupted"
                job["warnings"].append(
                    "The app stopped. Resume from the saved checkpoint."
                    if job.get("checkpoint")
                    else "This older scan has no checkpoint. Start a new scan to retry."
                )
                save(job)
            else:
                summary = summarize_job(job)
                with SAVE_LOCK:
                    if job["id"] not in SAVED_SCANS:
                        SAVED_SCANS[job["id"]] = summary
                        try:
                            write_summary(file, summary)
                        except OSError:
                            pass
        except (OSError, sqlite3.Error, ValueError, KeyError):
            continue


def scan_summaries():
    current = {key: summarize_job(job) for key, job in list(JOBS.items())}
    return sorted(
        (SAVED_SCANS.copy() | current).values(), key=lambda job: job["created_at"], reverse=True
    )


def saved_job(key):
    if key in JOBS:
        return JOBS[key]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key) or key == "directory":
        return None
    try:
        job = load_snapshot(DATA / f"{key}.json")
        return job if job.get("id") == key else None
    except (OSError, sqlite3.Error, ValueError, KeyError):
        return None


def require_catalog():
    if CATALOG_TASK is not None and not CATALOG_TASK.done():
        raise HTTPException(
            409, "Clearprice is restoring saved scan statuses. Try again in a moment."
        )


def scan_in_progress():
    return any(not task.done() for task in TASKS) or any(
        job["status"] in ("queued", "running") for job in JOBS.values()
    )


@asynccontextmanager
async def lifespan(app):
    global CATALOG_TASK
    await asyncio.to_thread(store)
    SAVED_SCANS.clear()
    uncached = []
    for file in DATA.glob("*.json"):
        if file.name != "directory.json":
            summary = read_summary(file)
            if summary and summary["status"] not in {"running", "queued"}:
                SAVED_SCANS[summary["id"]] = summary
            else:
                uncached.append(file)
    CATALOG_TASK = (
        asyncio.create_task(asyncio.to_thread(restore_catalog, uncached)) if uncached else None
    )
    yield
    if CATALOG_TASK is not None:
        await CATALOG_TASK
        CATALOG_TASK = None
    pending = list(TASKS)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    from clearprice.scraping.browser import close_renderers

    await close_renderers()


app = FastAPI(title="Clearprice · Self-pay imaging research", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])


@app.middleware("http")
async def protect(request: Request, call_next):
    if (
        request.method in ("POST", "PATCH", "DELETE")
        and request.headers.get("x-app-token") != TOKEN
    ):
        return Response("Refresh the app before making changes.", status_code=403)
    response = await call_next(request)
    if request.url.path.startswith(("/api/", "/static/")) or request.url.path == "/":
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
    )
    return response


@app.get("/api/session")
def session():
    return {
        "token": TOKEN,
        "pause_resume": True,
        "local_only": True,
        "adjustable_concurrency": True,
    }


@app.get("/api/apify/jobs")
def apify_jobs():
    from clearprice.cloud.store import Ledger

    if not (DATA / "apify" / "jobs.sqlite3").exists():
        return {"jobs": []}
    ledger = Ledger(DATA)
    with ledger.db() as db:
        keys = [row["id"] for row in db.execute("SELECT id FROM jobs")]
    return {"jobs": [ledger.summary(key) for key in keys]}


@app.get("/api/apify/portal")
async def apify_portal_status():
    controller = apify_portal()
    return await asyncio.to_thread(controller.status)


@app.get("/api/apify/activity")
async def apify_activity():
    jobs = await asyncio.to_thread(apify_portal().activity)
    return JSONResponse({"jobs": jobs})


@app.post("/api/apify/token")
async def apify_token(request: Request):
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Enter an Apify API token.") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "Enter an Apify API token.")
    controller = apify_portal()
    try:
        await asyncio.to_thread(controller.configure, body.get("token"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"configured": True}


@app.post("/api/apify/jobs/{key}/pilot", status_code=202)
async def apify_start_pilot(key: str, request: Request):
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Confirm the paid pilot before starting.") from None
    if not isinstance(body, dict) or body.get("confirm_paid") is not True:
        raise HTTPException(400, "Confirm the paid pilot before starting.")
    controller = apify_portal()
    from clearprice.cloud.client import ApiError

    try:
        await asyncio.to_thread(controller.start, key)
    except (ValueError, ApiError) as exc:
        raise HTTPException(400, str(exc)) from None
    return {"job_id": key, "status": "started"}


@app.post("/api/apify/jobs/{key}/import")
async def apify_import(key: str):
    from clearprice.cloud.adapter import import_job
    from clearprice.cloud.store import Ledger

    def build():
        job = import_job(Ledger(DATA), key, store(), saved_job("apify-" + key), max_batches=12)
        save(job)
        return job

    async with APIFY_IMPORT_LOCK:
        try:
            job = await asyncio.to_thread(build)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        JOBS[job["id"]] = job
    return {
        "scan_id": job["id"],
        "quality": job["apify_quality"],
        "remaining_batches": job["apify_remaining_batches"],
    }


@app.get("/api/apify/capacity")
async def apify_capacity():
    from clearprice.cloud.client import ApiError

    controller = apify_portal()
    try:
        return await asyncio.to_thread(controller.capacity)
    except (ValueError, ApiError) as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/api/apify/jobs/{key}/concurrency")
async def apify_concurrency(key: str, request: Request):
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("Enter a batch concurrency number.")
        controller = apify_portal()
        return await asyncio.to_thread(controller.set_concurrency, key, body.get("concurrency"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/api/apify/jobs/{key}/approve-pilot")
async def apify_approve_pilot(key: str, request: Request):
    try:
        body = await request.json()
        if (
            not isinstance(body, dict)
            or body.get("confirm_quality") is not True
            or body.get("confirm_billing") is not True
        ):
            raise ValueError("Confirm pilot quality and billing before bulk execution.")
        controller = apify_portal()
        return await asyncio.to_thread(controller.approve_pilot, key)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/api/apify/jobs/{key}/bulk", status_code=202)
async def apify_start_bulk(key: str, request: Request):
    from clearprice.cloud.client import ApiError

    try:
        body = await request.json()
        if not isinstance(body, dict) or body.get("confirm_paid") is not True:
            raise ValueError("Confirm paid bulk execution before starting.")
        controller = apify_portal()
        await asyncio.to_thread(controller.start, key, "bulk")
    except (ValueError, ApiError) as exc:
        raise HTTPException(400, str(exc)) from None
    return {"job_id": key, "status": "started", "phase": "bulk"}


@app.post("/api/apify/jobs/{key}/pause-scheduling")
async def apify_pause_scheduling(key: str):
    controller = apify_portal()
    try:
        return await asyncio.to_thread(controller.pause, key)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def directory():
    return store().directory()


# Encode large responses in the request worker, not the event loop.


def worker_get(path):
    def register(function):
        @wraps(function)
        def endpoint(*args, **kwargs):
            return Response(
                json.dumps(function(*args, **kwargs), ensure_ascii=False),
                media_type="application/json",
            )

        app.get(path)(endpoint)
        return function

    return register


@worker_get("/api/directory")
def get_directory(
    limit: int | None = Query(None, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: str = Query("", max_length=300),
    category: str = Query("", max_length=150),
    gap: str = Query("", max_length=100),
    ids_only: bool = False,
):
    repository = store()
    if ids_only:
        return repository.directory_page(q, category, gap, ids_only=True)
    data = (
        repository.directory_page(q, category, gap, limit, offset)
        if limit
        else repository.directory()
    )
    record_ids = [record["id"] for record in data["records"]] if limit else None
    proposals = repository.proposals(["pending", "approved"])
    if record_ids is not None:
        page_ids = set(record_ids)
        proposals = [item for item in proposals if item.get("record_id") in page_ids]
    marks = signals(
        data["records"],
        proposals,
        repository.directory_history(record_ids),
    )
    for row in data["records"]:
        row["updates"] = marks.get(row["id"], [])
    # Preserve full source fields in storage.
    data["records"] = [{k: v for k, v in row.items() if k != "source"} for row in data["records"]]
    return data


@app.get("/api/directory/export.csv")
def export_directory():
    return Response(
        store().export(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="enriched-self-pay-directory.csv"'},
    )


@app.get("/api/directory/export.xlsx")
def export_excel():
    return Response(
        directory_workbook(store()),
        media_type=MIME,
        headers={"Content-Disposition": 'attachment; filename="self-pay-directory.xlsx"'},
    )


@app.get("/api/directory/{record_id}")
def get_record(record_id: str):
    record = store().record(record_id)
    if not record:
        raise HTTPException(404, "Record not found")
    return record


@app.post("/api/directory")
async def import_directory(request: Request):
    require_catalog()
    if scan_in_progress() or any(j["status"] == "paused" for j in scan_summaries()):
        raise HTTPException(
            409,
            "Finish or stop paused scans and wait for the active scan before replacing the directory.",
        )
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 30 * 1024 * 1024:
            raise HTTPException(413, "CSV import limit is 30 MB.")
    try:
        data = parse_directory(body.decode("utf-8-sig"))
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(400, str(exc))
    return store().import_data(data)


@app.get("/api/scans/template.xlsx")
def scan_template():
    return Response(
        template(),
        media_type=MIME,
        headers={"Content-Disposition": 'attachment; filename="scan-template.xlsx"'},
    )


class ScanWorkbook(BaseModel):
    name: str = Field(max_length=255)
    content: str = Field(max_length=2800000)


@app.get("/api/apify/template.xlsx")
def apify_template():
    return Response(
        template(apify=True),
        media_type=MIME,
        headers={"Content-Disposition": 'attachment; filename="apify-scan-template.xlsx"'},
    )


@app.post("/api/apify/prepare-excel")
async def apify_prepare_excel(payload: ScanWorkbook):
    from clearprice.cloud.client import ApiError
    from clearprice.cloud.excel import workbook_manifest

    def prepare():
        rows = read_file(payload.name, payload.content, max_rows=20_000)
        indexed = (
            {r["id"]: r for r in directory()["records"]}
            if any(row["record_id"] for row in rows)
            else {}
        )
        return apify_portal().prepare_workbook(workbook_manifest(rows, indexed))

    try:
        return await asyncio.to_thread(prepare)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except ApiError as exc:
        raise HTTPException(502, f"Could not verify the Apify actor. {exc}") from None


class ScanInput(BaseModel):
    concurrency: int = Field(4, ge=1, strict=True)
    files: list[ScanWorkbook] = Field(default_factory=list, max_length=10)
    urls: list[str] = Field(default_factory=list, max_length=MAX_SCAN_PROVIDERS)
    record_ids: list[str] = Field(default_factory=list, max_length=MAX_SCAN_PROVIDERS)
    max_pages: int | None = Field(None, ge=1)
    max_depth: int | None = Field(None, ge=0)


@app.post("/api/scans")
async def start_scan(payload: ScanInput):
    require_catalog()
    if scan_in_progress():
        raise HTTPException(409, "A scan is already active. Stop it or wait for it to finish.")
    hospitals = []
    selected = []
    try:
        typed_urls = dict.fromkeys(canonical(url) for url in payload.urls)
        for url in typed_urls:
            hospitals.append({"name": url.split("/")[2], "url": url, "record_id": None})
        indexed = {r["id"]: r for r in directory()["records"]}
        uploaded = validate_files(payload.files, indexed)
        for key in dict.fromkeys(payload.record_ids):
            if key not in indexed:
                raise ValueError(f"Directory record not found: {key}")
            row = indexed[key]
            if not row["urls"]:
                raise ValueError(f"{row['name']} has no source URL. Add a verified website first.")
            url = canonical(row["urls"][0])
            if url in typed_urls:
                raise ValueError("A typed URL is already included in a selected directory record.")
            selected.append(row)
            hospitals.append(
                {
                    "name": row["name"],
                    "url": url,
                    "seed_urls": row["urls"],
                    "record_id": key,
                }
            )
        for row in uploaded:
            if row["url"] in typed_urls:
                raise ValueError("A typed URL is already included in an Excel file.")
            if row["record_id"]:
                selected.append(indexed[row["record_id"]])
            hospitals.append(row)
        from clearprice.directory.linking import ScanLinker

        linker = ScanLinker(indexed.values())
        selected_ids = {r["id"] for r in selected}
        for hospital in hospitals:
            rid = linker.link(hospital)
            if rid and rid not in selected_ids:
                selected.append(indexed[rid])
                selected_ids.add(rid)
        ids_seen = set()
        for hospital in hospitals:
            rid = hospital.get("record_id")
            if rid and rid in ids_seen:
                raise ValueError(
                    "Duplicate directory record ID in the scan. Include each directory record once."
                )
            if rid:
                ids_seen.add(rid)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not hospitals or len(hospitals) > MAX_SCAN_PROVIDERS:
        raise HTTPException(
            400,
            f"Include 1 to {MAX_SCAN_PROVIDERS:,} providers across all scan inputs.",
        )
    job = {
        "id": uuid.uuid4().hex,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "queued",
        "provider": "local",
        "hospitals": hospitals,
        "baseline_records": selected,
        "concurrency": payload.concurrency,
        "max_pages": payload.max_pages,
        "max_depth": payload.max_depth,
        "pages": [],
        "results": [],
        "contacts": [],
        "entities": [],
        "warnings": [],
        "current_url": "",
        "cancel_requested": False,
    }
    JOBS[job["id"]] = job
    save(job)
    task = asyncio.create_task(run_scan(job))
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return {"id": job["id"]}


@app.get("/api/scans")
def scans():
    return scan_summaries()


@app.get("/api/dashboard")
def dashboard_summary():
    fields = [
        ("Address", "Current supported address"),
        ("Phone", "Current supported call number"),
        ("Email", "Current usable email"),
        ("MRI price", "MRI self-pay (USD)"),
        ("CT price", "CT self-pay (USD)"),
    ]
    counts = dict.fromkeys(("pending", "approved", "applied", "rejected", "invalidated"), 0)
    gaps = [0] * len(fields)
    total = contact_gaps = 0
    path = DATA / "enrichment.sqlite3"
    store()  # Install the compact projections once; triggers keep them current.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        records = [json.loads(row[0]) for row in db.execute("SELECT fields FROM dashboard_records")]
        counts.update(db.execute("SELECT status,count(*) FROM dashboard_proposals GROUP BY status"))
    for record in records:
        total += 1
        flags = [
            missing(value) if index < 3 else not has_numeric_price(value)
            for index, value in enumerate(record)
        ]
        contact_gaps += any(flags[:3])
        for index, is_missing in enumerate(flags):
            gaps[index] += is_missing
    jobs = scan_summaries()
    recent = jobs[:5]
    stats = dict(
        total=total,
        gaps=[
            dict(label=label, field=field, count=count)
            for (label, field), count in zip(fields, gaps)
        ],
        contactGaps=contact_gaps,
        contactsPresent=total - contact_gaps,
        pending=counts["pending"],
        applied=counts["applied"],
        active=sum(j["status"] in ("queued", "running") for j in jobs),
        paused=sum(j["status"] == "paused" for j in jobs),
    )
    if (DATA / "apify" / "jobs.sqlite3").exists():
        from clearprice.cloud.store import Ledger

        controller = APIFY_PORTAL
        active_job = (
            controller.active_job
            if controller and controller.thread and controller.thread.is_alive()
            else None
        )
        cloud_jobs = Ledger(DATA).activity(active_job)
        stats["active"] += sum(j["status"] in ("running", "pausing") for j in cloud_jobs)
        stats["paused"] += sum(j["status"] in ("paused", "waiting_to_resume") for j in cloud_jobs)
    return {"stats": stats, "jobs": recent, "review": {"counts": counts}}


def get_job(key):
    job = saved_job(key)
    if job is None:
        raise HTTPException(404, "Scan not found")
    return job


@app.get("/api/scans/{key}")
def scan(key: str, summary: bool = False):
    job = get_job(key)
    if summary:
        fields = (
            "id",
            "created_at",
            "status",
            "provider",
            "concurrency",
            "completed_centers",
            "active_seconds",
            "timer_updated_at",
            "finished_at",
            "active_centers",
            "current_url",
            "cancel_requested",
            "pause_requested",
        )
        result = {k: job[k] for k in fields if k in job}
        result.update(
            provider=job.get("provider", "local"),
            hospitals=[{"name": h["name"]} for h in job["hospitals"]],
            results=[],
            contacts=[],
            pages=[],
            price_count=len(job["results"]),
            contact_count=len(job.get("contacts", [])),
            processed_pages=sum(
                p["status"] not in ("reading", "discovery warning") for p in job["pages"]
            ),
            attention_pages=sum(
                p["status"] in ("error", "blocked", "partial", "unsupported") for p in job["pages"]
            ),
        )
        return result
    return {k: v for k, v in job.items() if k != "checkpoint"} | {
        "provider": job.get("provider", "local")
    }


@app.post("/api/scans/{key}/cancel")
async def cancel(key: str):
    job = get_job(key)
    if job["status"] in ("running", "queued"):
        job["cancel_requested"] = True
        save(job)
    if job["status"] == "paused":
        job.update(status="cancelled", cancel_requested=True)
        save(job)
    return {"status": job["status"], "cancel_requested": job["cancel_requested"]}


@app.post("/api/scans/{key}/pause")
async def pause(key: str):
    job = get_job(key)
    if job["status"] not in ("running", "queued", "paused"):
        raise HTTPException(409, "Only an active scan can be paused.")
    job["pause_requested"] = True
    save(job)
    return {"status": job["status"], "pause_requested": True}


class ConcurrencyInput(BaseModel):
    concurrency: int = Field(ge=1, strict=True)


@app.post("/api/scans/{key}/concurrency")
async def change_concurrency(key: str, payload: ConcurrencyInput):
    job = get_job(key)
    if job["status"] not in ("queued", "running", "paused"):
        raise HTTPException(409, "Only active or paused scans can change concurrency.")
    if job["status"] == "running" and job.get("checkpoint", {}).get("version") != 2:
        raise HTTPException(409, "Pause this older scan before changing concurrency.")
    job["concurrency"] = payload.concurrency
    save(job)
    return {"concurrency": job["concurrency"]}


@app.post("/api/scans/{key}/resume")
async def resume(key: str):
    require_catalog()
    job = get_job(key)
    if job["status"] != "paused" or not job.get("checkpoint"):
        raise HTTPException(409, "This scan has no paused checkpoint to resume.")
    if scan_in_progress():
        raise HTTPException(409, "Pause or finish the active scan first.")
    job.update(status="queued", pause_requested=False, cancel_requested=False)
    save(job)
    JOBS[key] = job
    task = asyncio.create_task(run_scan(job))
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return {"id": key, "status": "queued"}


class Review(BaseModel):
    review: str


@app.patch("/api/scans/{key}/results/{record_id}")
async def review(key: str, record_id: str, payload: Review):
    if payload.review not in ("unreviewed", "accepted", "rejected"):
        raise HTTPException(400, "Invalid review status")
    job = get_job(key)
    record = next((r for r in job["results"] if r["id"] == record_id), None)
    if not record:
        raise HTTPException(404, "Price not found")
    if payload.review == "rejected":
        try:
            store().reject_source(key, record_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
    record["review"] = payload.review
    record["reviewed_at"] = datetime.now(timezone.utc).isoformat()
    from clearprice.scraping.parallel import remember_review

    remember_review(job, "results", record)
    save(job)
    return record


class ObservationReview(BaseModel):
    collection: str
    observation_id: str
    review: str


@app.post("/api/scans/{key}/observations/review")
async def review_observation(key: str, payload: ObservationReview):
    from clearprice.directory.centers import observation_id

    if payload.collection not in ("contacts", "results", "entities") or payload.review not in (
        "accepted",
        "rejected",
        "unreviewed",
    ):
        raise HTTPException(400, "Invalid observation review")
    job = get_job(key)
    found = next(
        (r for r in job.get(payload.collection, []) if observation_id(r) == payload.observation_id),
        None,
    )
    if found is None:
        raise HTTPException(404, "Finding not found; refresh this view.")
    if payload.review == "rejected":
        repository = store()
        affected = [
            p
            for p in repository.proposals()
            if p.get("scan_id") == key
            and (
                found.get("id") in p.get("source_result_ids", [])
                or payload.collection == "contacts"
                and p.get("field") == found.get("field")
                and p.get("value") == found.get("value")
                and p.get("record_id") == found.get("record_id")
                or payload.collection == "entities"
                and p.get("kind") == "new_record"
                and all(
                    p.get("value", {}).get(k) == found.get(k) for k in ("name", "address", "url")
                )
            )
        ]
        if any(p["status"] == "applied" for p in affected):
            raise HTTPException(
                409, "Undo the applied update in Change history before rejecting its evidence."
            )
        if affected:
            repository.review([p["id"] for p in affected], "rejected")
    found["review"] = payload.review
    found["reviewed_at"] = datetime.now(timezone.utc).isoformat()
    from clearprice.scraping.parallel import remember_review

    remember_review(job, payload.collection, found)
    save(job)
    return {"review": payload.review, "directory_changed": False}


@app.get("/api/scans/{key}/export.csv")
def export(key: str, accepted_only: bool = False):
    job = get_job(key)
    columns = [
        "record_id",
        "hospital",
        "service",
        "amount",
        "currency",
        "price_type",
        "modality",
        "cpt",
        "contrast",
        "qualifier",
        "review",
        "confidence",
        "baseline_scope",
        "source_url",
        "crawl_route",
        "verification_status",
        "verification_note",
        "content_sha256",
        "page",
        "evidence",
        "context",
        "retrieved_at",
        "method",
        "reason",
        "import_id",
        "import_file",
        "document_date",
        "approval_reference",
        "facility_scope",
    ]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for record in job["results"]:
        if accepted_only and record["review"] != "accepted":
            continue
        metadata = record.get("document_import", {})
        exported = dict(
            record,
            import_id=metadata.get("id", ""),
            import_file=metadata.get("name", ""),
            document_date=metadata.get("document_date", ""),
            approval_reference=metadata.get("approval_reference", ""),
            facility_scope=metadata.get("facility_scope", ""),
        )
        # Prevent source strings becoming executable spreadsheet formulas.
        writer.writerow(
            {
                k: "'" + str(v) if str(v).lstrip().startswith(("=", "+", "-", "@")) else v
                for k, v in exported.items()
            }
        )
    return Response(
        "\ufeff" + output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="self-pay-evidence-{key[:8]}.csv"'},
    )


@app.get("/api/scans/{key}/export.xlsx")
def export_scan_excel(key: str, accepted_only: bool = False):
    job = get_job(key)
    return Response(
        scan_workbook(job, accepted_only),
        media_type=MIME,
        headers={"Content-Disposition": f'attachment; filename="price-evidence-{key[:8]}.xlsx"'},
    )


class ProposalReview(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=200)
    status: str = "approved"
    replace_existing: bool = False
    manual_override: bool = False


@app.get("/api/review/queue")
def review_queue(
    limit: int | None = Query(None, ge=1, le=50),
    offset: int = Query(0, ge=0),
    status: str = Query("unresolved", max_length=50),
    scan: str = Query("", max_length=200),
    kind: str = Query("", max_length=50),
    q: str = Query("", max_length=300),
):
    import gzip

    from clearprice.directory.review import read_queue

    scope = (
        dict(limit=limit, offset=offset, status=status, scan=scan, kind=kind, query=q)
        if limit
        else None
    )
    data = read_queue(DATA / "enrichment.sqlite3", scan_summaries(), scope)
    return Response(
        gzip.compress(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), compresslevel=1
        ),
        media_type="application/json",
        headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"},
    )


@worker_get("/api/enrichment")
def enrichment(status: str = "", counts_only: bool = False):
    repository = store()
    if counts_only:
        with repository.connect() as db:
            counts = dict(
                db.execute("SELECT status,count(*) FROM dashboard_proposals GROUP BY status")
            )
        return {
            "counts": {
                state: counts.get(state, 0)
                for state in (
                    "pending",
                    "approved",
                    "applied",
                    "rejected",
                    "invalidated",
                    "already_present",
                    "needs_review",
                )
            }
        }
    indexed = {r["id"]: r for r in repository.directory()["records"]}
    all_proposals = [describe(p, indexed.get(p.get("record_id"))) for p in repository.proposals()]
    facilities = FacilityIndex(indexed.values())
    for proposal in all_proposals:
        if proposal["kind"] == "new_record":
            proposal["duplicate_candidates"] = facilities.candidates(
                proposal["value"], exclude_id=proposal.get("applied_record_id")
            )
    proposals = [p for p in all_proposals if not status or p["status"] == status]
    counts = {
        s: sum(p["status"] == s for p in all_proposals)
        for s in [
            "pending",
            "approved",
            "applied",
            "rejected",
            "invalidated",
            "already_present",
            "needs_review",
        ]
    }
    return {"proposals": proposals, "counts": counts}


@app.get("/api/review/control-state")
def review_control_state():
    """Verify saved review rows without rebuilding the full center view."""
    return JSONResponse(read_review_control_state())


def read_review_control_state():
    path = DATA / "enrichment.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        pairs = db.execute("SELECT id,status FROM dashboard_proposals").fetchall()
    revisions = {}
    for job in scan_summaries():
        key = job["id"]
        try:
            revisions[key] = revision(DATA / f"{key}.json")
        except FileNotFoundError:
            continue
    from collections import Counter

    return {
        "statuses": dict(pairs),
        "counts": dict(Counter(state for _, state in pairs)),
        "revisions": revisions,
    }


@app.post("/api/enrichment/review")
def review_proposals(payload: ProposalReview):
    try:
        store().review(
            payload.ids,
            payload.status,
            replace_existing=payload.replace_existing,
            manual_override=payload.manual_override,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"updated": len(payload.ids)}


@app.post("/api/enrichment/apply")
def apply_proposals(payload: ProposalReview):
    repository = store()
    selected = set(payload.ids)
    rejected_by_scan = {}
    for proposal in repository.proposals(ids=list(selected)):
        scan_id = proposal.get("scan_id")
        if scan_id not in rejected_by_scan:
            rejected_by_scan[scan_id] = {
                r["id"]
                for r in (saved_job(scan_id) or {}).get("results", [])
                if r.get("review") == "rejected"
            }
        for result_id in rejected_by_scan[scan_id].intersection(
            proposal.get("source_result_ids", [])
        ):
            try:
                repository.reject_source(scan_id, result_id)
            except ValueError as exc:
                raise HTTPException(409, str(exc))
    try:
        result = repository.apply(payload.ids)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"outcomes": result}


@app.post("/api/scans/{key}/enrichment")
def rebuild_proposals(key: str):
    job = get_job(key)
    if job["status"] in ("running", "queued"):
        raise HTTPException(409, "Wait for the scan to finish first.")
    if job.get("enrichment_status") == "preparing":
        raise HTTPException(409, "Clearprice is still preparing this scan's updates. Try again shortly.")
    if job.get("contacts") and job.get("extraction_version", 0) < 2:
        raise HTTPException(
            409,
            "This scan used an earlier contact extractor. Run a new scan before generating contact updates.",
        )
    repository = store()
    if job.get("provider") == "document":
        from clearprice.imports.service import proposals as document_proposals

        items = document_proposals(job, repository.directory()["records"])
    else:
        items = build_proposals(job, repository.directory()["records"])
    repository.add_proposals(items)
    return {"proposals": len(items)}


@worker_get("/api/centers")
def center_findings(scan_id: str = "", record_id: str = ""):
    from clearprice.directory.centers import centers

    repository = store()
    records = repository.directory()["records"]
    indexed = {r["id"]: r for r in records}
    proposals = [describe(p, indexed.get(p.get("record_id"))) for p in repository.proposals()]
    jobs = (saved_job(j["id"]) for j in scan_summaries() if not scan_id or j["id"] == scan_id)
    result = centers(records, proposals, filter(None, jobs), scan_id)
    return {"centers": [g for g in result if not record_id or g["record_id"] == record_id]}


def public_change(item, preview=False):
    result = {k: v for k, v in item.items() if k not in ("before", "after")} | audit_values(item)
    result["truncated"] = False
    if preview:
        for field in ("old_value", "new_value"):
            value = str(result.get(field, ""))
            if len(value) > 4000:
                result[field] = value[:4000] + "…"
                result["truncated"] = True
    return result


@worker_get("/api/changes")
def changes(
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=200), paginated: bool = False
):
    repository = store()
    with repository.connect() as db:
        total = db.execute("SELECT count(*) FROM audit_summaries").fetchone()[0]
    offset = min(offset, max(0, (total - 1) // limit) * limit)
    items = [
        public_change(item, preview=True)
        for item in repository.history(compact=True, limit=limit, offset=offset)
    ]
    return (
        {"items": items, "total": total, "offset": offset, "limit": limit} if paginated else items
    )


@app.get("/api/changes/{key}")
def change_detail(key: str):
    with store().connect() as db:
        found = db.execute("SELECT body FROM audit_summaries WHERE id=?", (key,)).fetchone()
    if not found:
        raise HTTPException(404, "Change not found")
    return public_change(json.loads(found[0]))


@app.post("/api/changes/{key}/undo")
def undo_change(key: str):
    try:
        return store().undo(key)
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.include_router(provider_import_router(store, lambda: JOBS, save, lambda: DATA, saved_job))
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
