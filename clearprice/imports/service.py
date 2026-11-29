"""Provider identity, provenance, review-only proposals and retained original files."""

import base64
import hashlib
import json
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from clearprice.directory.matching import contact_scope_issue, location_scope_issue
from clearprice.directory.store import PRICE_FIELD, build_proposals
from clearprice.imports import formats
from clearprice.scraping.crawler import canonical

PROVIDERS = {
    "ihs": {
        "name": "Imaging Healthcare Specialists",
        "domain": "imaginghealthcare.com",
        "source_url": "https://www.imaginghealthcare.com/pricing/",
    },
    "inview": {
        "name": "Inview Imaging",
        "domain": "inviewimaging.com",
        "source_url": "https://inviewimaging.com/cash-prices/",
    },
    "firstlook": {
        "name": "First Look MRI",
        "domain": "firstlookmri.com",
        "source_url": "https://www.firstlookmri.com/book-your-package.html",
    },
}
MAX_BYTES = 10 * 1024 * 1024
CHECK = "imported document — manual source review required"


def prepare(payload, records):
    provider = PROVIDERS.get(payload["provider"])
    if not provider or payload["provider_approved"] is not True:
        raise ValueError("Choose a supported provider and confirm provider-approved use.")
    name = payload["name"]
    if len(name) > 200 or re.search(r"[/\\\x00-\x1f]", name):
        raise ValueError("Use a plain file name without folders or control characters.")
    suffix = Path(name).suffix.lower()
    if suffix not in (".pdf", ".csv", ".json", ".xlsx"):
        raise ValueError("Choose a text PDF, CSV, JSON or .xlsx file.")
    raw = base64.b64decode(payload["content"], validate=True)
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("File must contain data and be at most 10 MB.")
    source = canonical(payload["source_url"])
    if (
        re.search(r"\s|\\", source)
        or (urlsplit(source).hostname or "").removeprefix("www.") != provider["domain"]
    ):
        raise ValueError("The source URL must belong to the selected provider's official domain.")
    document_date = date.fromisoformat(payload["document_date"])
    if document_date > date.today():
        raise ValueError(
            "Document date cannot be in the future; record the publication/export date."
        )
    approval = payload["approval_reference"].strip()
    scope = payload["facility_scope"].strip()
    if not approval or not scope:
        raise ValueError("Approval reference and covered facility/network scope are required.")
    rid = payload.get("record_id", "").strip()
    baseline = next((r for r in records if r["id"] == rid), None) if rid else None
    if rid and (
        not baseline
        or not any(
            (urlsplit(u).hostname or "").removeprefix("www.") == provider["domain"]
            for u in baseline.get("urls", [])
        )
    ):
        raise ValueError(
            "Directory record not found or its source domain does not match this provider."
        )
    digest = hashlib.sha256(raw).hexdigest()
    metadata = dict(
        provider=payload["provider"],
        provider_name=provider["name"],
        name=name,
        suffix=suffix,
        sha256=digest,
        bytes=len(raw),
        source_url=source,
        document_date=document_date.isoformat(),
        approval_reference=approval,
        facility_scope=scope,
        approval_basis="User attestation of provider-approved use; not independently authenticated",
    )
    identity = hashlib.sha256(json.dumps([metadata, rid], sort_keys=True).encode()).hexdigest()
    key = "document-" + identity
    metadata["id"] = key
    now = datetime.now(timezone.utc).isoformat()
    prices, contacts, warnings = (
        formats.pdf(raw, source) if suffix == ".pdf" else formats.structured(raw, suffix, source)
    )
    if not prices and not contacts:
        raise ValueError(
            "No readable imaging prices or valid contacts found. Use a text PDF or the export template; scanned PDFs need a provider text export."
        )
    route = [
        {
            "url": source,
            "via": "Provider-approved local import: " + name + "; approval reference: " + approval,
        }
    ]
    common = dict(
        hospital=provider["name"],
        record_id=rid,
        source_url=source,
        retrieved_at=now,
        content_sha256=digest,
        crawl_route=route,
        document_import=metadata,
        review="unreviewed",
        scan_provider_index=0,
    )
    note = f"Uploaded {name}, dated {document_date.isoformat()}. Approval reference: {approval}. Covered scope: {scope}. User-attested provider authorization; the live website was not rechecked. Verify original file, current applicability and exact branch before approving."
    for number, row in enumerate(prices):
        row.update(
            common,
            id=hashlib.sha256(f"{key}|price|{number}".encode()).hexdigest()[:24],
            baseline_scope=baseline.get("baseline", "") if baseline else "",
            verification_status=CHECK,
            verification_note=note,
            confidence="needs review",
        )
        issue = location_scope_issue(baseline, source)
        if issue:
            row.setdefault("extraction_issues", []).append(issue)
    for row in contacts:
        row.update(common, verification_status=CHECK, verification_note=note)
        row["scope"] = row.get("scope", "") + " | Covered scope: " + scope
        issues = list(row.get("scope_issues", []))
        issues += [
            x
            for x in (contact_scope_issue(baseline, row), location_scope_issue(baseline, source))
            if x
        ]
        row["scope_issues"] = list(dict.fromkeys(issues))
    page = dict(
        common,
        url=source,
        status="partial" if warnings else "read",
        detail=f"Imported {name}; {len(prices)} price and {len(contacts)} contact observations. Live site not rechecked.",
        provider_index=0,
    )
    job = dict(
        id=key,
        created_at=now,
        status="completed",
        provider="document",
        document_import=metadata,
        hospitals=[
            dict(
                name=provider["name"],
                url=source,
                record_id=rid,
                coverage_status="imported document only",
                stop_reason="Uploaded document processed; live website coverage remains unverified",
            )
        ],
        baseline_records=[baseline] if baseline else [],
        results=prices,
        contacts=contacts,
        pages=[page],
        entities=[],
        warnings=warnings + [note],
        current_url="",
        cancel_requested=False,
        max_pages=None,
        max_depth=None,
        concurrency=1,
        extraction_version=7,
        enrichment_status="ready",
    )
    return job, raw


