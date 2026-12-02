"""Transactional working directory, proposals and reversible enrichment audit."""

import csv
import hashlib
import io
import json
import re
import sqlite3
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from clearprice.directory.directory_index import install as install_directory_index
from clearprice.directory.matching import (
    FacilityIndex,
    contact_scope_issue,
    field_key,
    location_scope_issue,
)
from clearprice.directory.proposal_index import install as install_proposal_index
from clearprice.extraction.contact_values import MULTI_FIELDS, contains
from clearprice.extraction.contact_values import append as append_contact
from clearprice.extraction.exams import exam_scope
from clearprice.extraction.quality import observation_key, proposal_key, qualify, source_issues

CONTACT_FIELDS = [
    "Current supported address",
    "Current supported call number",
    "Current usable email",
]
PRICE_FIELD = "New self-pay price evidence"
MISSING = re.compile(
    r"^(?:n/?a|none|unknown|not (?:available|listed|provided|published|found|verified)|missing|unverified|[-–—])$",
    re.I,
)


def now():
    return datetime.now(timezone.utc).isoformat()


def missing(value):
    return not str(value or "").strip() or bool(MISSING.fullmatch(str(value).strip()))


def has_numeric_price(value):
    return bool(
        re.search(
            "(?:\\$|USD)\\s*\\d|\\b\\d[\\d,]*(?:\\.\\d+)?\\s*(?:USD|dollars)|^\\d{2,}(?:\\.\\d+)?\\s+(?:without|with|per|to)|^\\s*\\d[\\d,]*(?:\\.\\d+)?\\s*$",
            str(value or ""),
            re.I,
        )
    )


