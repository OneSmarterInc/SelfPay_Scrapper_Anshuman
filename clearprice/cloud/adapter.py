"""Turn remote content into ordinary local review evidence, never approved prices."""

import copy
import hashlib
import html
import json
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from clearprice.directory.store import build_proposals
from clearprice.extraction.contacts import extract_contacts
from clearprice.extraction.html import extract_html
from clearprice.extraction.imaging import enrich
from clearprice.storage.snapshots import replace_snapshot


def url_key(url):
    p = urlsplit(url or "")
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or "/", p.query, ""))


def content_html(item):
    raw = item.get("html")
    if isinstance(raw, str) and raw.strip():
        return raw
    text = item.get("content") or item.get("text") or item.get("markdown")
    if not isinstance(text, str) or not text.strip():
        return None
    lines = []
    for line in text.splitlines():
        tag = "h2" if re.match(r"^#{1,6}\s", line) else "p"
        lines.append(f"<{tag}>" + html.escape(re.sub(r"^#{1,6}\s", "", line)) + f"</{tag}>")
    return "\n".join(lines)


def import_job(ledger, key, repository, existing=None, max_batches=None):
    task = ledger.job(key)
    job_id = "apify-" + key
    batch_map = {b["id"]: b for b in ledger.list_batches(key) if b.get("download_complete")}
    if not batch_map:
        raise ValueError("No downloaded dataset is available to import")
    old = existing or {}
    imported = set(old.get("apify_imported_batches", []))
    if "apify_imported_batches" not in old:
        old_runs = {p.get("apify_run_id") for p in old.get("pages", []) if p.get("apify_run_id")}
        imported.update(b["id"] for b in batch_map.values() if b["run_id"] in old_runs)
    offsets = dict(old.get("apify_import_offsets", {}))
    for batch_id in imported & batch_map.keys():
        batch = batch_map[batch_id]
        offsets.setdefault(batch_id, batch.get("resurrection_base_offset", batch.get("offset", 0)))
    new_batches = {
        batch_id: batch
        for batch_id, batch in batch_map.items()
        if batch_id not in imported or batch.get("offset", 0) > offsets[batch_id]
    }
    if max_batches is not None:
        selected = {}
        items_selected = 0
        for batch_id, batch in new_batches.items():
            count = batch.get("item_count") or 0
            if selected and (len(selected) >= max_batches or items_selected + count > 100):
                break
            selected[batch_id] = batch
            items_selected += count
        new_batches = selected
    records = repository.directory()["records"]
    indexed = {r["id"]: r for r in records}
    job = dict(
        id=job_id,
        created_at=task["created_at"],
        status="completed",
        provider="apify",
        apify_job_id=key,
        hospitals=[],
        baseline_records=[],
        pages=[],
        results=[],
        contacts=[],
        entities=[],
        warnings=[],
        current_url="",
        max_pages=None,
        max_depth=None,
        concurrency=task["config"]["concurrency"],
        extraction_version=7,
        enrichment_status="ready",
        cancel_requested=False,
        apify_spending=ledger.summary(key)["money"],
    )
    for collection in (
        "hospitals",
        "baseline_records",
        "pages",
        "results",
        "contacts",
        "entities",
        "warnings",
    ):
        job[collection] = list(old.get(collection, []))
    previous_sizes = {kind: len(job[kind]) for kind in ("results", "contacts", "entities")}
    targets = {}
    covered = set()
    unmatched = []
    seen_hospitals = {(h.get("record_id"), h["url"]) for h in job["hospitals"]}
    seen_baselines = {r["id"] for r in job["baseline_records"]}
    seen_pages = {
        (p.get("record_id"), p.get("source_url"), p.get("content_sha256"))
        for p in job["pages"]
        if p.get("status") == "read"
    }
    prior_covered = {
        (p.get("apify_run_id"), url_key(p.get("requested_source_url") or p.get("source_url")))
        for p in job["pages"]
        if p.get("status") == "read" and p.get("apify_run_id")
    }
    for batch in new_batches.values():
        for entry in batch["entries"]:
            targets[(batch["id"], url_key(entry["url"]))] = entry
            for owner in entry["records"]:
                identity = (owner["record_id"], entry["url"])
                if identity not in seen_hospitals:
                    job["hospitals"].append(
                        dict(name=owner["name"], record_id=owner["record_id"], url=entry["url"])
                    )
                    if owner["record_id"] in indexed and owner["record_id"] not in seen_baselines:
                        job["baseline_records"].append(indexed[owner["record_id"]])
                        seen_baselines.add(owner["record_id"])
                    seen_hospitals.add(identity)
    for batch_id, offset, item in ledger.items(key, new_batches):
        if offset < offsets.get(batch_id, 0):
            continue
        batch = new_batches[batch_id]
        debug = item.get("#debug") if isinstance(item.get("#debug"), dict) else {}
        requested = (
            item.get("requestedUrl")
            or item.get("originalUrl")
            or debug.get("url")
            or item.get("url")
        )
        if not isinstance(requested, str):
            unmatched.append((batch_id, offset))
            continue
        entry = targets.get((batch_id, url_key(requested)))
        if not entry:
            unmatched.append((batch_id, offset))
            continue
        source = item.get("url") or debug.get("loadedUrl") or requested
        if not isinstance(source, str) or urlsplit(source).scheme not in ("http", "https"):
            source = requested
        local = batch.get("kind") == "local"
        raw = content_html(item)
        if local and item.get("local_prices") and not raw:
            raw = "<p>PDF extracted locally; verify source page.</p>"
        error = item.get("error") or item.get("#error") or (item.get("success") is False)
        if (
            item.get("extractionFormat") == "clearprice-dom-v1"
            and not str(item.get("content") or "").strip()
        ):
            error = True
        if isinstance(debug.get("statusCode"), int) and debug["statusCode"] >= 400:
            error = True
        if not raw or error or len(raw) > 5000000:
            job["warnings"].append("Apify returned unusable/oversized content for " + requested)
            continue
        covered.add((batch_id, url_key(requested)))
        job["warnings"].extend(item.get("document_warnings", []) if local else [])
        via = (
            "Local document extraction"
            if local
            else f"Apify run {batch['run_id']} dataset item {offset}"
        )
        route = list(
            entry.get("crawl_route") or [{"url": entry["url"], "via": "Submitted primary URL"}]
        ) + [{"url": source, "via": via}]
        content_hash = hashlib.sha256(raw.encode()).hexdigest()
        prices = [
            r
            for r in (
                enrich(p)
                for p in (item.get("local_prices", []) if local else extract_html(raw, source))
            )
            if r
        ]
        contacts, _ = extract_contacts(raw, source)
        for owner in entry["records"]:
            row = indexed.get(owner["record_id"])
            shared = len(entry["records"]) > 1
            applicability = (
                ["Shared URL: verify which original facility this value belongs to"]
                if shared
                else []
            )
            if not row or row.get("name", "").casefold() != owner["name"].casefold():
                applicability.append(
                    "Original record is absent or its name differs in the current directory"
                )
            if url_key(source) != url_key(entry["url"]):
                applicability.append("Returned URL differs from submitted URL; verify location")
            common = dict(
                record_id=owner["record_id"],
                hospital=owner["name"],
                source_url=source,
                crawl_route=route,
                retrieved_at=batch.get("retrieved_at", batch["created_at"]),
                content_sha256=content_hash,
                apify_run_id=batch["run_id"],
                apify_dataset_id=batch.get("dataset_id"),
                apify_item_offset=offset,
                requested_source_url=entry["url"],
                source_record_number=owner["record_number"],
                shared_record_ids=[r["record_id"] for r in entry["records"]],
            )
            page_key = (owner["record_id"], source, content_hash)
            if page_key in seen_pages:
                continue
            seen_pages.add(page_key)
            job["pages"].append(
                dict(
                    common,
                    url=source,
                    status="read",
                    matches=len(prices),
                    detail="Apify content; original page not independently rechecked",
                )
            )
            for original in prices:
                price = copy.deepcopy(original)
                price.update(common)
                price["id"] = hashlib.sha256(
                    (job_id + owner["record_id"] + source + original["id"]).encode()
                ).hexdigest()[:24]
                price.update(
                    method=original.get("method", "Local document extraction")
                    if local
                    else "Apify dataset / local extraction",
                    verification_status="not checked",
                    verification_note="Actor content may be transformed; verify the original source",
                    confidence="needs review",
                )
                price["extraction_issues"] = list(
                    dict.fromkeys(
                        price.get("extraction_issues", [])
                        + applicability
                        + ["Apify content has not been independently rechecked"]
                    )
                )
                job["results"].append(price)
            for original in contacts:
                contact = copy.deepcopy(original)
                contact.update(common)
                if applicability:
                    contact["scope_issues"] = applicability
                job["contacts"].append(contact)
    for (batch_id, url), entry in targets.items():
        if batch_id not in imported and (batch_id, url) not in covered:
            for owner in entry["records"]:
                job["pages"].append(
                    dict(
                        url=entry["url"],
                        hospital=owner["name"],
                        record_id=owner["record_id"],
                        status="error",
                        detail="No usable matching Apify output; this does not mean no published price",
                    )
                )
    if unmatched:
        job["warnings"].append(
            f"{len(unmatched)} unmatched dataset items retained in the local ledger; no center association guessed"
        )
    job["warnings"].append(
        "Apify pricing candidates require original-source verification; none are automatically approved or applied."
    )
    previous = old.get("apify_quality", {})
    requested_count = sum(batch_id not in imported for batch_id, _ in targets)
    usable_count = sum(
        batch_id not in imported or (new_batches[batch_id]["run_id"], url) not in prior_covered
        for batch_id, url in covered
    )
    job["apify_imported_batches"] = sorted(imported | new_batches.keys())
    offsets.update((batch_id, batch.get("offset", 0)) for batch_id, batch in new_batches.items())
    job["apify_import_offsets"] = offsets
    job["apify_remaining_batches"] = sum(
        batch_id not in offsets or batch.get("offset", 0) > offsets[batch_id]
        for batch_id, batch in batch_map.items()
    )
    job["apify_quality"] = dict(
        requested_urls=previous.get("requested_urls", 0) + requested_count,
        usable_urls=previous.get("usable_urls", 0) + usable_count,
        missing_urls=max(0, previous.get("missing_urls", 0) + requested_count - usable_count),
        unmatched_items=previous.get("unmatched_items", 0) + len(unmatched),
        price_candidates=len(job["results"]),
        contact_candidates=len(job["contacts"]),
    )
    if task.get("crawl_mode"):
        job["crawl_mode"] = task["crawl_mode"]
        job["crawl_coverage"] = [
            dict(
                seed=c["seed"],
                found=c["found"],
                stop_reason=c["stop_reason"] or "Paused / routes remaining",
                remaining=len(c["queue"]),
                errors=c["errors"],
                external=c["external"],
            )
            for c in task.get("crawl_state", {}).get("centers", {}).values()
        ]
        job["warnings"].append(
            "Website discovery: cloud HTML and local PDF/OCR. Unfinished queues and failed routes are not evidence of missing prices."
        )
    additions = dict(job, **{kind: job[kind][start:] for kind, start in previous_sizes.items()})
    repository.add_proposals(build_proposals(additions, records))
    job["warnings"] = list(dict.fromkeys(job["warnings"]))
    return job


def save_import(data, job):
    folder = Path(data)
    target = folder / (job["id"] + ".json")
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    replace_snapshot(temporary, target)