def proposals(job, records):
    items = build_proposals(job, records)
    indexed = {r["id"]: r for r in records}
    for price in job["results"]:
        baseline = indexed.get(price.get("record_id"))
        if (
            not baseline
            or price.get("review") == "rejected"
            or price["price_type"] != "self-pay / cash"
            or price["currency"] != "USD"
            or price.get("extraction_issues")
        ):
            continue
        value = f"{price['service']}: USD {price['amount']} ({price['qualifier']}; {price.get('contrast', 'not specified')}; code {price.get('cpt') or 'not stated'})"
        items.append(
            dict(
                kind="price_evidence",
                record_id=baseline["id"],
                record_name=baseline["name"],
                field=PRICE_FIELD,
                value=value,
                old_value=baseline["source"].get(PRICE_FIELD, ""),
                evidence=price["evidence"],
                scope=price.get("context", "") + " | " + job["document_import"]["facility_scope"],
                source_url=price["source_url"],
                retrieved_at=price["retrieved_at"],
                scan_id=job["id"],
                crawl_route=price["crawl_route"],
                content_sha256=price["content_sha256"],
                source_result_ids=[price["id"]],
            )
        )
    for item in items:
        item.update(
            status="needs_review",
            verification_status=CHECK,
            verification_note=job["warnings"][-1],
            document_import=job["document_import"],
        )
    return items


def original_path(data, job):
    key = job["id"]
    if not re.fullmatch(r"document-[a-f0-9]{64}", key) or job.get("provider") != "document":
        raise ValueError("Not a provider document import.")
    suffix = job["document_import"]["suffix"]
    if suffix not in (".pdf", ".csv", ".json", ".xlsx"):
        raise ValueError("Invalid retained source type.")
    return Path(data) / "provider-documents" / key / ("source" + suffix)


def retain(data, job, raw):
    path = original_path(data, job)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_bytes(raw)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path
