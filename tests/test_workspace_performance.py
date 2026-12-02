import asyncio
import threading

from fastapi.testclient import TestClient
from test_enrichment import contact, seed

from clearprice import web
from clearprice.directory.importer import parse_directory
from clearprice.storage.catalog import read_summary


def test_directory_pages_keep_global_filters_and_selection(tmp_path, monkeypatch):
    repository = seed(tmp_path)
    repository.import_data(
        parse_directory(
            "Center or operator,Stable source record ID,City / area,Current official evidence\n"
            "East Center,E-1,Boston,https://east.example.org/\n"
            "West Center,W-1,Boston,https://west.example.org/\n"
            "No source,N-1,Boston,\n"
        )
    )
    monkeypatch.setattr(web, "DATA", tmp_path)
    monkeypatch.setattr(web, "JOBS", {})
    with TestClient(web.app) as client:
        response = client.get("/api/directory", params={"limit": 1, "offset": 1, "q": "Boston"})
        page = response.json()
        assert response.status_code == 200, page
        assert page["total"] == 3 and page["offset"] == 1
        assert [row["id"] for row in page["records"]] == ["W-1"]
        assert page["summary"]["rows"] == 4
        assert client.get("/api/directory", params={"q": "Boston", "ids_only": True}).json() == {
            "ids": ["E-1", "W-1"]
        }


def test_review_pages_keep_bulk_actions_across_matches(tmp_path, monkeypatch):
    repository = seed(tmp_path)
    first = contact()
    second = dict(first, id="other", record_id="D-2", value="617-555-0111")
    third = dict(first, id="old", record_id="D-3", value="617-555-0131", status="rejected")
    repository.add_proposals([first, second, third])
    monkeypatch.setattr(web, "DATA", tmp_path)
    monkeypatch.setattr(web, "JOBS", {})
    with TestClient(web.app) as client:
        response = client.get("/api/review/queue", params={"limit": 1})
        page = response.json()
        assert response.status_code == 200, page
        assert page["page"]["total"] == 2
        assert page["page"]["matches"] == 2
        assert len(page["centers"]) == len(page["review"]["proposals"]) == 1
        assert {row["id"] for row in page["actionable"]} == {first["id"], second["id"]}
        historical = client.get(
            "/api/review/queue", params={"limit": 1, "status": "rejected"}
        ).json()
        assert [row["id"] for row in historical["review"]["proposals"]] == [third["id"]]


def test_scan_finalization_runs_off_loop(monkeypatch):
    origin = threading.get_ident()
    ran = []

    async def crawl(job, persist):
        job["status"] = "completed"

    monkeypatch.setattr(web, "crawl", crawl)
    monkeypatch.setattr(web, "finish_scan", lambda job: ran.append(threading.get_ident()))
    asyncio.run(web.run_scan({}))
    assert ran and ran[0] != origin


def test_restart_uses_summary_and_loads_full_scan_only_on_request(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "DATA", tmp_path)
    monkeypatch.setattr(web, "JOBS", {})
    job = dict(
        id="old", created_at="2026-01-01", status="completed", hospitals=[], pages=[], results=[]
    )
    web.save(job)
    assert read_summary(tmp_path / "old.json")["status"] == "completed"
    with TestClient(web.app) as client:
        assert client.get("/api/scans").json()[0]["id"] == "old"
        assert not web.JOBS
        assert web.get_job("old") == job
        assert not web.JOBS
