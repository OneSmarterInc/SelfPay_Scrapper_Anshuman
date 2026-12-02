import json

import pytest
from test_enrichment import contact, seed

from clearprice.directory.importer import parse_directory


def test_import_missing_ids_are_exportable_and_not_row_dependent():
    a = parse_directory("Center or operator,Stable source record ID\nAlpha,\nBeta,")
    b = parse_directory("Center or operator,Stable source record ID\nBeta,\nAlpha,")
    assert {r["name"]: r["id"] for r in a["records"]} == {r["name"]: r["id"] for r in b["records"]}
    assert all(r["id"] == r["source"]["Stable source record ID"] for r in a["records"])


@pytest.mark.parametrize(
    "text",
    [
        "Center or operator,Stable source record ID,State,State\nA,D-1,AZ,NY",
        "Center or operator,Stable source record ID\nA,D-1,extra",
        'Center or operator,Stable source record ID\n"A,D-1',
    ],
)
def test_malformed_import_rejected_before_data_loss(text):
    with pytest.raises(ValueError):
        parse_directory(text)


def test_missing_trailing_columns_preserved():
    data = parse_directory("Center or operator,Stable source record ID,State\nA,D-1")
    assert data["records"][0]["source"]["State"] == ""


def test_update_preserves_directory_order_and_route(tmp_path):
    store = seed(tmp_path)
    store.import_data(parse_directory("Center or operator,Stable source record ID\nSecond,D-2"))
    before = [r["id"] for r in store.directory()["records"]]
    proposal = contact()
    proposal["crawl_route"] = [
        {"url": "https://example.com", "via": "Submitted source URL"},
        {"url": proposal["source_url"], "via": "Internal link"},
    ]
    proposal["content_sha256"] = "abc123"
    store.add_proposals([proposal])
    store.review([proposal["id"]], "approved")
    store.apply([proposal["id"]])
    after = store.directory()["records"]
    assert [r["id"] for r in after] == before
    provenance = json.loads(after[0]["source"]["Enrichment provenance JSON"])
    assert provenance[0]["crawl_route"] == proposal["crawl_route"]
    assert provenance[0]["content_sha256"] == "abc123"


def test_invalidated_count_and_uncached_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import clearprice.web as app

    store = seed(tmp_path)
    p = contact()
    p.update(scan_id="s", source_result_ids=["r"])
    store.add_proposals([p])
    store.reject_source("s", "r")
    monkeypatch.setattr(app, "DATA", tmp_path)
    monkeypatch.setattr(app, "JOBS", {})
    with TestClient(app.app) as client:
        response = client.get("/api/enrichment")
        assert response.json()["counts"]["invalidated"] == 1
        assert response.headers["cache-control"] == "no-store"
        assert client.get("/api/session").headers["cache-control"] == "no-store"


def test_existing_workspace_installs_status_index_for_directory_proposals(tmp_path):
    from clearprice.directory.store import Store

    store = seed(tmp_path)
    with store.connect() as db:
        db.execute("DROP INDEX dashboard_proposals_status_id")

    store = Store(tmp_path)
    with store.connect() as db:
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT p.body FROM proposals p "
            "JOIN dashboard_proposals d ON d.id=p.id "
            "WHERE d.status IN ('pending','approved') ORDER BY p.rowid DESC"
        ).fetchall()
    assert any("dashboard_proposals_status_id" in step[3] for step in plan)
    assert not any(step[3] == "SCAN p" for step in plan)
