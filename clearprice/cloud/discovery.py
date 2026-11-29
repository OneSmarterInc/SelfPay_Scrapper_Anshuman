"""Durable pricing-first routing; Apify renders HTML, local workers read documents."""

import asyncio
import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from clearprice.cloud.store import now
from clearprice.directory.matching import location_scope_issue
from clearprice.extraction.contacts import extract_contacts
from clearprice.extraction.html import extract_html
from clearprice.extraction.imaging import enrich
from clearprice.scraping.crawler import (
    AGENT,
    canonical,
    early_stop_reason,
    fetch,
    route_priority,
    same_site,
)


def enable(ledger, key):
    job = ledger.job(key)
    if any(
        b["state"]
        in ("submitting", "submission_unknown", "running", "downloading", "billing_pending")
        for b in ledger.list_batches(key)
    ):
        raise ValueError("Wait for active runs and billing before enabling website discovery.")
    if job.get("crawl_mode"):
        return
    ledger.update_job(
        key,
        crawl_mode="pricing-first-v1",
        crawl_state={"centers": {}, "processed": []},
        pilot_approved=False,
        crawl_pilot_complete=False,
        status="paused",
    )
    ledger.event(
        key,
        "Website discovery enabled; saved pages reused. A discovery pilot is required before bulk.",
    )


def enqueue(center, url, parent=None, label="", verify=False):
    try:
        url = canonical(urljoin(parent or center["seed"], url))
    except (ValueError, TypeError):
        return
    if not same_site(url, center["seed"]):
        if route_priority(url, label) == 0 and url not in center["external"]:
            center["external"].append(url)
        return
    if re.search(r"\.(jpg|jpeg|png|gif|svg|webp|zip|mp4|css|js|ico|woff2?)(\?|$)", url, re.I):
        return
    identity = url + ("#verification" if verify else "")
    if identity in center["visited"]:
        return
    priority = route_priority(url, label)
    if identity in center["queue"]:
        center["queue"][identity]["priority"] = min(priority, center["queue"][identity]["priority"])
        return
    route = list(center["routes"].get(parent, [])) + [
        {"url": url, "via": "Verification fetch" if verify else label or "Internal link"}
    ]
    center["queue"][identity] = {"url": url, "priority": priority, "route": route, "verify": verify}
    center["routes"].setdefault(url, route)


def document_kind(url):
    path = urlsplit(url).path.lower()
    return path.endswith((".pdf", ".xml", ".txt", ".csv", ".json"))


async def read_document(url, seed):
    """Reuse public-address checks, redirect restrictions and the 100 MB file limit."""
    from pypdf import PdfReader

    from clearprice.extraction.imaging import extract_mrf
    from clearprice.extraction.ocr import ocr_page
    from clearprice.extraction.pdf import extract_pdf_page

    async with httpx.AsyncClient(timeout=60, headers={"User-Agent": AGENT}) as client:
        origin = urlsplit(seed)._replace(path="", query="", fragment="").geturl()
        robot = RobotFileParser()
        try:
            _, _, robots = await fetch(client, origin + "/robots.txt", seed)
            robot.parse(robots.decode("utf-8", "replace").splitlines())
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (404, 410):
                raise
            robot.parse([])
        if not robot.can_fetch(AGENT, url):
            raise ValueError("Blocked by robots.txt")
        delay = float(robot.crawl_delay(AGENT) or 0.6)
        if delay > 60:
            raise ValueError("Robots crawl delay requires manual follow-up")
        await asyncio.sleep(max(0.6, delay))
        final, content_type, raw = await fetch(client, url, seed)
    item = {
        "requestedUrl": url,
        "url": final,
        "links": [],
        "retrievedAt": now(),
        "local_prices": [],
        "content": "",
    }
    if raw.startswith(b"%PDF") or "pdf" in content_type:
        reader = PdfReader(io.BytesIO(raw))
        text = []
        errors = []
        for number, page in enumerate(reader.pages, 1):
            rows, characters = extract_pdf_page(page, final, number)
            text.append(page.extract_text() or "")
            if characters < 80 or (not rows and bool(page.images)):
                try:
                    extra, _ = ocr_page(raw, number, final)
                    rows.extend(extra)
                except Exception:
                    errors.append(f"OCR failed on page {number}")
            item["local_prices"].extend(rows)
        item["content"] = "\n".join(text)
        item["document_warnings"] = errors
        item["document_pages"] = len(reader.pages)
    elif "xml" in content_type or urlsplit(url).path.lower().endswith(".xml"):
        root = ET.fromstring(raw)
        item["links"] = [
            {"url": el.text, "text": "Sitemap entry"}
            for el in root.iter()
            if el.tag.split("}")[-1] == "loc" and el.text
        ]
        item["content"] = "Sitemap discovery"
    else:
        item["content"] = raw.decode("utf-8", "replace")
        # robots.txt and cms-hpt.txt can point to sitemaps and price files.
        item["links"] = [
            {"url": u.rstrip(".,;"), "text": "Discovery file"}
            for u in re.findall(r'https?://[^\s<>"\']+', item["content"])
        ]
        if (
            "csv" in content_type
            or "json" in content_type
            or urlsplit(url).path.lower().endswith((".csv", ".json"))
        ):
            item["local_prices"] = extract_mrf(raw, final)
    return item


