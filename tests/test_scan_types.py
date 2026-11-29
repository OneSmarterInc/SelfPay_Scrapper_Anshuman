from fastapi.testclient import TestClient

import clearprice.web as app


def test_scan_api_labels_legacy_local_and_imported_cloud(monkeypatch):
    base = dict(
        created_at="2026-11-25T00:00:00Z", status="completed", hospitals=[], results=[], pages=[]
    )
    jobs = {"old": dict(base, id="old"), "cloud": dict(base, id="cloud", provider="apify")}
    monkeypatch.setattr(app, "JOBS", jobs)
    client = TestClient(app.app)
    rows = {r["id"]: r for r in client.get("/api/scans").json()}
    assert rows["old"]["provider"] == "local" and rows["cloud"]["provider"] == "apify"
    assert client.get("/api/scans/old").json()["provider"] == "local"
    assert client.get("/api/scans/cloud").json()["provider"] == "apify"
    assert "provider" not in jobs["old"]
