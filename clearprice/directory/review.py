"""Bounded review payload: proposals and current fields, without rebuilding raw scans."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing

from clearprice.directory.comparison import describe
from clearprice.directory.matching import FacilityIndex
from clearprice.directory.proposal_index import install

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
PRICE_FIELDS = (
    "MRI self-pay (USD)",
    "CT self-pay (USD)",
    "Current supported offer / price scope",
    "New self-pay price evidence",
    "Imported MRI/CT price findings",
)


def paged_proposals(db, scope):
    clauses, params = [], []
    if scope["scan"]:
        clauses.append("scan_id=?")
        params.append(scope["scan"])
    if scope["kind"] == "price_findings":
        clauses.append("field IN (" + ",".join("?" for _ in PRICE_FIELDS) + ")")
        params.extend(PRICE_FIELDS)
    elif scope["kind"]:
        clauses.append("kind=?")
        params.append(scope["kind"])
    if scope["query"].strip():
        clauses.append("instr(search_text,?)>0")
        params.append(scope["query"].strip().lower())
    filters = " AND ".join(["1=1", *clauses])
    actionable = [
        dict(id=key, kind=kind, status=status, blocked_reason=reason)
        for key, kind, status, reason in db.execute(
            "SELECT id,kind,status,blocked_reason FROM proposal_index "
            "WHERE status IN ('pending','approved','needs_review') AND " + filters,
            params,
        )
    ]
    status = scope["status"]
    if status == "unresolved":
        filters += " AND status IN ('pending','needs_review')"
    elif status:
        filters += " AND status=?"
        params.append(status)
    groups = (
        "SELECT group_key, MAX(ord) AS newest FROM proposal_index WHERE "
        + filters
        + " GROUP BY group_key"
    )
    total = db.execute("SELECT COUNT(*) FROM (" + groups + ")", params).fetchone()[0]
    size = scope["limit"]
    offset = min(scope["offset"], max(0, (total - 1) // size) * size)
    page = groups + " ORDER BY newest DESC LIMIT ? OFFSET ?"
    keys = [row[0] for row in db.execute(page, [*params, size, offset])]
    count = db.execute("SELECT COUNT(*) FROM proposal_index WHERE " + filters, params).fetchone()[0]
    raw = []
    for key in keys:
        for (body,) in db.execute(
            "SELECT p.body FROM proposal_index CROSS JOIN proposals p USING(id) "
            "WHERE group_key=? AND " + filters + " ORDER BY ord DESC",
            [key, *params],
        ):
            item = json.loads(body)
            raw.append({name: item[name] for name in KEYS if name in item})
    return raw, actionable, {"total": total, "offset": offset, "limit": size, "matches": count}


def read_queue(path, jobs, scope=None):
    with closing(sqlite3.connect(path, timeout=30)) as db:
        if scope:
            install(db)
        db.execute("BEGIN")
        records = []
        actionable, page, counts = [], None, {}
        if scope:
            raw, actionable, page = paged_proposals(db, scope)
            counts = dict(db.execute("SELECT status,COUNT(*) FROM proposal_index GROUP BY status"))
            duplicates = [
                row["id"]
                for row in actionable
                if row["kind"] == "new_record" and row["status"] == "pending"
            ]
            needs_locations = duplicates or any(row.get("kind") == "new_record" for row in raw)
            ids = {row["record_id"] for row in raw if row.get("record_id")}
            if needs_locations:
                rows = db.execute("SELECT body FROM records")
            else:
                rows = (
                    row
                    for key in ids
                    for row in db.execute("SELECT body FROM records WHERE id=?", (key,))
                )
            record_count = db.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        else:
            rows = db.execute("SELECT body FROM records")
        for (body,) in rows:
            r = json.loads(body)
            records.append(
                {
                    **{k: r.get(k, "") for k in ("id", "name", "city", "state", "urls")},
                    "source": {k: r.get("source", {}).get(k, "") for k in FIELDS},
                }
            )
        # Exclude bulky workbook originals and repeated review metadata from the transport.
        if not scope:
            args = sum(([k, "$." + k] for k in KEYS), [])
            sql = (
                "SELECT json_object("
                + ",".join("?,json_extract(body,?)" for k in KEYS)
                + ") FROM proposals ORDER BY rowid DESC"
            )
            raw = [json.loads(body) for (body,) in db.execute(sql, args)]
            record_count = len(records)
        else:
            if duplicates:
                facilities = FacilityIndex(records)
                actions = {row["id"]: row for row in actionable}
                for key in duplicates:
                    body = db.execute("SELECT body FROM proposals WHERE id=?", (key,)).fetchone()
                    item = json.loads(body[0])
                    if facilities.candidates(
                        item["value"], exclude_id=item.get("applied_record_id")
                    ):
                        actions[key]["duplicate_candidates"] = [True]
    indexed = {r["id"]: r for r in records}
    groups = {}
    proposals = []
    facilities = FacilityIndex(records) if any(p.get("kind") == "new_record" for p in raw) else None
    for p in raw:
        p = {k: v for k, v in p.items() if v is not None}
        if p["kind"] == "price_evidence":
            # Price observations are additive. Do not reparse accumulated historical
            # price fields as a single exam or repeat them for every finding.
            source = indexed.get(p.get("record_id"), {}).get("source", {})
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
            "hospital_count": j.get("hospital_count", len(j.get("hospitals", []))),
            "hospital_name": j.get(
                "hospital_name", (j.get("hospitals") or [{}])[0].get("name", "")
            ),
        }
        for j in jobs
    ]
    return {
        "review": {
            "proposals": proposals,
            "counts": counts if scope else dict(Counter(p["status"] for p in proposals)),
        },
        "centers": list(groups.values()),
        "jobs": brief,
        "record_count": record_count,
        **({"page": page, "actionable": actionable} if scope else {}),
    }