def add_batch(ledger, key, entries, phase, local=False, item=None, early_retry_of=None):
    """Called under RunnerLock; append without rewriting old paid inputs or run IDs."""
    with ledger.db() as db:
        db.execute("BEGIN IMMEDIATE")
        position = db.execute(
            "SELECT COALESCE(MAX(position),-1)+1 FROM batches WHERE job_id=?", (key,)
        ).fetchone()[0]
        batch_id = f"{key}-{position + 1}"
        body = dict(
            id=batch_id,
            job_id=key,
            position=position,
            entries=entries,
            offset=0,
            created_at=now(),
            error="",
            remote_status="",
            retry_count=0,
            crawl_phase=phase,
            kind="local" if local else "cloud",
        )
        if early_retry_of:
            body["early_retry_of"] = early_retry_of
        if local:
            body.update(download_complete=True, item_count=1, retrieved_at=now())
        db.execute(
            "INSERT INTO batches(id,job_id,position,state,actual,settled,body) VALUES (?,?,?,?,?,?,?)",
            (
                batch_id,
                key,
                position,
                "downloaded" if local else "pending",
                0 if local else None,
                int(local),
                json.dumps(body),
            ),
        )
        if local:
            db.execute("INSERT INTO items VALUES (?,?,?)", (batch_id, 0, json.dumps(item)))
    return batch_id


