"""Compact directory fields for filtering, summaries, and record selection."""


def install(db):
    def present():
        return db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='directory_index'"
        ).fetchone()

    if present():
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if present():
            return
        db.execute(
            "CREATE TABLE directory_index(id TEXT PRIMARY KEY, ord INTEGER NOT NULL, category TEXT NOT NULL, "
            "search_text TEXT NOT NULL, has_urls INTEGER NOT NULL, missing_fields TEXT NOT NULL, "
            "missing_prices TEXT NOT NULL)"
        )

        def projection(prefix=""):
            def value(field, default="''"):
                return f"COALESCE(json_extract({prefix}body,'$.{field}'),{default})"

            search = "||' '||".join(value(field) for field in ("name", "state", "city", "id"))
            urls = f"COALESCE(json_array_length({prefix}body,'$.urls'),0)>0"
            return ",".join(
                (
                    prefix + "id",
                    prefix + "rowid",
                    value("category"),
                    search,
                    urls,
                    value("missing_fields", "'[]'"),
                    value("missing_price_fields", "'[]'"),
                )
            )

        db.execute(f"INSERT INTO directory_index SELECT {projection()} FROM records")
        for action in ("INSERT", "UPDATE"):
            db.execute(
                f"CREATE TRIGGER directory_index_{action.lower()} AFTER {action} ON records BEGIN "
                f"INSERT OR REPLACE INTO directory_index SELECT {projection('NEW.')}; END"
            )
        db.execute(
            "CREATE TRIGGER directory_index_delete AFTER DELETE ON records BEGIN "
            "DELETE FROM directory_index WHERE id=OLD.id; END"
        )
        db.execute("CREATE INDEX directory_index_order ON directory_index(ord)")
