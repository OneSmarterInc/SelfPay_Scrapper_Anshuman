"""Compact, transactionally maintained history for lists and exports."""


def install(db):
    if db.execute("SELECT 1 FROM metadata WHERE key='audit_summaries_v1'").fetchone():
        return
    db.execute("BEGIN IMMEDIATE")
    if db.execute("SELECT 1 FROM metadata WHERE key='audit_summaries_v1'").fetchone():
        return
    db.execute("CREATE TABLE audit_summaries(id TEXT PRIMARY KEY, body TEXT NOT NULL)")

    def projection(body):
        field = f"json_extract({body},'$.field')"

        def value(side):
            return f"COALESCE(json_extract({body},'$.{side}.source.' || json_quote({field})), '')"

        return f"""json_set(json_remove({body},'$.before','$.after'),
            '$.before', CASE WHEN json_type({body},'$.before')='object'
                THEN json_object('source',json_object({field},{value("before")})) ELSE json('null') END,
            '$.after',json_object('name',COALESCE(json_extract({body},'$.after.name'),''),
                'source',json_object({field},{value("after")},
                'Current supported address',COALESCE(json_extract({body},'$.after.source."Current supported address"'),''))))"""

    db.execute(
        f"INSERT INTO audit_summaries SELECT id,{projection('body')} FROM audit ORDER BY rowid"
    )
    for action in ("INSERT", "UPDATE"):
        db.execute(
            f"CREATE TRIGGER audit_summary_{action.lower()} AFTER {action} ON audit BEGIN "
            f"INSERT INTO audit_summaries VALUES(NEW.id,{projection('NEW.body')}) "
            "ON CONFLICT(id) DO UPDATE SET body=excluded.body; END"
        )
    db.execute(
        "CREATE TRIGGER audit_summary_delete AFTER DELETE ON audit BEGIN DELETE FROM audit_summaries WHERE id=OLD.id; END"
    )
    db.execute("INSERT INTO metadata VALUES('audit_summaries_v1','1')")