def norm(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def summarize(records):
    return {
        "rows": len(records),
        "with_urls": sum(bool(r["urls"]) for r in records),
        "categories": dict(Counter(r["category"] for r in records)),
        "missing_fields": {
            f: sum(missing(r["source"].get(f)) for r in records) for f in CONTACT_FIELDS
        },
        "with_missing_contacts": sum(
            any(missing(r["source"].get(f)) for f in CONTACT_FIELDS) for r in records
        ),
    }


def refresh(record):
    source = record["source"]
    extra = []
    for field in [
        "Current official evidence",
        "Official pricing / program source",
        "Additional official sources",
        "Lead: Official sources",
        "Email source",
        "Phone source",
    ]:
        extra.extend(re.findall(r'https?://[^\s<>"\)]+', source.get(field, "")))
    record["urls"] = list(dict.fromkeys(record.get("urls", []) + extra))
    for attr, key in [
        ("name", "Center or operator"),
        ("city", "City / area"),
        ("state", "State"),
        ("category", "Record category"),
        ("scope", "Record scope"),
        ("baseline", "Current supported offer / price scope"),
        ("original_mri", "MRI self-pay (USD)"),
        ("original_ct", "CT self-pay (USD)"),
    ]:
        record[attr] = source.get(key, record.get(attr, ""))
    record["missing_fields"] = [f for f in CONTACT_FIELDS if missing(source.get(f))]
    record["missing_price_fields"] = [
        f
        for f in ["MRI self-pay (USD)", "CT self-pay (USD)"]
        if not has_numeric_price(source.get(f))
    ]
    record["new_price_evidence"] = source.get(PRICE_FIELD, "")
    return record


class Store:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(exist_ok=True, parents=True)
        self.path = self.folder / "enrichment.sqlite3"
        with self.connect() as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY, body TEXT NOT NULL); CREATE TABLE IF NOT EXISTS proposals(id TEXT PRIMARY KEY, body TEXT NOT NULL); CREATE TABLE IF NOT EXISTS audit(id TEXT PRIMARY KEY, body TEXT NOT NULL); CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);"
            )
            migrated = db.execute(
                "SELECT 1 FROM metadata WHERE key='legacy_proposals_v2'"
            ).fetchone()
            for stored in (
                []
                if migrated
                else db.execute(
                    "SELECT id,body FROM proposals WHERE COALESCE(json_extract(body,'$.proposal_version'),0)<2 AND json_extract(body,'$.status') NOT IN ('applied','invalidated')"
                ).fetchall()
            ):
                proposal = json.loads(stored[1])
                if proposal.get("proposal_version", 0) < 2 and proposal["status"] not in (
                    "applied",
                    "invalidated",
                ):
                    proposal.update(
                        status="invalidated",
                        invalidation_reason="Older draft proposal; regenerate from scan evidence before applying.",
                    )
                    db.execute(
                        "UPDATE proposals SET body=? WHERE id=?", (json.dumps(proposal), stored[0])
                    )
            db.execute("INSERT OR IGNORE INTO metadata VALUES ('legacy_proposals_v2','1')")
            initialized = db.execute(
                "SELECT value FROM metadata WHERE key='initialized'"
            ).fetchone()
            if not initialized:
                original = self.folder / "directory.json"
                if original.exists():
                    data = json.loads(original.read_text(encoding="utf-8"))
                    for row in data["records"]:
                        db.execute(
                            "INSERT OR IGNORE INTO records VALUES (?,?)",
                            (row["id"], json.dumps(refresh(row))),
                        )
                db.execute("INSERT INTO metadata VALUES ('initialized','1')")
        with self.connect() as db:
            from clearprice.directory.dashboard_cache import install

            install(db)
        with self.connect() as db:
            from clearprice.directory.audit_cache import install

            install(db)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def directory(self):
        with self.connect() as db:
            rows = db.execute("SELECT body FROM records ORDER BY rowid").fetchall()
        records = [refresh(json.loads(row[0])) for row in rows]
        return {"records": records, "summary": summarize(records)}

    def directory_page(self, query, category, gap, limit=20, offset=0, *, ids_only=False):
        filters, args = [], []
        if query.strip():
            filters.append("instr(lower_text(search_text), ?) > 0")
            args.append(query.strip().lower())
        if category:
            filters.append("category = ?")
            args.append(category)
        if gap == "any":
            filters.append("json_array_length(missing_fields) > 0")
        elif gap:
            filters.append(
                "(? IN (SELECT value FROM json_each(missing_fields)) "
                "OR ? IN (SELECT value FROM json_each(missing_prices)))"
            )
            args.extend((gap, gap))
        if ids_only:
            filters.append("has_urls")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self.connect() as db:
            install_directory_index(db)
            db.create_function("lower_text", 1, lambda text: text.lower())
            if ids_only:
                return {
                    "ids": [
                        row[0]
                        for row in db.execute(
                            "SELECT id FROM directory_index" + where + " ORDER BY ord", args
                        )
                    ]
                }
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) FROM directory_index" + where, args).fetchone()[0]
            offset = min(offset, max(0, (total - 1) // limit) * limit)
            rows = db.execute(
                "SELECT records.body FROM (SELECT id,ord FROM directory_index"
                + where
                + " ORDER BY ord LIMIT ? OFFSET ?) page "
                "JOIN records ON records.id=page.id ORDER BY page.ord",
                [*args, limit, offset],
            ).fetchall()
            summary = {"rows": 0, "with_urls": 0, "with_missing_contacts": 0, "categories": {}}
            for cat, urls, gaps, count in db.execute(
                "SELECT category,has_urls,json_array_length(missing_fields)>0, "
                "COUNT(*) FROM directory_index GROUP BY 1,2,3"
            ):
                summary["rows"] += count
                summary["with_urls"] += count if urls else 0
                summary["with_missing_contacts"] += count if gaps else 0
                if cat is not None:
                    summary["categories"][cat] = summary["categories"].get(cat, 0) + count
        return {
            "records": [refresh(json.loads(row[0])) for row in rows],
            "summary": summary,
            "total": total,
            "offset": offset,
            "limit": limit,
        }

    def import_data(self, data):
        # Imports merge new IDs only. Existing edited records cannot be silently reset.
        added = unchanged = conflicts = 0
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in data["records"]:
                existing = db.execute(
                    "SELECT body FROM records WHERE id=?", (row["id"],)
                ).fetchone()
                if existing:
                    if json.loads(existing[0])["source"] == row["source"]:
                        unchanged += 1
                    else:
                        conflicts += 1
                    continue
                db.execute(
                    "INSERT INTO records VALUES (?,?)", (row["id"], json.dumps(refresh(row)))
                )
                added += 1
        return {"added": added, "unchanged": unchanged, "conflicts_preserved": conflicts}

    def record(self, record_id):
        with self.connect() as db:
            found = db.execute("SELECT body FROM records WHERE id=?", (record_id,)).fetchone()
        return refresh(json.loads(found[0])) if found else None

    def proposals(self, status="", *, ids=None):
        query = "SELECT p.body FROM proposals p"
        args = []
        where = []
        if status:
            states = [status] if isinstance(status, str) else list(status)
            query += " JOIN dashboard_proposals d ON d.id=p.id"
            where.append("d.status IN (" + ",".join("?" for _ in states) + ")")
            args.extend(states)
        if ids is not None:
            if not ids:
                return []
            where.append("p.id IN (" + ",".join("?" for _ in ids) + ")")
            args.extend(ids)
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY p.rowid DESC"
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute(query, args)]

    def add_proposals(self, items):
        items = list(items)
        if not items:
            return
        scan_ids = {item.get("scan_id") or "" for item in items}
        with self.connect() as db:
            install_proposal_index(db)
            db.execute("BEGIN IMMEDIATE")
            existing = set()
            for scan_id in scan_ids:
                for (body,) in db.execute(
                    "SELECT p.body FROM proposal_index i CROSS JOIN proposals p ON p.id=i.id "
                    "WHERE i.scan_id=? AND i.status<>'invalidated'",
                    (scan_id,),
                ):
                    proposal = json.loads(body)
                    if proposal.get("status") != "invalidated":
                        existing.add(proposal_key(proposal))
            for item in items:
                semantic = proposal_key(item)
                if semantic in existing:
                    continue
                existing.add(semantic)
                item.setdefault(
                    "id",
                    digest(
                        [
                            item.get("scan_id"),
                            item["kind"],
                            item.get("record_id"),
                            item.get("field"),
                            item["value"],
                            item.get("source_url"),
                            item.get("source_result_ids", []),
                        ]
                    )[:24],
                )
                item.setdefault("status", "pending")
                item.setdefault("created_at", now())
                item["proposal_version"] = 2
                db.execute(
                    "INSERT OR IGNORE INTO proposals VALUES (?,?)", (item["id"], json.dumps(item))
                )

    def review(self, ids, status, replace_existing=False, manual_override=False):
        if status not in ("approved", "rejected", "pending"):
            raise ValueError("Invalid review status")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for key in dict.fromkeys(ids):
                found = db.execute("SELECT body FROM proposals WHERE id=?", (key,)).fetchone()
                if not found:
                    raise ValueError("Proposal not found")
                p = json.loads(found[0])
                if (
                    status == "approved"
                    and p.get("kind") in ("price_evidence", "fill")
                    and (
                        p.get("kind") == "price_evidence" or "self-pay (USD)" in p.get("field", "")
                    )
                    and source_issues(p.get("source_url", ""), p.get("evidence", ""))
                ):
                    raise ValueError(
                        "This evidence cannot be approved as a self-pay price: "
                        + "; ".join(source_issues(p.get("source_url", ""), p.get("evidence", "")))
                    )
                if (
                    status == "approved"
                    and (p["kind"] == "price_evidence" or "self-pay (USD)" in p.get("field", ""))
                    and not (
                        p.get("verification_status") == "repeated source match"
                        or p.get("price_source_verified") is True
                    )
                    and not (manual_override or p.get("manual_approval"))
                ):
                    raise ValueError(
                        "Price source has not been verified. Rescan or explicitly review the original source."
                    )
                if p["status"] == "applied":
                    raise ValueError(
                        "Applied proposals cannot be re-reviewed; use Undo in change history."
                    )
                if p["status"] == "invalidated":
                    raise ValueError(
                        "Source evidence was rejected. Run a new scan or rebuild remaining eligible findings."
                    )
                if p["status"] == "already_present":
                    raise ValueError("This value is already present. No update is needed.")
                if (
                    status == "approved"
                    and p["status"] == "needs_review"
                    and not manual_override
                    and (p["kind"] != "conflict" or not replace_existing)
                ):
                    raise ValueError(
                        "Review the current value and explicitly approve a replacement, or rescan."
                    )
                if status == "approved" and manual_override:
                    p["manual_approval"] = {
                        "at": now(),
                        "previous_status": p["status"],
                        "evidence_note": p.get("verification_note", p.get("blocked_reason", "")),
                    }
                    p["verification_status"] = (
                        "Manually approved by user; source evidence remains unresolved"
                    )
                    if p["field"] in MULTI_FIELDS:
                        p.setdefault("original_kind", p["kind"])
                        p["kind"] = "contact_add"
                if p["kind"] == "conflict":
                    p["replace_existing"] = bool(status == "approved" and replace_existing)
                p.update(status=status, reviewed_at=now())
                db.execute("UPDATE proposals SET body=? WHERE id=?", (json.dumps(p), key))

    def reject_source(self, scan_id, result_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            affected = []
            for row in db.execute("SELECT body FROM proposals"):
                proposal = json.loads(row[0])
                if proposal.get("scan_id") == scan_id and result_id in proposal.get(
                    "source_result_ids", []
                ):
                    affected.append(proposal)
            if any(p["status"] == "applied" for p in affected):
                raise ValueError(
                    "Undo applied updates based on this evidence in Change history before rejecting it."
                )
            for p in affected:
                p.update(
                    status="invalidated",
                    invalidation_reason="Originating scan evidence was rejected",
                    invalidated_at=now(),
                )
                db.execute("UPDATE proposals SET body=? WHERE id=?", (json.dumps(p), p["id"]))

    def apply(self, ids):
        outcomes = []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Check the entire approved manual queue, including other request chunks.
            manual_values = {}
            for (body,) in db.execute(
                "SELECT body FROM proposals WHERE json_extract(body,'$.status') IN ('approved','needs_review')"
            ):
                candidate = json.loads(body)
                if candidate.get("manual_approval") and candidate.get("field") not in MULTI_FIELDS:
                    k = (candidate.get("record_id"), candidate.get("field"))
                    manual_values.setdefault(k, set()).add(
                        str(field_key(candidate["field"], candidate["value"]))
                    )
            for key in dict.fromkeys(ids):
                found = db.execute("SELECT body FROM proposals WHERE id=?", (key,)).fetchone()
                if not found:
                    raise ValueError("Proposal not found")
                p = json.loads(found[0])
                if p["status"] == "applied":
                    outcomes.append({"id": key, "status": "already applied"})
                    continue
                if p["status"] in ("needs_review", "already_present"):
                    outcomes.append(
                        {
                            "id": key,
                            "status": "blocked",
                            "reason": p.get("blocked_reason", "Review required"),
                        }
                    )
                    continue
                if p["status"] != "approved":
                    raise ValueError("Only explicitly approved proposals can be applied.")

                def block(reason, current=None):
                    state = "needs_review"
                    if current is not None:
                        same = field_key(p["field"], current) == field_key(p["field"], p["value"])
                        if p["field"] in MULTI_FIELDS:
                            same = same or contains(p["field"], current, p["value"])
                        if same:
                            state = "already_present"
                            reason = "Already present in the directory; no change needed."
                        else:
                            p.setdefault("original_kind", p["kind"])
                            p.setdefault("original_old_value", p.get("old_value", ""))
                            p.update(kind="conflict", old_value=current, replace_existing=False)
                    p.update(status=state, blocked_reason=reason, blocked_at=now())
                    db.execute("UPDATE proposals SET body=? WHERE id=?", (json.dumps(p), key))
                    outcomes.append(
                        {"id": key, "status": "blocked", "review_status": state, "reason": reason}
                    )

                if (
                    p.get("manual_approval")
                    and len(manual_values.get((p.get("record_id"), p.get("field")), set())) > 1
                ):
                    block(
                        "Competing manually approved values for this center field; select one address before applying."
                    )
                    continue
                if (
                    p.get("kind") == "price_evidence" or "self-pay (USD)" in p.get("field", "")
                ) and source_issues(p.get("source_url", ""), p.get("evidence", "")):
                    block("; ".join(source_issues(p.get("source_url", ""), p.get("evidence", ""))))
                    continue
                if (
                    (p["kind"] == "price_evidence" or "self-pay (USD)" in p.get("field", ""))
                    and not (
                        p.get("verification_status") == "repeated source match"
                        or p.get("price_source_verified") is True
                    )
                    and not p.get("manual_approval")
                ):
                    block(
                        "Price source has not been verified. Rescan or explicitly review the original source."
                    )
                    continue
                if p["kind"] == "new_record":
                    proposed = p["value"]
                    allrows = [json.loads(r[0]) for r in db.execute("SELECT body FROM records")]
                    duplicates = [c["id"] for c in FacilityIndex(allrows).candidates(proposed)]
                    if duplicates:
                        block(
                            "Possible existing location: "
                            + ", ".join(dict.fromkeys(duplicates))[:300]
                        )
                        continue
                    rid = "NEW-" + key[:12]
                    if db.execute("SELECT 1 FROM records WHERE id=?", (rid,)).fetchone():
                        block("Record ID already exists")
                        continue
                    source = {
                        "Center or operator": proposed["name"],
                        "City / area": proposed.get("city", ""),
                        "State": proposed.get("state", ""),
                        "Stable source record ID": rid,
                        "Record category": "Pending",
                        "Record scope": "Discovered location; self-pay eligibility requires verification",
                        "Verification status": "New source lead — review required",
                        "Current supported address": proposed["address"],
                        "Current official evidence": p["source_url"],
                        "Official pricing / program source": p["source_url"],
                        "Current supported offer / price scope": "Self-pay offer not established",
                        "Enrichment checked at": now(),
                    }
                    row = {
                        "id": rid,
                        "source_row": None,
                        "name": proposed["name"],
                        "source": source,
                        "urls": [p["source_url"]],
                        "status": source["Verification status"],
                        "caveats": "",
                        "original_mri": "",
                        "original_ct": "",
                    }
                    row = refresh(row)
                    before = None
                else:
                    rid = p["record_id"]
                    match = db.execute("SELECT body FROM records WHERE id=?", (rid,)).fetchone()
                    if not match:
                        block("Record no longer exists")
                        continue
                    row = json.loads(match[0])
                    before = json.loads(match[0])
                    field = p["field"]
                    current = row["source"].get(field, "")
                    if p["kind"] == "contact_add":
                        if field not in MULTI_FIELDS:
                            block("Unsupported contact field.")
                            continue
                        row["source"][field] = append_contact(
                            field, "" if missing(current) else current, p["value"]
                        )
                    elif p["kind"] == "fill":
                        if current != p.get("old_value", "") or not missing(current):
                            block("Existing value differs; review before replacing.", current)
                            continue
                        row["source"][field] = p["value"]
                    elif p["kind"] == "conflict" and p.get("replace_existing"):
                        if current != p.get("old_value", ""):
                            block(
                                "Existing value changed after review. Refresh and verify again.",
                                current,
                            )
                            continue
                        row["source"][field] = p["value"]
                    elif p["kind"] == "price_evidence":
                        # New independently scoped observations never replace a legacy quote.
                        entry = (
                            p["value"]
                            + " | "
                            + p["source_url"]
                            + " | retrieved "
                            + p.get("retrieved_at", p["created_at"])
                        )
                        if entry not in current.splitlines():
                            row["source"][field] = (current + "\n" + entry).strip()
                    else:
                        block(
                            "Conflicting existing value; use source review rather than automatic replacement."
                        )
                        continue
                    evidence = json.loads(row["source"].get("Enrichment provenance JSON", "[]"))
                    evidence.append(
                        {
                            "proposal_id": key,
                            "field": field,
                            "source_url": p["source_url"],
                            "value": p["value"],
                            "scope": p.get("scope", ""),
                            "retrieved_at": p.get("retrieved_at", ""),
                            "applied_at": now(),
                            "crawl_route": p.get("crawl_route", []),
                            "verification_status": p.get("verification_status", ""),
                            "content_sha256": p.get("content_sha256", ""),
                        }
                    )
                    row["source"]["Enrichment provenance JSON"] = json.dumps(
                        evidence, ensure_ascii=False
                    )
                    row["source"]["Enrichment checked at"] = now()
                    row = refresh(row)
                db.execute(
                    "INSERT INTO records VALUES (?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                    (rid, json.dumps(row)),
                )
                p.update(status="applied", applied_at=now(), applied_record_id=rid)
                db.execute("UPDATE proposals SET body=? WHERE id=?", (json.dumps(p), key))
                audit = {
                    "id": uuid.uuid4().hex,
                    "proposal_id": key,
                    "record_id": rid,
                    "field": p.get("field", "New location"),
                    "before": before,
                    "after": row,
                    "at": now(),
                    "undone": False,
                }
                db.execute("INSERT INTO audit VALUES (?,?)", (audit["id"], json.dumps(audit)))
                outcomes.append({"id": key, "status": "applied", "record_id": rid})
        return outcomes

    def history(self, compact=False, *, limit=None, offset=0):
        if not compact:
            with self.connect() as db:
                return [
                    json.loads(r[0])
                    for r in db.execute("SELECT body FROM audit ORDER BY rowid DESC")
                ]
        with self.connect() as db:
            query = "SELECT body FROM audit_summaries ORDER BY rowid DESC"
            args = []
            if limit is not None:
                query += " LIMIT ? OFFSET ?"
                args = [limit, offset]
            return [json.loads(row[0]) for row in db.execute(query, args)]

    def directory_history(self, record_ids=None):
        # Directory badges need the latest applied value per field, not every full historical offer.
        if record_ids is not None and not record_ids:
            return []
        record_scope = ""
        if record_ids is not None:
            record_scope = (
                " AND json_extract(body,'$.record_id') IN ("
                + ",".join("?" for _ in record_ids)
                + ")"
            )
        with self.connect() as db:
            rows = db.execute(
                f"""SELECT json_extract(body,'$.record_id'),json_extract(body,'$.field'),
                json_type(body,'$.before'),json_extract(body,'$.after.name'),
                substr(json_extract(body,'$.before.source.' || json_quote(json_extract(body,'$.field'))),1,500),
                substr(json_extract(body,'$.after.source.' || json_quote(json_extract(body,'$.field'))),1,500)
                FROM audit_summaries WHERE rowid IN (
                  SELECT max(rowid) FROM audit_summaries WHERE json_extract(body,'$.undone')=0{record_scope}
                  GROUP BY json_extract(body,'$.record_id'),json_extract(body,'$.field')) ORDER BY rowid DESC""",
                record_ids or (),
            ).fetchall()
        return [
            dict(
                record_id=rid,
                field=field,
                undone=False,
                before=None if kind in (None, "null") else {"source": {field: old or ""}},
                after={"name": name or "", "source": {field: new or ""}},
            )
            for rid, field, kind, name, old, new in rows
        ]

    def undo(self, key):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            found = db.execute("SELECT body FROM audit WHERE id=?", (key,)).fetchone()
            if not found:
                raise ValueError("Change not found")
            audit = json.loads(found[0])
            if audit["undone"]:
                raise ValueError("This change is already undone")
            current = db.execute(
                "SELECT body FROM records WHERE id=?", (audit["record_id"],)
            ).fetchone()
            if not current or json.loads(current[0]) != audit["after"]:
                raise ValueError("Newer edits exist. Undo the newer changes first.")
            if audit["before"] is None:
                db.execute("DELETE FROM records WHERE id=?", (audit["record_id"],))
            else:
                db.execute(
                    "UPDATE records SET body=? WHERE id=?",
                    (json.dumps(audit["before"]), audit["record_id"]),
                )
            audit.update(undone=True, undone_at=now())
            db.execute("UPDATE audit SET body=? WHERE id=?", (json.dumps(audit), key))
            p = json.loads(
                db.execute(
                    "SELECT body FROM proposals WHERE id=?", (audit["proposal_id"],)
                ).fetchone()[0]
            )
            p["status"] = "pending"
            db.execute("UPDATE proposals SET body=? WHERE id=?", (json.dumps(p), p["id"]))
        return {"undone": key}

    def export(self):
        records = self.directory()["records"]
        headers = list(dict.fromkeys(k for r in records for k in r["source"]))
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=headers)
        writer.writeheader()
        for row in records:
            writer.writerow(
                {
                    k: "'" + str(v) if str(v).lstrip().startswith(("=", "+", "-", "@")) else v
                    for k, v in row["source"].items()
                }
            )
        return "\ufeff" + output.getvalue()


def build_proposals(job, records):
    from clearprice.directory.linking import link_saved_job

    job = link_saved_job(job, records)
    baseline_by_id = {r["id"]: r for r in records}
    unique = {}
    for original in job.get("results", []):
        price = qualify(original)
        issue = location_scope_issue(
            baseline_by_id.get(price.get("record_id")), price.get("source_url", "")
        )
        if issue:
            price.setdefault("extraction_issues", []).append(issue)
        key = observation_key(price)
        if key not in unique:
            price["contributing_ids"] = [price["id"]] if price.get("id") else []
            unique[key] = price
        elif price.get("id"):
            unique[key]["contributing_ids"].append(price["id"])
    job["results"] = list(unique.values())
    indexed = {r["id"]: r for r in records}
    items = []
    unique_contacts = {}
    for contact in job.get("contacts", []):
        if contact.get("review") == "rejected":
            continue
        value = field_key(contact["field"], contact["value"])
        key = (contact.get("record_id"), contact["field"], value)
        previous = unique_contacts.get(key)
        if previous is None or (contact.get("entity") and not previous.get("entity")):
            unique_contacts[key] = contact
    for contact in unique_contacts.values():
        row = indexed.get(contact.get("record_id"))
        if (
            not row
            or contact.get("scope_issues")
            or contact_scope_issue(row, contact)
            or location_scope_issue(row, contact.get("source_url", ""))
        ):
            continue
        old = row["source"].get(contact["field"], "")
        if contact["field"] in MULTI_FIELDS and contains(contact["field"], old, contact["value"]):
            continue
        if field_key(contact["field"], old) == field_key(contact["field"], contact["value"]):
            continue
        kind = (
            "contact_add"
            if contact["field"] in MULTI_FIELDS
            else "fill"
            if missing(old)
            else "conflict"
        )
        items.append(
            dict(contact, kind=kind, record_name=row["name"], old_value=old, scan_id=job["id"])
        )
    for price in job.get("results", []):
        row = indexed.get(price.get("record_id"))
        if (
            not row
            or price.get("price_type") != "self-pay / cash"
            or price.get("currency") != "USD"
            or price.get("review") == "rejected"
        ):
            continue
        if price.get("verification_status") != "repeated source match" or price.get(
            "extraction_issues"
        ):
            continue
        value = f"{price['service']}: {price['currency']} {price['amount']} ({price['qualifier']}; {price.get('contrast', 'not specified')}; code {price.get('cpt') or 'not stated'})"
        items.append(
            {
                "kind": "price_evidence",
                "record_id": row["id"],
                "record_name": row["name"],
                "field": PRICE_FIELD,
                "value": value,
                "old_value": row["source"].get(PRICE_FIELD, ""),
                "evidence": price["evidence"],
                "scope": row.get("scope", "") + "; " + price.get("context", ""),
                "source_url": price["source_url"],
                "retrieved_at": price.get("retrieved_at", ""),
                "scan_id": job["id"],
                "crawl_route": price.get("crawl_route", []),
                "verification_status": price.get(
                    "verification_status", "Legacy scan — not rechecked"
                ),
                "verification_note": price.get("verification_note", ""),
                "content_sha256": price.get("content_sha256", ""),
                "source_result_ids": price.get("contributing_ids", []),
                "exam_scope": exam_scope(
                    price["service"]
                    + " "
                    + price.get("qualifier", "")
                    + " "
                    + price.get("contrast", ""),
                    modality=price.get("modality", ""),
                    cpt=price.get("cpt", ""),
                    context=price.get("context", ""),
                ),
            }
        )
    # Index once: avoid scanning every observation again for every directory record.
    eligible_by_record = {}
    for p in job.get("results", []):
        if (
            p.get("price_type") == "self-pay / cash"
            and p.get("currency") == "USD"
            and p.get("review") != "rejected"
            and p.get("verification_status") == "repeated source match"
            and not p.get("extraction_issues")
        ):
            eligible_by_record.setdefault(p.get("record_id"), []).append(p)
    for row in records:
        related = eligible_by_record.get(row["id"], [])
        for modality, field in [("MRI", "MRI self-pay (USD)"), ("CT", "CT self-pay (USD)")]:
            old = row["source"].get(field, "")
            if not missing(old):
                continue
            prices = [p for p in related if p.get("modality") == modality]
            if not prices:
                continue
            descriptions = list(
                dict.fromkeys(
                    f"{p['service']}: USD {p['amount']} ({p['qualifier']}; {p.get('contrast', 'not specified')}; CPT/HCPCS {p.get('cpt') or 'not stated'})"
                    for p in prices
                )
            )
            evidence = "\n\n".join(p["evidence"] + " | " + p["source_url"] for p in prices)
            items.append(
                {
                    "kind": "fill",
                    "record_id": row["id"],
                    "record_name": row["name"],
                    "field": field,
                    "value": "\n".join(descriptions),
                    "old_value": old,
                    "source_url": prices[0]["source_url"],
                    "evidence": evidence,
                    "scope": row.get("scope", "")
                    + "; Confirm all listed exams and fees before filling the missing price field.",
                    "retrieved_at": prices[0].get("retrieved_at", ""),
                    "scan_id": job["id"],
                    "crawl_route": prices[0].get("crawl_route", []),
                    "verification_status": "See each source observation",
                    "price_source_verified": True,
                    "source_result_ids": list(
                        dict.fromkeys(rid for p in prices for rid in p.get("contributing_ids", []))
                    ),
                }
            )
    for entity in job.get("entities", []):
        if entity.get("review") == "rejected":
            continue
        if not entity.get("address") or not entity.get("name"):
            continue
        items.append(
            {
                "kind": "new_record",
                "record_id": "",
                "record_name": entity["name"],
                "field": "New location",
                "value": entity,
                "old_value": "",
                "evidence": entity["evidence"],
                "scope": "Published location lead; not yet a verified self-pay provider. Check for alternate names and duplicates.",
                "source_url": entity["url"],
                "crawl_route": entity.get("crawl_route", []),
                "retrieved_at": entity.get("retrieved_at", ""),
                "scan_id": job["id"],
            }
        )
    unique_items = {}
    for item in items:
        key = proposal_key(item)
        if key in unique_items:
            previous = unique_items[key]
            previous["source_result_ids"] = list(
                dict.fromkeys(
                    previous.get("source_result_ids", []) + item.get("source_result_ids", [])
                )
            )
        else:
            unique_items[key] = item
    return list(unique_items.values())
