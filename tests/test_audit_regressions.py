from test_enrichment import contact, seed

from clearprice.directory.centers import centers
from clearprice.directory.comparison import audit_values
from clearprice.directory.exports import directory_workbook
from clearprice.extraction.contacts import extract_contacts
from clearprice.extraction.html import extract_html


def test_mixed_phone_and_fax_footer_preserves_the_phone():
    html = '<div>Phone: <a href="tel:212-555-0100">212-555-0100</a><br>Fax: <a href="tel:212-555-9999">212-555-9999</a></div>'
    findings, _ = extract_contacts(html, "https://example.com/contact")
    assert [c["value"] for c in findings if c["kind"] == "phone"] == ["212-555-0100"]
    findings, _ = extract_contacts(
        "<div><span>Fax:</span><span>212-555-9999</span><span>Phone:</span><span>212-555-0100</span></div>",
        "https://example.com/contact",
    )
    assert [c["value"] for c in findings if c["kind"] == "phone"] == ["212-555-0100"]


def test_negative_refund_is_not_a_positive_self_pay_price():
    assert not extract_html(
        "<h1>Cash MRI prices</h1><p>MRI refund -$499</p>", "https://example.com"
    )
    assert not extract_html(
        "<h1>Cash MRI prices</h1><p>MRI refund -499 USD</p>", "https://example.com"
    )
    assert (
        len(
            extract_html(
                "<h1>Cash MRI prices</h1><p>MRI range $499 - $599</p>", "https://example.com"
            )
        )
        == 2
    )


def test_raw_center_evidence_retains_quote_and_source_checks():
    raw = dict(
        id="p",
        record_id="A",
        hospital="Audit Imaging",
        service="MRI brain",
        currency="USD",
        amount="399",
        source_url="https://example.com/pricing",
        price_type="self-pay / cash",
        evidence="MRI brain cash $399",
        verification_status="not checked",
        verification_note="Verify original source",
        content_sha256="abc",
        page=2,
    )
    result = centers(
        [dict(id="A", name="Audit Imaging", source={})], [], [dict(id="s", results=[raw])]
    )[0]["observations"][0]
    assert result["evidence"] == raw["evidence"]
    assert (
        result["verification_status"] == "not checked"
        and result["content_sha256"] == "abc"
        and result["page"] == 2
    )


def test_compact_history_stays_transactional_and_export_never_loads_full_snapshots(
    tmp_path, monkeypatch
):
    repository = seed(tmp_path)
    p = contact()
    repository.add_proposals([p])
    repository.review([p["id"]], "approved")
    repository.apply([p["id"]])
    full = repository.history()[0]
    brief = repository.history(compact=True)[0]
    assert audit_values(full) == audit_values(brief)
    original = repository.history

    def compact_only(*, compact=False):
        assert compact, "Export attempted to load full directory snapshots"
        return original(compact=True)

    monkeypatch.setattr(repository, "history", compact_only)
    assert directory_workbook(repository).startswith(b"PK")
    repository.undo(full["id"])
    assert repository.history(compact=True)[0]["undone"] is True


def test_single_record_read_and_filtered_proposals(tmp_path):
    repository = seed(tmp_path)
    a = contact()
    b = contact("212-555-0200")
    repository.add_proposals([a, b])
    repository.review([a["id"]], "approved")
    assert (
        repository.record("D-1")["name"] == "Test Imaging" and repository.record("missing") is None
    )
    assert [p["id"] for p in repository.proposals("approved")] == [a["id"]]
    assert [p["id"] for p in repository.proposals(ids=[b["id"]])] == [b["id"]]


def test_legacy_bulk_runs_can_be_monitored_without_new_submission(tmp_path):
    import httpx
    from test_apify import billed, setup

    from clearprice.cloud.client import Client
    from clearprice.cloud.runner import Runner

    ledger, key, cfg, snapshot = setup(tmp_path, 1)
    batch = ledger.list_batches(key)[0]
    ledger.update_batch(batch["id"], state="running", run_id="run1")
    calls = []

    def response(request):
        calls.append(request.method)
        return httpx.Response(200, json={"data": dict(billed("RUNNING"))})

    client = Client("secret", httpx.MockTransport(response))
    assert Runner(ledger, client).tick(key, "bulk", allow_submit=False)
    assert calls == ["GET"]
    client.close()


