"""Durable submission, dataset and USD reservation ledger for Apify jobs."""

import json
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from clearprice.cloud.plan import batches, digest


def now():
    return datetime.now(timezone.utc).isoformat()


class Ledger:
    def __init__(self, data):
        self.folder = Path(data) / "apify"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path = self.folder / "jobs.sqlite3"
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, job_id TEXT NOT NULL, position INTEGER NOT NULL,
              state TEXT NOT NULL, run_id TEXT UNIQUE, cap INTEGER NOT NULL DEFAULT 0, actual INTEGER,
              settled INTEGER NOT NULL DEFAULT 0, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS items(batch_id TEXT NOT NULL, offset INTEGER NOT NULL, body TEXT NOT NULL,
              PRIMARY KEY(batch_id,offset));
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, at TEXT NOT NULL, job_id TEXT NOT NULL, message TEXT NOT NULL);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def event(self, job_id, message):
        with self.db() as db:
            db.execute(
                "INSERT INTO events(at,job_id,message) VALUES (?,?,?)", (now(), job_id, message)
            )

    def prepare(self, manifest, snapshot, cfg, *, crawl_mode=None):
        key = (
            digest(
                dict(
                    manifest=manifest,
                    actor_id=snapshot["actor_id"],
                    batch_max=snapshot["batch_max"],
                    pilot_size=snapshot.get("pilot_size"),
                )
            )[:24]
            if snapshot.get("pilot_size")
            else digest(manifest)[:24]
        )
        chunks = batches(manifest, snapshot["batch_max"], snapshot.get("pilot_size"))
        body = dict(
            id=key,
            created_at=now(),
            manifest=manifest,
            snapshot=snapshot,
            config=cfg,
            pilot_approved=False,
            source="apify",
            status="prepared",
        )
        if crawl_mode:
            body.update(
                crawl_mode=crawl_mode,
                crawl_state={"centers": {}, "processed": []},
                crawl_pilot_complete=False,
            )
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM jobs WHERE id=?", (key,)).fetchone():
                return key
            db.execute("INSERT INTO jobs VALUES (?,?)", (key, json.dumps(body)))
            for position, entries in enumerate(chunks):
                batch_id = key + "-" + str(position + 1)
                batch = dict(
                    id=batch_id,
                    job_id=key,
                    position=position,
                    entries=entries,
                    offset=0,
                    created_at=now(),
                    error="",
                    remote_status="",
                    retry_count=0,
                )
                db.execute(
                    "INSERT INTO batches(id,job_id,position,state,body) VALUES (?,?,?,?,?)",
                    (batch_id, key, position, "pending", json.dumps(batch)),
                )
        self.event(key, f"Prepared {len(chunks)} batches; no paid requests sent")
        return key

    def job(self, key):
        with self.db() as db:
            row = db.execute("SELECT body FROM jobs WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("Apify job not found")
        return json.loads(row[0])

    def update_job(self, key, **changes):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM jobs WHERE id=?", (key,)).fetchone()
            if not row:
                raise ValueError("Apify job not found")
            job = json.loads(row[0])
            job.update(changes)
            db.execute("UPDATE jobs SET body=? WHERE id=?", (json.dumps(job), key))

    @staticmethod
    def batch(row):
        return dict(
            json.loads(row["body"]),
            **{k: row[k] for k in ("state", "run_id", "cap", "actual", "settled")},
        )

    def list_batches(self, key):
        with self.db() as db:
            rows = db.execute(
                "SELECT * FROM batches WHERE job_id=? ORDER BY position", (key,)
            ).fetchall()
        return [self.batch(row) for row in rows]

    def update_batch(self, key, **changes):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM batches WHERE id=?", (key,)).fetchone()
            batch = self.batch(row)
            batch.update(changes)
            db.execute(
                "UPDATE batches SET state=?,run_id=?,cap=?,actual=?,settled=?,body=? WHERE id=?",
                (
                    batch["state"],
                    batch["run_id"],
                    batch["cap"],
                    batch["actual"],
                    batch["settled"],
                    json.dumps(batch),
                    key,
                ),
            )

    @staticmethod
    def totals(db):
        rows = db.execute("SELECT cap,actual,settled FROM batches").fetchall()
        actual = sum(r["actual"] or 0 for r in rows)
        exposed = sum(
            (r["actual"] or 0) if r["settled"] else max(r["cap"], r["actual"] or 0) for r in rows
        )
        return {
            "actual_microusd": actual,
            "reserved_microusd": exposed - actual,
            "exposure_microusd": exposed,
        }

    def reserve(self, batch, cfg):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                self.totals(db)["exposure_microusd"] + cfg["run_cap"] + cfg["reserve"]
                > cfg["budget"]
            ):
                return False
            row = db.execute("SELECT * FROM batches WHERE id=?", (batch["id"],)).fetchone()
            if row["state"] != "pending":
                return False
            body = json.loads(row["body"])
            body.update(submitted_at=now())
            db.execute(
                "UPDATE batches SET state=?,cap=?,body=? WHERE id=?",
                ("submitting", cfg["run_cap"], json.dumps(body), batch["id"]),
            )
        return True

    def recover_unknown(self, key):
        # Called only while holding the exclusive runner lock. Never replay POST.
        with self.db() as db:
            db.execute(
                "UPDATE batches SET state='submission_unknown' WHERE job_id=? AND state='submitting'",
                (key,),
            )

    def store_items(self, batch, items):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM batches WHERE id=?", (batch["id"],)).fetchone()
            body = json.loads(row["body"])
            offset = body["offset"]
            for index, item in enumerate(items):
                db.execute(
                    "INSERT OR IGNORE INTO items VALUES (?,?,?)",
                    (batch["id"], offset + index, json.dumps(item)),
                )
            body["offset"] = offset + len(items)
            db.execute("UPDATE batches SET body=? WHERE id=?", (json.dumps(body), batch["id"]))

    def items(self, key, batch_ids=None):
        if batch_ids is not None and not batch_ids:
            return []
        query = "SELECT items.* FROM items JOIN batches ON batches.id=items.batch_id WHERE batches.job_id=?"
        args = [key]
        if batch_ids is not None:
            query += " AND items.batch_id IN (" + ",".join("?" for _ in batch_ids) + ")"
            args.extend(batch_ids)
        query += " ORDER BY batches.position,items.offset"
        with self.db() as db:
            rows = db.execute(query, args).fetchall()
        return [(r["batch_id"], r["offset"], json.loads(r["body"])) for r in rows]

    def item_sources(self, key):
        # The discovery queue needs URL identities for old rows, not their full HTML.
        query = """SELECT i.batch_id, i.offset, coalesce(json_extract(i.body,'$.requestedUrl'),
                   json_extract(i.body,'$."#debug".url'), json_extract(i.body,'$.url'))
                   FROM items i JOIN batches b ON b.id=i.batch_id
                   WHERE b.job_id=? ORDER BY b.position,i.offset"""
        with self.db() as db:
            return [tuple(row) for row in db.execute(query, (key,)).fetchall()]

    def item_at(self, batch_id, offset):
        with self.db() as db:
            row = db.execute(
                "SELECT body FROM items WHERE batch_id=? AND offset=?", (batch_id, offset)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def summary(self, key, *, job=None, rows=None):
        job = self.job(key) if job is None else job
        rows = self.list_batches(key) if rows is None else rows
        with self.db() as db:
            money = self.totals(db)
            events = [
                dict(r)
                for r in db.execute(
                    "SELECT at,message FROM events WHERE job_id=? ORDER BY id DESC LIMIT 10", (key,)
                )
            ]
        return dict(
            id=key,
            created_at=job["created_at"],
            provider="apify",
            status=job["status"],
            source_records=job["manifest"]["source_records"],
            unique_primary_urls=job["manifest"]["unique_primary_urls"],
            pilot_approved=job["pilot_approved"],
            counts=dict(Counter(b["state"] for b in rows)),
            batches=[
                {
                    k: b.get(k)
                    for k in (
                        "id",
                        "position",
                        "state",
                        "run_id",
                        "remote_status",
                        "actual",
                        "cap",
                        "offset",
                        "error",
                    )
                }
                for b in rows
            ],
            money={k.replace("_microusd", "_usd"): v / 1000000 for k, v in money.items()},
            budget_usd=job["config"]["budget"] / 1000000,
            reserve_usd=job["config"]["reserve"] / 1000000,
            events=events,
        )

    def activity(self, active_job=None, pausing=False):
        with self.db() as db:
            jobs = db.execute("""SELECT id, json_extract(body,'$.status') status,
                json_extract(body,'$.created_at') created_at,
                json_extract(body,'$.manifest.source_records') source_records,
                json_extract(body,'$.manifest.unique_primary_urls') unique_primary_urls
                FROM jobs ORDER BY rowid DESC""").fetchall()
            counts = {}
            for row in db.execute(
                "SELECT job_id,state,count(*) total FROM batches GROUP BY job_id,state"
            ):
                counts.setdefault(row["job_id"], {})[row["state"]] = row["total"]
        active_states = {"running", "downloading", "billing_pending", "submitting"}
        activities = []
        for job in jobs:
            states = counts.get(job["id"], {})
            if job["id"] == active_job:
                status = "pausing" if pausing else "running"
            elif active_states.intersection(states):
                status = "running"
            elif "submission_unknown" in states or "submission_rejected" in states:
                status = "needs_attention"
            elif job["status"] in ("running", "paused"):
                status = "waiting_to_resume" if job["status"] == "running" else "paused"
            else:
                continue
            activities.append({**dict(job), "status": status, "counts": states})
        return activities


class RunnerLock:
    """One scheduling process per ledger, including across separate monthly jobs."""

    def __init__(self, folder):
        self.path = Path(folder) / "runner.lock"

    def __enter__(self):
        self.file = self.path.open("a+b")
        self.file.seek(0)
        self.file.write(b"0")
        self.file.flush()
        self.file.seek(0)
        try:
            if __import__("os").name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise ValueError("Another Apify scheduler is using this ledger") from None
        return self

    def __exit__(self, *args):
        self.file.close()
