"""Small transactional projections for dashboard reads, maintained by SQLite triggers."""

import json

FIELDS = [
    "Current supported address",
    "Current supported call number",
    "Current usable email",
    "MRI self-pay (USD)",
    "CT self-pay (USD)",
]


def install(db):
    _install_projection(db)
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='dashboard_proposals_status_id'"
    ).fetchone():
        # Read the small status projection before looking up large proposal bodies.
        db.execute(
            "CREATE INDEX IF NOT EXISTS dashboard_proposals_status_id "
            "ON dashboard_proposals(status,id)"
        )


def _install_projection(db):
    if db.execute("SELECT 1 FROM metadata WHERE key='dashboard_projection_v1'").fetchone():
        return
    db.execute("BEGIN IMMEDIATE")
    if db.execute("SELECT 1 FROM metadata WHERE key='dashboard_projection_v1'").fetchone():
        return
    db.execute(
        "CREATE TABLE IF NOT EXISTS dashboard_records(id TEXT PRIMARY KEY, fields TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS dashboard_proposals(id TEXT PRIMARY KEY, status TEXT NOT NULL)"
    )
    paths = ",".join("'$.source." + json.dumps(field) + "'" for field in FIELDS)
    record_expr = f"json_extract(NEW.body,{paths})"
    db.execute(
        f"INSERT OR REPLACE INTO dashboard_records SELECT id,json_extract(body,{paths}) FROM records"
    )
    db.execute(
        "INSERT OR REPLACE INTO dashboard_proposals SELECT id,COALESCE(json_extract(body,'$.status'),'pending') FROM proposals"
    )
    for table, target, column, expr in [
        ("records", "dashboard_records", "fields", record_expr),
        (
            "proposals",
            "dashboard_proposals",
            "status",
            "COALESCE(json_extract(NEW.body,'$.status'),'pending')",
        ),
    ]:
        for action in ("INSERT", "UPDATE"):
            db.execute(
                f"CREATE TRIGGER dashboard_{table}_{action.lower()} AFTER {action} ON {table} BEGIN "
                f"INSERT INTO {target}(id,{column}) VALUES(NEW.id,{expr}) "
                f"ON CONFLICT(id) DO UPDATE SET {column}=excluded.{column}; END"
            )
        db.execute(
            f"CREATE TRIGGER dashboard_{table}_delete AFTER DELETE ON {table} BEGIN DELETE FROM {target} WHERE id=OLD.id; END"
        )
    db.execute("INSERT INTO metadata VALUES('dashboard_projection_v1','1')")
