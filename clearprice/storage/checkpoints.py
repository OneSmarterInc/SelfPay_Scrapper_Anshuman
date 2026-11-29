"""Transactional per-center checkpoints with legacy JSON compaction at rest."""

import json
import sqlite3
from collections import defaultdict
from contextlib import closing

from clearprice.storage.snapshots import replace_snapshot

COLLECTIONS = ("pages", "results", "contacts", "entities")


def signature(path):
    stat = path.stat()
    return [stat.st_mtime_ns, stat.st_size]


def sidecar(path):
    return path.with_suffix(".checkpoint.sqlite3")


def write_snapshot(path, job):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    replace_snapshot(temporary, path)
    # A crash before deletion is safe: the journal references the old JSON signature.
    try:
        sidecar(path).unlink(missing_ok=True)
    except PermissionError:
        pass  # A monitor may hold a read handle; the base signature invalidates it.


def write_checkpoint(path, job, changed):
    if not path.exists():
        write_snapshot(path, job)
    with closing(sqlite3.connect(sidecar(path))) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS shards (kind TEXT, owner TEXT, value TEXT NOT NULL, PRIMARY KEY(kind, owner))"
        )
        previous = db.execute("SELECT value FROM state WHERE key='base'").fetchone()
        initializing = previous is None or json.loads(previous[0]) != signature(path)
        if initializing:
            db.execute("DELETE FROM shards")
            db.execute(
                "INSERT OR REPLACE INTO state VALUES ('base', ?)", (json.dumps(signature(path)),)
            )
        workers = job.get("checkpoint", {}).get("workers", {})
        stale_workers = [
            owner
            for (owner,) in db.execute("SELECT owner FROM shards WHERE kind='worker'")
            if owner not in workers
        ]
        db.executemany(
            "DELETE FROM shards WHERE kind='worker' AND owner=?",
            [(owner,) for owner in stale_workers],
        )
        metadata = {
            key: value
            for key, value in job.items()
            if key not in COLLECTIONS and key != "checkpoint"
        }
        metadata["checkpoint"] = {
            key: value for key, value in job.get("checkpoint", {}).items() if key != "workers"
        }
        metadata["worker_ids"] = list(workers)
        db.execute(
            "INSERT OR REPLACE INTO state VALUES ('metadata', ?)",
            (json.dumps(metadata, ensure_ascii=False),),
        )
        owners = {str(index) for index in changed}
        for kind in COLLECTIONS:
            groups = defaultdict(list)
            for row in job.get(kind, []):
                owner = str(row.get("scan_provider_index", "legacy"))
                if initializing or owner in owners:
                    groups[owner].append(row)
            if not initializing:
                for owner in owners:
                    groups.setdefault(owner, [])
            db.executemany(
                "INSERT OR REPLACE INTO shards VALUES (?, ?, ?)",
                [
                    (kind, owner, json.dumps(rows, ensure_ascii=False))
                    for owner, rows in groups.items()
                ],
            )
        db.executemany(
            "INSERT OR REPLACE INTO shards VALUES ('worker', ?, ?)",
            [
                (owner, json.dumps(child, ensure_ascii=False))
                for owner, child in workers.items()
                if initializing or owner in owners
            ],
        )


def load_snapshot(path):
    journal = sidecar(path)
    if journal.exists():
        try:
            job = _load_checkpoint(path, journal)
            if job is not None:
                return job
        except sqlite3.OperationalError as exc:
            # A reader can race the initial table creation or final compaction.
            if "no such table" not in str(exc) and "unable to open" not in str(exc):
                raise
    return json.loads(path.read_text(encoding="utf-8"))


def _load_checkpoint(path, journal):
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        state = dict(db.execute("SELECT key, value FROM state"))
        if json.loads(state.get("base", "null")) != signature(path) or "metadata" not in state:
            return None
        job = json.loads(state["metadata"])
        worker_ids = set(job.pop("worker_ids"))
        job["checkpoint"]["workers"] = {}
        for kind in COLLECTIONS:
            job[kind] = []
        for kind, owner, value in db.execute(
            "SELECT kind, owner, value FROM shards ORDER BY rowid"
        ):
            if kind == "worker":
                if owner in worker_ids:
                    job["checkpoint"]["workers"][owner] = json.loads(value)
            else:
                job[kind].extend(json.loads(value))
        return job


def revision(path):
    base = path.stat().st_mtime_ns
    try:
        journal = sidecar(path).stat().st_mtime_ns
    except FileNotFoundError:
        journal = 0
    return f"{base}:{journal}"


def modified_at(path):
    journal = sidecar(path)
    return max(path.stat().st_mtime, journal.stat().st_mtime if journal.exists() else 0)
