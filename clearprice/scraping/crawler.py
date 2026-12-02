import asyncio
import hashlib
import heapq
import io
import ipaddress
import re
import socket
import xml.etree.ElementTree as ET
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader

from clearprice.directory.matching import contact_scope_issue, location_scope_issue
from clearprice.extraction.contacts import extract_contacts
from clearprice.extraction.html import extract_html
from clearprice.extraction.imaging import enrich, extract_mrf
from clearprice.extraction.pdf import extract_pdf_page
from clearprice.scraping import focus
from clearprice.scraping.cache import ACTIVE_CACHE, shared_fetch
from clearprice.scraping.retry_frontier import (
    RETRY_PRIORITY,
    can_attempt,
    can_defer,
    take_route,
)
from clearprice.scraping.retry_frontier import summary as retry_summary

AGENT = "HospitalPriceResearch/0.1"
PRIORITY = re.compile(
    r"price|pricing|tariff|charge|cost|package|check.?up|health.?check|rate|billing|transparency|self.?pay|cash|standardcharges|contact|locations?|find.us|our.centers",
    re.I,
)


def route_priority(url, label=""):
    return focus.priority(url, label)


def required_details(job, hospital):
    rid = hospital.get("record_id") or ""
    baseline = next((r for r in job.get("baseline_records", []) if r["id"] == rid), {})

    def belongs(item):
        return (
            (item.get("record_id") or "") == rid
            and item.get("hospital") == hospital["name"]
            and same_site(item.get("source_url", ""), hospital["url"])
            and not location_scope_issue(baseline, item.get("source_url", ""))
        )

    contacts = {
        c["field"]
        for c in job.get("contacts", [])
        if belongs(c)
        and not c.get("scope_issues")
        and not contact_scope_issue(baseline, c)
        and c.get("value")
        and c.get("review") != "rejected"
    }
    price = any(
        belongs(r)
        and r.get("price_type") == "self-pay / cash"
        and r.get("currency") == "USD"
        and not r.get("extraction_issues")
        and r.get("verification_status") == "repeated source match"
        and r.get("review") != "rejected"
        for r in job.get("results", [])
    )
    found = {
        "price": price,
        "phone": "Current supported call number" in contacts,
        "address": "Current supported address" in contacts,
        "email": "Current usable email" in contacts,
    }
    return {
        "found": found,
        "missing": [key for key in ("price", "phone", "address") if not found[key]],
        "optional_missing": [] if found["email"] else ["email"],
        "complete": all(found[key] for key in ("price", "phone", "address")),
    }


def early_stop_reason(coverage, queue, contact_pages):
    if not coverage["found"]["price"] or any(
        priority in (0, RETRY_PRIORITY) for priority, _, _ in queue
    ):
        return ""
    if coverage["complete"]:
        if not coverage["found"].get("email") and any(
            priority in (1, 2) for priority, _, _ in queue
        ):
            return ""
        return "Required details found"
    if contact_pages >= 10 or not any(priority <= 2 for priority, _, _ in queue):
        return "Pricing checked; contact search finished"
    return ""


MAX_BYTES = 100 * 1024 * 1024


def canonical(url):
    parts = urlsplit(url.strip())
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        raise ValueError("Enter a complete public http:// or https:// hospital URL.")
    if parts.port not in (None, 80, 443):
        raise ValueError("Only standard web ports are supported.")
    query = urlencode(
        [
            (k, v)
            for k, v in parse_qsl(parts.query)
            if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid")
        ]
    )
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", query, ""))


async def public_url(url):
    url = canonical(url)
    host = urlsplit(url).hostname
    addresses = await asyncio.to_thread(socket.getaddrinfo, host, None, 0, socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(addr[4][0]).is_global for addr in addresses):
        raise ValueError(
            "Only public hospital websites can be scanned; local/private addresses are blocked."
        )
    return url


def same_site(url, seed):
    return (urlsplit(url).hostname or "").removeprefix("www.") == (
        urlsplit(seed).hostname or ""
    ).removeprefix("www.")


async def _fetch_once(client, url, seed):
    for _ in range(6):
        await public_url(url)
        if not same_site(url, seed):
            raise ValueError("External redirect skipped; add that website as a separate hospital.")
        async with client.stream("GET", url) as response:
            if response.is_redirect:
                url = canonical(urljoin(url, response.headers["location"]))
                continue
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError("File exceeds the 100 MB scan limit.")
            return url, response.headers.get("content-type", ""), bytes(data)
    raise ValueError("Too many redirects.")


FETCH_MODE = ContextVar("fetch_mode", default="normal")


def document_url(url):
    return bool(re.search(r"\.(pdf|csv|json|xml|zip)(?:$|\?)", url, re.I))


