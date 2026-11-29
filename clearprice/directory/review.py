"""Bounded review payload: proposals and current fields, without rebuilding raw scans."""

import json
import sqlite3
from collections import Counter
from contextlib import closing

from clearprice.directory.comparison import describe
from clearprice.directory.matching import FacilityIndex

FIELDS = [
    "Current supported address",
    "Current supported call number",
    "Current usable email",
    "MRI self-pay (USD)",
    "CT self-pay (USD)",
    "Current supported offer / price scope",
]
KEYS = [
    "id",
    "kind",
    "record_id",
    "record_name",
    "field",
    "value",
    "old_value",
    "source_url",
    "evidence",
    "scope",
    "scan_id",
    "status",
    "blocked_reason",
    "verification_status",
    "verification_note",
    "exam_scope",
    "retrieved_at",
    "created_at",
    "applied_record_id",
    "invalidation_reason",
    "crawl_route",
    "content_sha256",
    "source_result_ids",
    "document_import",
]


def read_queue(path, jobs):
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.execute("BEGIN")
        records = []
        for (body,) in db.execute("SELECT body FROM records"):
            r = json.loads(body)
            records.append(
                {
                    **{k: r.get(k, "") for k in ("id", "name", "city", "state", "urls")},
                    "source": {k: r.get("source", {}).get(k, "") for k in FIELDS},
                }
            )
        # Exclude bulky workbook originals and repeated review metadata from the transport.
        args = sum(([k, "$." + k] for k in KEYS), [])
        sql = (
            "SELECT json_object("
            + ",".join("?,json_extract(body,?)" for k in KEYS)
            + ") FROM proposals ORDER BY rowid DESC"
        )
        raw = [json.loads(body) for (body,) in db.execute(sql, args)]
    indexed = {r["id"]: r for r in records}
    groups = {}
    proposals = []
    facilities = FacilityIndex(records)
    for p in raw:
        p = {k: v for k, v in p.items() if v is not None}
        if p["kind"] == "price_evidence":
            # Price observations are additive. Do not reparse accumulated historical
            # price fields as a single exam or repeat them for every finding.
            source = indexed.get(p.get("record_id"), {}).get("source", {})
            import re

            modality = (
                "MRI"
                if re.search(r"\bMRI\b", str(p["value"]), re.I)
                else "CT"
                if re.search(r"\bCT\b", str(p["value"]), re.I)
                else ""
            )
            baseline = source.get(modality + " self-pay (USD)", "") if modality else ""
            p.update(
                old_value=baseline,
                comparison_old=baseline,
                comparison_label="Separate price evidence — verify exam and fee scope",
                comparison_tone="evidence",
            )
        else:
            p = describe(p, indexed.get(p.get("record_id")))
        if p["kind"] == "new_record":
            p["duplicate_candidates"] = facilities.candidates(
                p["value"], exclude_id=p.get("applied_record_id")
            )
        proposals.append(p)
        rid = p.get("record_id", "")
        r = indexed.get(rid, {})
        key = "record:" + rid if rid else "proposal:" + p["id"]
        if key not in groups:
            groups[key] = {
                "key": key,
                "record_id": rid,
                "name": r.get("name") or p.get("record_name", ""),
                "city": r.get("city", ""),
                "state": r.get("state", ""),
                "current": r.get("source", {}),
                "observations": [],
                "proposal_ids": [],
                "latest_extraction_version": 7,
            }
        g = groups[key]
        g["proposal_ids"].append(p["id"])
        fields = [(p.get("field", ""), p["value"])]
        if p["kind"] == "new_record":
            fields = [
                ("Current supported address", p["value"].get("address", "")),
                ("City / area", p["value"].get("city", "")),
                ("State", p["value"].get("state", "")),
            ]
        for field, value in fields:
            g["observations"].append(
                {
                    "field": field,
                    "value": value,
                    "old_value": p.get("comparison_old", ""),
                    "label": p["comparison_label"],
                    "status": p["status"],
                    "source_url": p.get("source_url", ""),
                    "scan_id": p.get("scan_id", ""),
                    "proposal_id": p["id"],
                    "proposal_ids": [p["id"]],
                    "issues": [p["blocked_reason"]]
                    if p.get("blocked_reason") and p["status"] == "needs_review"
                    else [],
                    "sources": [
                        {
                            "source_url": p.get("source_url", ""),
                            "crawl_route": p.get("crawl_route", []),
                        }
                    ],
                }
            )
    brief = [
        {
            "id": j["id"],
            "created_at": j["created_at"],
            "provider": j.get("provider", "local"),
            "hospital_count": len(j.get("hospitals", [])),
            "hospital_name": j.get("hospitals", [{}])[0].get("name", "")
            if j.get("hospitals")
            else "",
        }
        for j in jobs
    ]
    return {
        "review": {"proposals": proposals, "counts": dict(Counter(p["status"] for p in proposals))},
        "centers": list(groups.values()),
        "jobs": brief,
        "record_count": len(records),
    }
