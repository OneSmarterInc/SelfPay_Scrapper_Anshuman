"""Compact query fields for review pages and per-scan proposal lookups."""


def install(db):
    def present():
        return db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='proposal_index'"
        ).fetchone()

    if present():
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if present():
            return
        db.execute(
            "CREATE TABLE proposal_index(id TEXT PRIMARY KEY, ord INTEGER NOT NULL, "
            "group_key TEXT NOT NULL, scan_id TEXT NOT NULL, status TEXT NOT NULL, "
            "kind TEXT NOT NULL, field TEXT NOT NULL, search_text TEXT NOT NULL, "
            "blocked_reason TEXT NOT NULL)"
        )

        def projection(prefix=""):
            def value(key):
                return f"COALESCE(json_extract({prefix}body,'$.{key}'),'')"

            rid = value("record_id")
            return (
                f"{prefix}id,{prefix}rowid,"
                f"CASE WHEN {rid}='' THEN 'proposal:'||{prefix}id ELSE 'record:'||{rid} END,"
                + ",".join(value(key) for key in ("scan_id", "status", "kind", "field"))
                + ",lower("
                + "||' '||".join(
                    value(key) for key in ("record_name", "record_id", "field", "value")
                )
                + "),"
                + value("blocked_reason")
            )

        db.execute(f"INSERT INTO proposal_index SELECT {projection()} FROM proposals")
        for action in ("INSERT", "UPDATE"):
            db.execute(
                f"CREATE TRIGGER proposal_index_{action.lower()} AFTER {action} ON proposals BEGIN "
                f"INSERT OR REPLACE INTO proposal_index SELECT {projection('NEW.')}; END"
            )
        db.execute(
            "CREATE TRIGGER proposal_index_delete AFTER DELETE ON proposals BEGIN "
            "DELETE FROM proposal_index WHERE id=OLD.id; END"
        )
        for name, columns in (
            ("scan", "scan_id,status"),
            ("status", "status"),
            ("group", "group_key,ord"),
        ):
            db.execute(f"CREATE INDEX proposal_index_{name} ON proposal_index({columns})")