def transient_error(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        retry = exc.response.headers.get("retry-after", "")
        if retry and (not retry.isdigit() or int(retry) > 60):
            return False
        return exc.response.status_code in (429, 502, 503, 504)
    return isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            asyncio.TimeoutError,
        ),
    )


async def fetch(client, url, seed):
    discovery = urlsplit(url).path.endswith("/cms-hpt.txt")
    document = document_url(url)
    mode = FETCH_MODE.get()
    attempts = 1 if discovery or (mode in ("fast", "slow") and not document) else 3
    timeout = (
        10 if discovery else 180 if document or mode == "slow" else 20 if mode == "fast" else 60
    )
    for attempt in range(attempts):
        try:
            return await asyncio.wait_for(_fetch_once(client, url, seed), timeout=timeout)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (429, 502, 503, 504) or attempt == attempts - 1:
                raise
            retry = exc.response.headers.get("retry-after", "")
            if retry and (not retry.isdigit() or int(retry) > 60):
                raise
            await asyncio.sleep(max(2**attempt, int(retry or 0)))
        except (
            TimeoutError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ):
            if attempt == attempts - 1:
                raise
            await asyncio.sleep(2**attempt)


def checkpoint(
    job,
    hospital_index,
    queue=None,
    scheduled=None,
    visited=None,
    routes=None,
    attempted=0,
    recovery=None,
):
    if recovery is None:
        previous = job.get("checkpoint", {})
        recovery = (
            previous.get("recovery", {}) if previous.get("hospital_index") == hospital_index else {}
        )
    job["checkpoint"] = {
        "version": 1,
        "hospital_index": hospital_index,
        "queue": queue,
        "scheduled": sorted(scheduled or []),
        "visited": sorted(visited or []),
        "routes": routes or {},
        "attempted": attempted,
        "recovery": recovery,
        "lengths": {
            key: len(job.get(key, []))
            for key in ("pages", "results", "contacts", "entities", "warnings")
        },
    }
    # Copy mutable frontier before any in-flight work changes it.
    import copy

    job["checkpoint"] = copy.deepcopy(job["checkpoint"])


async def crawl(job, save):
    if "concurrency" in job or job.get("checkpoint", {}).get("version") == 2:
        from clearprice.scraping.parallel import run

        return await run(job, save, _crawl_serial)
    return await _crawl_serial(job, save)