def process_item(center, entry, item, proof, local=False):
    url = entry["url"]
    route = entry.get("crawl_route") or [{"url": url, "via": "Submitted primary URL"}]
    center["routes"][url] = route
    debug = item.get("#debug") or {}
    final = item.get("url") or debug.get("loadedUrl") or url
    if (
        item.get("#error")
        or item.get("error")
        or (isinstance(debug.get("statusCode"), int) and debug["statusCode"] >= 400)
    ):
        center["errors"][url] = "Fetch failed; pricing availability is unknown"
        return
    if not same_site(final, center["seed"]):
        center["external"].append(final)
        return
    raw = item.get("html") or ""
    text = item.get("content") or ""
    if not text.strip() and not (local and item.get("local_prices")):
        center["errors"][url] = "No readable content"
        return
    center["errors"].pop(url, None)
    prices = item.get("local_prices", []) if local else extract_html(raw, final)
    candidates = [r for r in (enrich(p) for p in prices) if r]
    scoped = all(
        not location_scope_issue(dict(owner, urls=[center["seed"]]), final)
        for owner in center["records"]
    )
    # Shared network URLs do not establish branch applicability for early stopping.
    scoped = scoped and len(center["records"]) == 1
    eligible = [
        r
        for r in candidates
        if scoped
        and r.get("price_type") == "self-pay / cash"
        and r.get("currency") == "USD"
        and not r.get("extraction_issues")
    ]
    for price in eligible:
        signature = hashlib.sha256(
            json.dumps(
                {
                    k: price.get(k)
                    for k in ("service", "amount", "currency", "price_type", "modality", "contrast")
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        previous = center["price_proofs"].get(signature)
        if previous and previous != proof:
            center["found"]["price"] = True
        else:
            center["price_proofs"][signature] = proof
    if eligible and not center["found"]["price"] and not entry.get("verify"):
        enqueue(center, url, url, "Pricing verification", verify=True)
    contacts, _ = extract_contacts(raw, final) if raw else ([], [])
    if scoped:
        for contact in contacts:
            if contact.get("scope_issues"):
                continue
            field = {
                "Current supported call number": "phone",
                "Current supported address": "address",
                "Current usable email": "email",
            }.get(contact["field"])
            if field and contact.get("value"):
                center["found"][field] = True
    if center["found"]["price"] and route_priority(url) != 0:
        center["contact_pages"] += 1
    links = list(item.get("links") or [])
    if raw:
        links.extend(
            {"url": urljoin(final, a["href"]), "text": a.get_text(" ", strip=True)}
            for a in BeautifulSoup(raw, "html.parser").select("a[href]")
        )
    for link in links:
        if isinstance(link, dict) and isinstance(link.get("url"), str):
            enqueue(center, link["url"], url, link.get("text", ""))
    if item.get("document_warnings"):
        center["errors"][url] = "; ".join(item["document_warnings"])


def advance(ledger, key, phase, allow_schedule=True, reader=None):
    job = ledger.job(key)
    if not job.get("crawl_mode"):
        return False
    state = job.get("crawl_state") or {"centers": {}, "processed": []}
    rows = ledger.list_batches(key)
    pilot_seeds = {e["url"] for e in rows[0]["entries"]}
    centers = state["centers"]
    processed = set(state["processed"])
    for entry in job["manifest"]["entries"]:
        seed = entry["url"]
        if seed not in centers:
            c = centers[seed] = dict(
                seed=seed,
                records=entry["records"],
                queue={},
                visited=[],
                routes={},
                external=[],
                errors={},
                found=dict(price=False, phone=False, address=False, email=False),
                price_proofs={},
                contact_pages=0,
                stop_reason="",
            )
            enqueue(c, seed, None, "Submitted source URL")
            origin = urlsplit(seed)._replace(path="/", query="", fragment="").geturl()
            enqueue(c, origin, seed, "Website root / pricing discovery")
            for path in ("robots.txt", "sitemap.xml", "cms-hpt.txt"):
                enqueue(c, urljoin(origin, path), seed, "Pricing discovery file")
    batch_map = {b["id"]: b for b in rows}
    sources = ledger.item_sources(key)
    returned = {(batch_id, url) for batch_id, _, url in sources}
    # Submitted routes are never scheduled again, even after an interruption.
    for batch in rows:
        for entry in batch["entries"]:
            seed = entry.get("seed_url", entry["url"])
            c = centers.get(seed)
            if not c:
                continue
            # Revisit old DOM-only document results locally; recover only unreturned legacy inputs.
            if not batch.get("crawl_phase") and (
                document_kind(entry["url"])
                or (
                    batch["state"] in ("failed", "downloaded")
                    and (batch["id"], entry["url"]) not in returned
                )
            ):
                continue
            identity = entry["url"] + ("#verification" if entry.get("verify") else "")
            if identity not in c["visited"]:
                c["visited"].append(identity)
            c["queue"].pop(identity, None)
    processed_this_tick = 0
    entry_indexes = {}
    for batch_id, offset, requested in sources:
        marker = f"{batch_id}:{offset}"
        if marker in processed:
            continue
        batch = batch_map[batch_id]
        try:
            requested = canonical(requested) if requested else None
        except (ValueError, TypeError):
            requested = None
        if batch_id not in entry_indexes:
            entry_indexes[batch_id] = {canonical(e["url"]): e for e in batch["entries"]}
        entry = entry_indexes[batch_id].get(requested)
        if entry:
            seed = entry.get("seed_url", entry["url"])
            if phase == "pilot" and seed not in pilot_seeds:
                continue
            item = ledger.item_at(batch_id, offset)
            if item is not None:
                process_item(
                    centers[seed],
                    entry,
                    item,
                    batch.get("run_id") or batch_id,
                    local=batch.get("kind") == "local",
                )
        processed.add(marker)
        processed_this_tick += 1
        if phase == "bulk" and processed_this_tick >= 20:
            state["processed"] = sorted(processed)
            ledger.update_job(key, crawl_state=state)
            return True
    eligible = [c for seed, c in centers.items() if phase == "bulk" or seed in pilot_seeds]
    in_flight = {
        e.get("seed_url", e["url"])
        for b in rows
        if b["state"]
        in (
            "pending",
            "submitting",
            "running",
            "downloading",
            "billing_pending",
            "submission_unknown",
        )
        for e in b["entries"]
    }
    work = []
    for c in eligible:
        if c["seed"] in in_flight:
            continue
        queue = [(v["priority"], 0, v["url"]) for v in c["queue"].values()]
        coverage = {
            "found": c["found"],
            "complete": all(c["found"][k] for k in ("price", "phone", "address")),
        }
        reason = early_stop_reason(coverage, queue, c["contact_pages"])
        if reason:
            c["stop_reason"] = reason
            continue
        if not c["queue"]:
            c["stop_reason"] = (
                "Discovered routes checked; gaps remain"
                if c["errors"] or not c["found"]["price"]
                else "Discovered routes checked"
            )
            continue
        c["stop_reason"] = ""
        identity, route = min(
            c["queue"].items(),
            key=lambda pair: (pair[1]["priority"], len(pair[1]["route"]), pair[0]),
        )
        work.append((route["priority"], c["seed"], identity, route, c))
    if allow_schedule:
        local_count = 0
        cloud = []
        pending_urls = {
            e["url"]
            for b in rows
            if (
                b["state"]
                in ("submitting", "running", "downloading", "billing_pending", "submission_unknown")
                or (
                    b["state"] == "pending"
                    and (phase == "bulk" or b["position"] == 0 or b.get("crawl_phase") == "pilot")
                )
            )
            for e in b["entries"]
        }
        for _, seed, identity, route, c in sorted(work, key=lambda w: (w[0], w[1])):
            if route["url"] in pending_urls:
                continue
            pending_urls.add(route["url"])
            entry = dict(
                url=route["url"],
                records=c["records"],
                seed_url=seed,
                crawl_route=route["route"],
                verify=route["verify"],
            )
            if document_kind(entry["url"]):
                if local_count >= 2:
                    continue
                try:
                    item = (reader or (lambda u, s: asyncio.run(read_document(u, s))))(
                        entry["url"], seed
                    )
                except Exception as exc:
                    item = {
                        "requestedUrl": entry["url"],
                        "error": type(exc).__name__ + ": document unavailable",
                    }
                add_batch(ledger, key, [entry], phase, local=True, item=item)
                local_count += 1
            else:
                cloud.append(entry)
                if len(cloud) >= job["snapshot"]["batch_max"]:
                    break
        if cloud:
            add_batch(ledger, key, cloud, phase)
    state["processed"] = sorted(processed)
    complete = not work and not any(c["seed"] in in_flight for c in eligible)
    ledger.update_job(
        key, crawl_state=state, **({"crawl_pilot_complete": complete} if phase == "pilot" else {})
    )
    return not complete