def test_change_history_uses_server_pagination_and_bounded_previews(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import clearprice.web as app

    repository = seed(tmp_path)
    p = contact("X" * 12000, field="Current supported address")
    p["id"] = "long-address"
    repository.add_proposals([p])
    repository.review([p["id"]], "approved")
    repository.apply([p["id"]])
    monkeypatch.setattr(app, "DATA", tmp_path)
    client = TestClient(app.app)
    response = client.get("/api/changes?paginated=true&limit=1")
    data = response.json()
    assert data["total"] == 1 and data["limit"] == 1
    item = data["items"][0]
    assert item["truncated"] and len(item["new_value"]) == 4001
    assert len(response.content) < 12000
    full = client.get("/api/changes/" + item["id"]).json()
    assert len(full["new_value"]) == 12000 and not full["truncated"]
    assert client.get("/api/changes/missing").status_code == 404
    assert client.get("/api/changes?limit=201").status_code == 422
    assert client.get("/api/changes?offset=-1").status_code == 422


def test_directory_highlights_keep_latest_field_values_without_full_history(tmp_path):
    repository = seed(tmp_path)
    a = contact("A" * 10000, field="Current supported address")
    a["id"] = "old-address"
    repository.add_proposals([a])
    repository.review([a["id"]], "approved")
    repository.apply([a["id"]])
    b = contact("B" * 10000, kind="conflict", field="Current supported address")
    b.update(id="new-address", old_value=a["value"])
    repository.add_proposals([b])
    repository.review([b["id"]], "approved", replace_existing=True)
    repository.apply([b["id"]])
    rows = repository.directory_history()
    assert len(rows) == 1
    assert rows[0]["after"]["source"][b["field"]] == "B" * 500
    repository.undo(repository.history()[0]["id"])
    assert repository.directory_history()[0]["after"]["source"][b["field"]] == "A" * 500


def test_cross_branch_contacts_do_not_become_normal_directory_updates(tmp_path):
    from clearprice.directory.matching import contact_scope_issue
    from clearprice.directory.store import build_proposals

    repository = seed(tmp_path)
    row = repository.directory()["records"][0]
    row.update(city="Arlington", state="MA")
    wrong = dict(
        record_id="D-1",
        field="Current supported address",
        value="760 S. Colorado Blvd., Glendale, CO 80246",
        source_url="https://example.com/contact",
    )
    assert "different state" in contact_scope_issue(row, wrong)
    assert not build_proposals(dict(id="s", contacts=[wrong]), [row])
    wrong = dict(wrong, value="12 Main St, Boston, MA 02110")
    assert "different city" in contact_scope_issue(row, wrong)
    wrong = dict(
        wrong, field="Current supported call number", value="212-555-0100", entity="Another Branch"
    )
    assert not build_proposals(dict(id="s", contacts=[wrong]), [row])
    good = dict(wrong, entity="Test Imaging")
    assert build_proposals(dict(id="s", contacts=[good]), [row])


def test_coordinates_are_not_north_american_contact_numbers():
    from clearprice.extraction.contact_values import PHONE_FIELD, values

    assert not values(PHONE_FIELD, "104.9847179")
    assert not extract_contacts("<p>Longitude: 104.9847179</p>", "https://example.com")[0]
    assert values(PHONE_FIELD, "+1 (212) 555-0100 ext 3")


def test_wrong_branch_contact_does_not_end_a_crawl_early():
    from clearprice.scraping.crawler import required_details

    hospital = dict(name="Arlington Imaging", url="https://example.com/", record_id="A")
    row = dict(id="A", name="Arlington Imaging", city="Arlington", state="MA", source={})
    contact = dict(
        record_id="A",
        hospital=hospital["name"],
        source_url=hospital["url"],
        field="Current supported address",
        value="760 Colorado Blvd, Glendale, CO 80246",
    )
    coverage = required_details(dict(baseline_records=[row], contacts=[contact]), hospital)
    assert not coverage["found"]["address"]
