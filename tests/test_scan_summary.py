from fastapi.testclient import TestClient


def test_running_summary_omits_evidence_and_preserves_counts(monkeypatch):
    import clearprice.web as app

    job = dict(
        id="summary-test",
        created_at="2026-11-25",
        status="paused",
        hospitals=[{"name": "Center", "baseline": "large"}],
        results=[{"evidence": "large"}],
        contacts=[{}],
        pages=[{"status": "read", "html": "large"}, {"status": "error"}, {"status": "reading"}],
        checkpoint={"secret_state": "large"},
        concurrency=5,
    )
    monkeypatch.setitem(app.JOBS, job["id"], job)
    response = TestClient(app.app).get("/api/scans/summary-test?summary=true")
    summary = response.json()
    assert response.status_code == 200
    assert summary["price_count"] == 1 and summary["contact_count"] == 1
    assert summary["processed_pages"] == 2 and summary["attention_pages"] == 1
    assert not summary["results"] and not summary["pages"] and "checkpoint" not in summary
    assert summary["hospitals"] == [{"name": "Center"}] and job["results"][0]["evidence"] == "large"
    assert TestClient(app.app).get("/api/scans/summary-test").json()["results"] == job["results"]
