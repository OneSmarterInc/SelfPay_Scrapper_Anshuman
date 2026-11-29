import json

import pytest
from fastapi.testclient import TestClient
from test_enrichment import seed

from clearprice.directory.review import read_queue
from clearprice.directory.store import build_proposals


@pytest.mark.parametrize(
    "verification", [None, "", "unknown", "not checked", "source changed", "recheck failed"]
)
def test_unverified_prices_never_generate_updates(tmp_path, verification):
    repository = seed(tmp_path)
    price = dict(
        id="price",
        record_id="D-1",
        hospital="Test Imaging",
        service="MRI brain",
        amount="499",
        currency="USD",
        price_type="self-pay / cash",
        modality="MRI",
        qualifier="listed",
        evidence="MRI brain cash $499",
        source_url="https://example.com/prices",
    )
    if verification is not None:
        price["verification_status"] = verification
    assert not build_proposals(dict(id="test", results=[price]), repository.directory()["records"])


def test_saved_unverified_proposals_cannot_be_approved_or_applied(tmp_path):
    repository = seed(tmp_path)
    proposal = dict(
        id="p",
        kind="price_evidence",
        record_id="D-1",
        field="New self-pay price evidence",
        value="MRI brain: USD 499",
        evidence="MRI brain cash $499",
        source_url="https://example.com/prices",
        scan_id="test",
    )
    repository.add_proposals([proposal])
    with pytest.raises(ValueError, match="not been verified"):
        repository.review(["p"], "approved")
    # Simulate an old already-approved row saved by the earlier app.
    proposal = repository.proposals()[0]
    proposal["status"] = "approved"
    with repository.connect() as db:
        db.execute("UPDATE proposals SET body=? WHERE id=?", (json.dumps(proposal), "p"))
    assert repository.apply(["p"])[0]["status"] == "blocked"


def test_review_payload_retains_discovery_route(tmp_path):
    repository = seed(tmp_path)
    route = [
        dict(url="https://example.com", via="Starting URL"),
        dict(url="https://example.com/contact", via="Internal contact link"),
    ]
    repository.add_proposals(
        [
            dict(
                id="p",
                kind="fill",
                record_id="D-1",
                field="Current usable email",
                value="hello@example.com",
                source_url=route[-1]["url"],
                crawl_route=route,
                scan_id="test",
            )
        ]
    )
    result = read_queue(repository.path, [])
    assert result["centers"][0]["observations"][0]["sources"][0]["crawl_route"] == route


def test_scan_list_payload_is_bounded(monkeypatch):
    import clearprice.web as app

    job = dict(
        id="test",
        created_at="2026-11-27",
        status="paused",
        hospitals=[dict(name="Center", seed_urls=["large"] * 100)] * 20000,
        results=[],
        pages=[],
    )
    monkeypatch.setattr(app, "JOBS", {"test": job})
    response = TestClient(app.app).get("/api/scans")
    assert len(response.content) < 500
    assert response.json()[0]["hospital_count"] == 20000
    assert "hospitals" not in response.json()[0]


def test_dashboard_projection_tracks_apply_and_undo(monkeypatch, tmp_path):
    import clearprice.web as app

    repository = seed(tmp_path)
    monkeypatch.setattr(app, "DATA", tmp_path)
    monkeypatch.setattr(app, "JOBS", {})

    def summary():
        return app.dashboard_summary()

    assert summary()["stats"]["total"] == 1
    initial = summary()["stats"]["gaps"][2]["count"]
    p = dict(
        id="email",
        kind="fill",
        record_id="D-1",
        field="Current usable email",
        value="hello@example.com",
        old_value=" ",
        source_url="https://example.com/contact",
        scan_id="test",
    )
    repository.add_proposals([p])
    repository.review(["email"], "approved")
    repository.apply(["email"])
    assert summary()["stats"]["gaps"][2]["count"] == initial - 1
    assert summary()["review"]["counts"]["applied"] == 1
    repository.undo(repository.history()[0]["id"])
    assert summary()["stats"]["gaps"][2]["count"] == initial
    assert summary()["review"]["counts"]["pending"] == 1