async def limited(semaphore, operation, *args):
    async with semaphore:
        task = asyncio.create_task(operation(*args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise


async def _crawl_serial(job, save, limits=None):
    limits = limits or {"browser": asyncio.Semaphore(2), "pdf": asyncio.Semaphore(1)}
    import time

    persist = save
    timer_baseline = float(job.get("active_seconds", 0))
    timer_started = time.monotonic()

    def save(current):
        current["active_seconds"] = timer_baseline + max(0, time.monotonic() - timer_started)
        current["timer_updated_at"] = datetime.now(timezone.utc).isoformat()
        persist(current)

    job.setdefault("started_at", datetime.now(timezone.utc).isoformat())
    job["extraction_version"] = 8
    job.setdefault("contacts", [])
    job.setdefault("entities", [])
    cp = job.get("checkpoint")
    if cp:
        for key, length in cp["lengths"].items():
            del job[key][length:]
    else:
        checkpoint(job, 0)
    job.pop("finished_at", None)
    job["status"] = "running"
    save(job)
    try:
        async with httpx.AsyncClient(
            timeout=25, headers={"User-Agent": AGENT}, trust_env=False
        ) as client:
            for hospital_index, hospital in enumerate(job["hospitals"]):
                if hospital_index < job["checkpoint"]["hospital_index"]:
                    continue
                if job.get("pause_requested"):
                    job["status"] = "paused"
                    return
                if job.get("cancel_requested"):
                    break
                seed = hospital["url"]
                origin = urlunsplit((*urlsplit(seed)[:2], "", "", ""))
                robot = RobotFileParser()
                sitemaps = [origin + "/sitemap.xml"]
                try:
                    _, _, raw = await shared_fetch(client, origin + "/robots.txt", seed)
                    rules = raw.decode("utf-8", "replace")
                    robot.parse(rules.splitlines())
                    sitemaps = (robot.site_maps() or []) + sitemaps
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code not in (404, 410):
                        hospital.update(
                            coverage_status="blocked or unavailable",
                            stop_reason="Robots rules unavailable; source was not scanned",
                            access_issue={
                                "stage": "robots",
                                "status_code": exc.response.status_code,
                                "url": origin + "/robots.txt",
                                "next_step": "Obtain a provider-approved export or access permission; do not treat blocked coverage as missing prices.",
                            },
                        )
                        job["pages"].append(
                            {
                                "hospital": hospital["name"],
                                "url": origin + "/robots.txt",
                                "status": "blocked",
                                "detail": "Robots rules unavailable; hospital skipped: " + str(exc),
                            }
                        )
                        save(job)
                        continue
                    robot.parse([])
                except Exception as exc:
                    hospital.update(
                        coverage_status="blocked or unavailable",
                        stop_reason="Robots check failed; source was not scanned",
                        access_issue={
                            "stage": "robots",
                            "url": origin + "/robots.txt",
                            "error": str(exc) or type(exc).__name__,
                            "next_step": "Retry later or obtain a provider-approved export if access remains unavailable.",
                        },
                    )
                    job["pages"].append(
                        {
                            "hospital": hospital["name"],
                            "url": seed,
                            "status": "error",
                            "detail": "Unable to check robots.txt: " + str(exc),
                        }
                    )
                    save(job)
                    continue
                hospital.pop("access_issue", None)
                queue, scheduled, visited = [], set(), set()
                routes = {}

                def excluded(url, depth, label):
                    reason = focus.skip_reason(url, label, seed=seed, depth=depth)
                    if reason:
                        counts = hospital.setdefault("focused_skipped_counts", {})
                        counts[reason] = counts.get(reason, 0) + 1
                    return reason

                def enqueue(url, depth, label="", parent=None, via="Internal link"):
                    try:
                        url = canonical(url)
                    except (ValueError, TypeError):
                        return
                    if document_url(url) and parent and focus.priority(parent) <= 1:
                        label += (
                            " pricing document"
                            if focus.priority(parent) == 0
                            else " contact document"
                        )
                        via += " (" + label + ")"
                    if not same_site(url, seed) or (
                        job.get("max_depth") is not None and depth > job["max_depth"]
                    ):
                        return
                    if re.search(
                        r"\.(?:jpg|jpeg|png|gif|svg|webp|zip|mp4|css|js|ico|woff2?)(?:\?|$)",
                        url,
                        re.I,
                    ):
                        return
                    if excluded(url, depth, label):
                        return
                    if url in scheduled:
                        # Later link text can identify a sitemap URL as a pricing page.
                        for index, (priority, old_depth, queued_url) in enumerate(queue):
                            if queued_url == url:
                                queue[index] = (
                                    5
                                    if priority == 5
                                    else min(priority, route_priority(url, label)),
                                    min(old_depth, depth),
                                    url,
                                )
                                heapq.heapify(queue)
                                break
                        return
                    scheduled.add(url)
                    routes[url] = list(
                        routes.get(
                            parent,
                            [{"url": parent, "via": "Discovery source"}] if parent else [],
                        )
                    ) + [{"url": url, "via": via}]
                    heapq.heappush(queue, (route_priority(url, label), depth, url))

                enqueue(
                    seed,
                    0,
                    "pricing discovery",
                    via="Submitted source URL",
                )
                enqueue(
                    origin,
                    0,
                    "pricing discovery",
                    parent=seed,
                    via="Website root derived from source",
                )
                enqueue(
                    origin + "/cms-hpt.txt",
                    0,
                    parent=origin + "/",
                    via="Standard transparency discovery file",
                )
                for source in hospital.get("seed_urls", []):
                    enqueue(source, 0, via="Directory source URL")
                delay = max(0.6, min(float(robot.crawl_delay(AGENT) or 0.6), 60))
                if (robot.crawl_delay(AGENT) or 0) > 60:
                    job["pages"].append(
                        {
                            "hospital": hospital["name"],
                            "url": seed,
                            "status": "blocked",
                            "detail": "Requested crawl delay exceeds this app's 60-second limit; hospital skipped.",
                        }
                    )
                    continue
                seen_maps = set()
                if (
                    job["checkpoint"]["hospital_index"] == hospital_index
                    and job["checkpoint"]["queue"] is not None
                ):
                    sitemaps = []
                for sitemap in sitemaps:
                    if job.get("cancel_requested"):
                        break
                    if sitemap in seen_maps:
                        continue
                    if len(seen_maps) >= focus.MAX_SITEMAPS:
                        hospital["sitemap_discovery_limited"] = True
                        hospital["remaining_sitemaps"] = list(dict.fromkeys(sitemaps))[
                            focus.MAX_SITEMAPS :
                        ]
                        break
                    seen_maps.add(sitemap)
                    try:
                        if not robot.can_fetch(AGENT, sitemap):
                            continue
                        await asyncio.sleep(delay)
                        _, _, raw = await shared_fetch(client, sitemap, seed)
                        root = ET.fromstring(raw)
                        locations = [
                            el.text
                            for el in root.iter()
                            if el.tag.endswith("}loc") or el.tag == "loc"
                        ]
                        if root.tag.endswith("sitemapindex"):
                            sitemaps.extend(
                                url for url in locations if url and same_site(url, seed)
                            )
                        else:
                            for url in locations:
                                if url:
                                    enqueue(url, 1, parent=sitemap, via="Sitemap entry")
                    except Exception as exc:
                        job["pages"].append(
                            {
                                "hospital": hospital["name"],
                                "url": sitemap,
                                "status": "discovery warning",
                                "detail": str(exc),
                            }
                        )
                attempted = 0
                recovery = {}
                cp = job["checkpoint"]
                if cp["hospital_index"] == hospital_index and cp["queue"] is not None:
                    queue = [
                        (
                            5
                            if item[0] == 5
                            else route_priority(
                                item[2],
                                (cp["routes"].get(item[2]) or [{}])[-1].get("via", ""),
                            ),
                            item[1],
                            item[2],
                        )
                        for item in cp["queue"]
                    ]
                    heapq.heapify(queue)
                    scheduled, visited = set(cp["scheduled"]), set(cp["visited"])
                    routes, attempted = cp["routes"], cp["attempted"]
                    recovery = {url: dict(item) for url, item in cp.get("recovery", {}).items()}
                    kept = []
                    for item in queue:
                        label = (routes.get(item[2]) or [{}])[-1].get("via", "")
                        reason = excluded(item[2], item[1], label)
                        if reason:
                            focus.defer(hospital, [item], routes, reason)
                        else:
                            kept.append(item)
                    queue = kept
                    heapq.heapify(queue)
                hospital.pop("stop_reason", None)
                while queue and not job.get("cancel_requested"):
                    coverage = required_details(job, hospital)
                    email_routes = [item for item in queue if item[0] in (1, 2)]
                    email_extra = (
                        not coverage["found"]["email"]
                        and bool(email_routes)
                        and focus.MAX_PAGES
                        <= hospital.get("focused_attempts", 0)
                        < focus.MAX_PAGES + focus.EMAIL_FOLLOWUP_PAGES
                    )
                    allow_new = (job.get("max_pages") is None or attempted < job["max_pages"]) and (
                        hospital.get("focused_attempts", 0) < focus.MAX_PAGES or email_extra
                    )
                    if not allow_new and not any(item[0] == RETRY_PRIORITY for item in queue):
                        break
                    checkpoint(
                        job,
                        hospital_index,
                        queue,
                        scheduled,
                        visited,
                        routes,
                        attempted,
                        recovery,
                    )
                    save(job)
                    if job.get("pause_requested"):
                        job["status"] = "paused"
                        return
                    coverage = required_details(job, hospital)
                    hospital["required_details"] = coverage
                    contact_pages = sum(
                        1
                        for page in job["pages"]
                        if page.get("provider_index") == hospital_index
                        and page.get("contact_followup")
                    )
                    reason = early_stop_reason(coverage, queue, contact_pages)
                    if reason:
                        hospital["stop_reason"] = reason
                        break
                    contact_routes = [item for item in queue if item[0] == 1]
                    if allow_new and email_extra:
                        route = min(email_routes)
                        queue.remove(route)
                        heapq.heapify(queue)
                    elif (
                        allow_new
                        and (job.get("max_pages") is None or job["max_pages"] >= 16)
                        and hospital.get("focused_attempts", 0) > 0
                        and hospital["focused_attempts"] % 4 == 0
                        and not all(
                            coverage["found"][field] for field in ("phone", "address", "email")
                        )
                        and contact_routes
                    ):
                        route = min(contact_routes)
                        queue.remove(route)
                        heapq.heapify(queue)
                    else:
                        route = take_route(queue, allow_new)
                    if route is None:
                        break
                    priority, depth, url = route
                    if url in visited:
                        continue
                    is_retry = priority == RETRY_PRIORITY
                    if is_retry:
                        permitted = can_attempt(url, recovery)
                        item = recovery.setdefault(url, {"attempts": 0, "state": "pending"})
                        if not permitted:
                            item["state"] = "exhausted"
                            hospital["incomplete_sources"] = (
                                hospital.get("incomplete_sources", 0) + 1
                            )
                            job["warnings"].append(
                                f"{hospital['name']}: recovery limit reached for {url}; source remains unresolved."
                            )
                            continue
                        item["attempts"] += 1
                        item["state"] = "retrying"
                    else:
                        attempted += 1
                        hospital["focused_attempts"] = hospital.get("focused_attempts", 0) + 1
                    visited.add(url)
                    entry = {
                        "hospital": hospital["name"],
                        "url": url,
                        "status": "reading",
                        "detail": "",
                        "provider_index": hospital_index,
                        "contact_followup": not is_retry
                        and coverage["found"]["price"]
                        and priority != 0,
                        "recovery_attempt": recovery[url]["attempts"] if is_retry else 0,
                    }
                    entry["crawl_route"] = routes.get(url, [{"url": url, "via": "Source URL"}])
                    job["pages"].append(entry)
                    job["current_url"] = url
                    save(job)
                    if not robot.can_fetch(AGENT, url):
                        entry.update(status="blocked", detail="Disallowed by robots.txt")
                        save(job)
                        continue
                    try:
                        await asyncio.sleep(
                            max(delay, job.get("request_not_before", 0) - time.time())
                        )
                        token = FETCH_MODE.set("slow" if is_retry else "fast")
                        try:
                            operation = fetch if is_retry else shared_fetch
                            final, content_type, raw = await operation(client, url, seed)
                        finally:
                            FETCH_MODE.reset(token)
                        visited.add(final)
                        if final != url:
                            entry["crawl_route"] = entry["crawl_route"] + [
                                {
                                    "url": final,
                                    "via": "Redirect destination (intermediate redirects not retained)",
                                }
                            ]
                        routes[final] = entry["crawl_route"]
                        entry["content_sha256"] = hashlib.sha256(raw).hexdigest()
                        entry["retrieved_at"] = datetime.now(timezone.utc).isoformat()
                        cache = ACTIVE_CACHE.get()
                        cached = (
                            cache.get(cache.key(canonical(url), seed))
                            if cache and not is_retry
                            else None
                        )
                        if cached:
                            entry["retrieved_at"] = cached[1]
                        rendered = False
                        if urlsplit(final).path.endswith("/cms-hpt.txt"):
                            records = []
                            for linked in re.findall(
                                r'https?://[^\s<>"\)]+', raw.decode("utf-8", "replace")
                            ):
                                if same_site(linked, seed):
                                    enqueue(
                                        linked,
                                        0,
                                        parent=final,
                                        via="Transparency-file link",
                                    )
                                else:
                                    job["warnings"].append(
                                        "External transparency source requires a separate scan: "
                                        + linked
                                    )
                        elif (
                            "csv" in content_type
                            or "json" in content_type
                            or re.search(r"\.(csv|json)(?:\?|$)", final, re.I)
                        ):
                            records = await asyncio.to_thread(extract_mrf, raw, final)
                            entry["detail"] = (
                                "Read supported CMS discounted cash fields; excluded other rate types."
                            )
                        elif "pdf" in content_type or raw.startswith(b"%PDF"):

                            def read_pdf():
                                from clearprice.extraction.ocr import ocr_page
                                from clearprice.extraction.pdf import pricing_context
                                from clearprice.extraction.pdf_contacts import (
                                    extract_pdf_contacts,
                                )

                                reader = PdfReader(io.BytesIO(raw))
                                first_text = (
                                    reader.pages[0].extract_text() or "" if reader.pages else ""
                                )
                                if focus.unrelated_pdf(final, first_text):
                                    return (
                                        [],
                                        0,
                                        0,
                                        0,
                                        ["Unrelated PDF report skipped before OCR"],
                                        [],
                                    )
                                document_context = (
                                    pricing_context(first_text) if reader.pages else ""
                                )
                                pdf_contacts = []
                                result, chars, ocr_count = [], 0, 0
                                failures = []
                                for number, page in enumerate(reader.pages, 1):
                                    if (
                                        job.get("pause_requested")
                                        or job.get("cancel_requested")
                                        or job.get("_worker_stop_requested")
                                    ):
                                        break
                                    pdf_contacts.extend(extract_pdf_contacts(page, final, number))
                                    rows, characters = extract_pdf_page(
                                        page, final, number, document_context
                                    )
                                    # Also inspect image-bearing pages with a text header/footer.
                                    has_images = (
                                        bool(page.images)
                                        if not rows and characters >= 80
                                        else False
                                    )
                                    page_text = (
                                        (page.extract_text() or "")
                                        if has_images and not document_context
                                        else ""
                                    )
                                    if focus.needs_ocr(
                                        characters,
                                        has_images,
                                        bool(rows),
                                        page_text,
                                        document_context,
                                    ):
                                        if ocr_count >= focus.MAX_OCR_PAGES:
                                            failures.append(
                                                f"Page {number}: focused OCR budget reached; image content needs follow-up"
                                            )
                                        else:
                                            ocr_count += 1
                                            try:
                                                ocr_rows, ocr_chars = ocr_page(
                                                    raw,
                                                    number,
                                                    final,
                                                    content_hash=entry["content_sha256"],
                                                )
                                                rows.extend(ocr_rows)
                                                characters += ocr_chars
                                            except Exception as exc:
                                                failures.append(f"Page {number}: OCR failed: {exc}")
                                    chars += characters
                                    result.extend(rows)
                                return (
                                    result,
                                    chars,
                                    len(reader.pages),
                                    ocr_count,
                                    failures,
                                    pdf_contacts,
                                )

                            (
                                records,
                                chars,
                                count,
                                ocr_count,
                                failures,
                                pdf_contacts,
                            ) = await limited(limits["pdf"], asyncio.to_thread, read_pdf)
                            if job.get("pause_requested"):
                                job["status"] = "paused"
                                return
                            known_pdf_contacts = {
                                (
                                    c.get("record_id"),
                                    c["field"],
                                    c["value"],
                                    c["source_url"],
                                )
                                for c in job["contacts"]
                            }
                            for contact in pdf_contacts:
                                contact.update(
                                    record_id=hospital.get("record_id") or "",
                                    hospital=hospital["name"],
                                    retrieved_at=entry["retrieved_at"],
                                    crawl_route=entry["crawl_route"],
                                    content_sha256=entry["content_sha256"],
                                )
                                key = (
                                    contact["record_id"],
                                    contact["field"],
                                    contact["value"],
                                    final,
                                )
                                if key not in known_pdf_contacts:
                                    job["contacts"].append(contact)
                                    known_pdf_contacts.add(key)
                            entry["detail"] = (
                                f"Read {count} PDF pages; OCR checked {ocr_count} pages."
                            )
                            if job.get("cancel_requested"):
                                entry["status"] = "partial"
                                entry["detail"] = "PDF processing stopped by user."
                            if failures or chars < 40:
                                entry["status"] = "partial"
                                hospital["incomplete_sources"] = (
                                    hospital.get("incomplete_sources", 0) + 1
                                )
                                entry["detail"] += " " + (
                                    "; ".join(failures[:5]) or "No readable text found."
                                )
                        elif "html" in content_type or raw.lstrip().lower().startswith(
                            (b"<!doctype html", b"<html")
                        ):
                            from clearprice.scraping.browser import (
                                needs_render,
                                render_page,
                            )

                            records = extract_html(raw, final)
                            if needs_render(
                                raw,
                                bool(records),
                                route_priority(url) if priority == 5 else priority,
                            ):
                                try:
                                    (
                                        rendered_url,
                                        rendered_raw,
                                        render_warnings,
                                    ) = await limited(
                                        limits["browser"], render_page, final, seed, raw
                                    )
                                    if rendered_url != final:
                                        entry["crawl_route"].append(
                                            {
                                                "url": rendered_url,
                                                "via": "JavaScript navigation",
                                            }
                                        )
                                    final = rendered_url
                                    raw = rendered_raw
                                    rendered = True
                                    entry["content_sha256"] = hashlib.sha256(raw).hexdigest()
                                    entry["detail"] = "JavaScript-rendered page."
                                    if render_warnings:
                                        entry["status"] = "partial"
                                        entry["detail"] += (
                                            " Some resources unavailable: "
                                            + "; ".join(render_warnings)
                                        )
                                    records = extract_html(raw, final)
                                except Exception as exc:
                                    entry["status"] = "partial"
                                    entry["detail"] = (
                                        "JavaScript rendering failed; static evidence retained: "
                                        + str(exc)
                                    )
                            soup = BeautifulSoup(raw, "html.parser")
                            contacts, entities = extract_contacts(raw, final)
                            known_contacts = {
                                (
                                    c["record_id"],
                                    c["field"],
                                    c["value"],
                                    c["source_url"],
                                )
                                for c in job["contacts"]
                            }
                            baseline = next(
                                (
                                    r
                                    for r in job.get("baseline_records", [])
                                    if r["id"] == hospital.get("record_id")
                                ),
                                {},
                            )
                            for contact in contacts:
                                scope_issue = location_scope_issue(baseline, final)
                                if scope_issue:
                                    contact["scope_issues"] = [scope_issue]
                                    contact["scope"] += "; " + scope_issue
                                contact.update(
                                    record_id=hospital.get("record_id") or "",
                                    hospital=hospital["name"],
                                    retrieved_at=entry["retrieved_at"],
                                    crawl_route=entry["crawl_route"],
                                    content_sha256=entry["content_sha256"],
                                )
                                key = (
                                    contact["record_id"],
                                    contact["field"],
                                    contact["value"],
                                    contact["source_url"],
                                )
                                if key not in known_contacts:
                                    job["contacts"].append(contact)
                                    known_contacts.add(key)
                            known_entities = {(e["name"], e["address"]) for e in job["entities"]}
                            for entity in entities:
                                if (
                                    entity["name"],
                                    entity["address"],
                                ) not in known_entities:
                                    entity["crawl_route"] = entry["crawl_route"]
                                    entity["content_sha256"] = entry["content_sha256"]
                                    entity["retrieved_at"] = entry["retrieved_at"]
                                    job["entities"].append(entity)
                                    known_entities.add((entity["name"], entity["address"]))
                            for link in soup.select("a[href]"):
                                linked = urljoin(final, link["href"])
                                enqueue(
                                    linked,
                                    depth + 1,
                                    link.get_text(" ", strip=True),
                                    parent=final,
                                    via="Internal link: " + link.get_text(" ", strip=True)[:120],
                                )
                                if (
                                    linked.startswith(("http://", "https://"))
                                    and not same_site(linked, seed)
                                    and PRIORITY.search(link.get_text(" ", strip=True) + linked)
                                ):
                                    warning = (
                                        "External pricing source requires a separate scan: "
                                        + linked
                                    )
                                    if warning not in job["warnings"]:
                                        job["warnings"].append(warning)
                            if (
                                len(soup.get_text(" ", strip=True)) < 100
                                and not records
                                and not contacts
                            ):
                                entry["detail"] += (
                                    " Little readable text after extraction; content may be blocked or require interaction."
                                )
                                entry["status"] = "partial"
                        else:
                            records = []
                            entry.update(
                                status="unsupported",
                                detail="Unsupported content type: " + content_type,
                            )
                        verification = "not checked"
                        verification_note = "No second fetch performed."
                        repeated = set()

                        def signature(record):
                            return (
                                record.get("service"),
                                record.get("amount"),
                                record.get("currency"),
                                record.get("evidence"),
                                record.get("context"),
                                record.get("page"),
                            )

                        if records and job.get("verify_prices", True):
                            try:
                                await asyncio.sleep(delay)
                                check_url, check_type, check_raw = await fetch(client, final, seed)
                                if check_url != final:
                                    verification = "source changed"
                                    verification_note = (
                                        "Second fetch redirected to a different URL."
                                    )
                                elif "pdf" in content_type or raw.startswith(b"%PDF"):
                                    verification = (
                                        "repeated source match"
                                        if hashlib.sha256(check_raw).hexdigest()
                                        == entry["content_sha256"]
                                        else "source changed"
                                    )
                                    verification_note = "PDF file bytes compared across two fetches; this does not verify fee scope."
                                else:
                                    if (
                                        "csv" in content_type
                                        or "json" in content_type
                                        or re.search(
                                            r"\.(csv|json)(?:\?|$)",
                                            final,
                                            re.I,
                                        )
                                    ):
                                        checked = await asyncio.to_thread(
                                            extract_mrf, check_raw, final
                                        )
                                    else:
                                        if rendered:
                                            (
                                                rendered_check_url,
                                                check_raw,
                                                _,
                                            ) = await limited(
                                                limits["browser"],
                                                render_page,
                                                check_url,
                                                seed,
                                                check_raw,
                                            )
                                            if rendered_check_url != final:
                                                raise ValueError(
                                                    "Rendered source URL changed on recheck"
                                                )
                                        checked = extract_html(check_raw, final)
                                    repeated = {signature(r) for r in checked}
                                    verification = "repeated source match"
                                    verification_note = "Amount, service and supporting text found on two fetches of this source. Not independent corroboration or a final-bill guarantee."
                            except Exception as exc:
                                verification = "recheck failed"
                                verification_note = "Second source fetch failed: " + str(exc)
                        for candidate in records:
                            candidate["verification_status"] = verification
                            candidate["verification_note"] = verification_note
                            if (
                                verification == "repeated source match"
                                and not ("pdf" in content_type or raw.startswith(b"%PDF"))
                                and signature(candidate) not in repeated
                            ):
                                candidate["verification_status"] = "source changed"
                                candidate["verification_note"] = (
                                    "This amount/service text was not reproduced on the second fetch."
                                )
                            candidate["crawl_route"] = entry["crawl_route"]
                            candidate["content_sha256"] = entry["content_sha256"]
                            candidate["verified_at"] = datetime.now(timezone.utc).isoformat()
                        known = {record["id"] for record in job["results"]}
                        for record in records:
                            record = enrich(record)
                            if record is None:
                                continue
                            baseline = next(
                                (
                                    r
                                    for r in job.get("baseline_records", [])
                                    if r["id"] == hospital.get("record_id")
                                ),
                                {},
                            )
                            scope_issue = location_scope_issue(baseline, record["source_url"])
                            if scope_issue:
                                record.setdefault("extraction_issues", []).append(scope_issue)
                                record["confidence"] = "needs review"
                            record["record_id"] = hospital.get("record_id") or ""
                            record["baseline_scope"] = baseline.get("baseline", "")
                            record["id"] = record["id"] + "-" + record["record_id"]
                            if record["id"] not in known:
                                record.update(
                                    hospital=hospital["name"],
                                    retrieved_at=datetime.now(timezone.utc).isoformat(),
                                )
                                job["results"].append(record)
                                known.add(record["id"])
                        entry.update(
                            url=final,
                            matches=sum(
                                1
                                for r in job["results"]
                                if r["source_url"] == final
                                and r["record_id"] == (hospital.get("record_id") or "")
                            ),
                        )
                        if entry["status"] == "reading":
                            entry["status"] = "read"
                        if is_retry:
                            recovery[url]["state"] = "recovered"
                            for previous in job["pages"]:
                                if (
                                    previous.get("url") == url
                                    and previous.get("status") == "deferred"
                                ):
                                    previous.update(
                                        status="recovered",
                                        detail="A fresh recovery request succeeded; see the later page entry and its verification evidence.",
                                    )
                    except Exception as exc:
                        if (
                            not is_retry
                            and not document_url(url)
                            and transient_error(exc)
                            and can_defer(url, recovery)
                        ):
                            # Slow sources run after the normal frontier. The queue
                            # itself is checkpointed, so pause/resume retains retries.
                            if isinstance(exc, httpx.HTTPStatusError):
                                retry = int(exc.response.headers.get("retry-after", "0") or 0)
                                job["request_not_before"] = time.time() + max(1, retry)
                            recovery[url] = {
                                "attempts": 0,
                                "state": "pending",
                                "error": str(exc) or type(exc).__name__,
                            }
                            visited.discard(url)
                            heapq.heappush(queue, (RETRY_PRIORITY, depth, url))
                            entry.update(
                                status="deferred",
                                detail="Transient fetch failure; queued for a longer retry: "
                                + str(exc),
                            )
                        else:
                            if is_retry:
                                recovery[url]["state"] = "exhausted"
                                for previous in job["pages"]:
                                    if (
                                        previous.get("url") == url
                                        and previous.get("status") == "deferred"
                                    ):
                                        previous.update(
                                            status="retry exhausted",
                                            detail="The bounded recovery request failed; this source remains unresolved.",
                                        )
                            entry.update(status="error", detail=str(exc) or type(exc).__name__)
                            hospital["incomplete_sources"] = (
                                hospital.get("incomplete_sources", 0) + 1
                            )
                    save(job)
                if queue:
                    focus.defer(
                        hospital,
                        queue,
                        routes,
                        "Focused page budget or early-stop frontier; follow-up available",
                    )
                hospital["required_details"] = required_details(job, hospital)
                hospital["retry_summary"] = retry_summary(recovery)
                hospital["stop_reason"] = hospital.get("stop_reason") or (
                    "Stopped"
                    if job.get("cancel_requested")
                    else "Required details found"
                    if hospital["required_details"]["complete"] and not queue
                    else "Page limit reached"
                    if queue
                    else "Available routes checked"
                )
                provider_pages = [
                    page
                    for page in job["pages"]
                    if page.get("provider_index") == hospital_index
                    and page.get("status") not in ("discovery warning", "deferred")
                ]
                if provider_pages and not any(
                    page.get("status") in ("read", "partial") for page in provider_pages
                ):
                    hospital["coverage_status"] = "blocked or unavailable"
                    hospital["stop_reason"] = "No source pages could be read; coverage incomplete"
                else:
                    hospital["coverage_status"] = (
                        "incomplete"
                        if queue
                        or hospital.get("incomplete_sources")
                        or hospital.get("focused_deferred_routes")
                        or hospital.get("sitemap_discovery_limited")
                        else "checked available routes"
                    )
                if hospital.get("incomplete_sources"):
                    job["warnings"].append(
                        f"{hospital['name']}: some sources could not be read; coverage is incomplete."
                    )
                hospital["remaining_routes"] = len(queue)
                hospital["attempted_pages"] = attempted
                hospital["discovered_routes"] = len(scheduled)
                if queue and hospital["stop_reason"] in (
                    "Stopped",
                    "Page limit reached",
                ):
                    job["warnings"].append(
                        f"{hospital['name']}: {len(queue)} discovered routes remain because the scan stopped or reached its page limit."
                    )
                checkpoint(job, hospital_index + 1)
                save(job)
        job["status"] = "cancelled" if job.get("cancel_requested") else "completed"
    except asyncio.CancelledError:
        job["status"] = "paused"
        job["warnings"].append(
            "The server stopped during this scan. Resume to continue from the last saved page checkpoint."
        )
        raise
    except Exception as exc:
        job.update(status="failed", error=str(exc))
    finally:
        job["current_url"] = ""
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        await asyncio.to_thread(save, job)
