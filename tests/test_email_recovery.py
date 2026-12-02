import pytest

from clearprice.directory.linking import ScanLinker, link_saved_job
from clearprice.extraction.contacts import extract_contacts
from clearprice.scraping import crawler, focus


@pytest.mark.parametrize(
    "html",
    [
        "<p>info [at] clinic [dot] org</p>",
        "<p>info<span>@</span>clinic.org</p>",
        "<p>" + "word " * 400 + "info@clinic.org</p>",
        '<a data-cfemail="650c0b030a2506090c0b0c064b0a1702">[email protected]</a>',
        '<a href="mailto:info%40clinic.org?subject=Hello">Email</a>',
    ],
)
def test_published_email_formats(html):
    contacts, _ = extract_contacts(html, "https://clinic.org/contact")
    assert {c["value"] for c in contacts if c["kind"] == "email"} == {"info@clinic.org"}


def test_no_cross_block_or_hidden_email():
    contacts, _ = extract_contacts(
        "<div><p>info</p><p>@clinic.org</p></div>"
        "<script>info@clinic.org</script><p hidden>info@clinic.org</p>"
        '<a data-cfemail="broken">Email</a>',
        "https://clinic.org",
    )
    assert not contacts


def test_adjacent_label_does_not_become_part_of_address():
    contacts, _ = extract_contacts(
        "<p><b>Email</b><span>info@clinic.org</span></p>", "https://clinic.org"
    )
    assert {c["value"] for c in contacts} == {"info@clinic.org"}


def test_uploaded_scan_is_linked_before_crawling(monkeypatch):
    import asyncio

    from test_scan_excel import file

    import clearprice.web as web

    rows = records()
    monkeypatch.setattr(web, "directory", lambda: {"records": rows})
    monkeypatch.setattr(web, "JOBS", {})
    monkeypatch.setattr(web, "save", lambda job: None)

    async def noop(job):
        pass

    monkeypatch.setattr(web, "run_scan", noop)
    payload = web.ScanInput(files=[vars(file([["North Imaging", "https://network.org/", ""]]))])
    response = asyncio.run(web.start_scan(payload))
    job = web.JOBS[response["id"]]
    assert job["hospitals"][0]["record_id"] == "A"
    assert job["baseline_records"][0]["id"] == "A"


def records():
    return [
        {"id": "A", "name": "North Imaging LLC", "urls": ["https://network.org/north"]},
        {"id": "B", "name": "South Imaging", "urls": ["https://network.org/south"]},
    ]


def test_linking_never_guesses_shared_branch():
    linker = ScanLinker(records())
    assert linker.link({"name": "North Imaging", "url": "https://www.network.org/"}) == "A"
    assert linker.link({"name": "network.org", "url": "https://network.org/north"}) == "A"
    assert linker.link({"name": "network.org", "url": "https://network.org/"}) is None
    assert linker.link({"name": "Other Center", "url": "https://network.org/north"}) is None
    assert linker.link({"name": "North Imaging", "url": "https://other.org/"}) is None


def test_repair_preserves_source_and_uses_provider_index():
    job = {
        "hospitals": [{"name": "North Imaging", "url": "https://network.org/"}],
        "contacts": [
            {
                "record_id": "",
                "scan_provider_index": 0,
                "value": "info@clinic.org",
                "source_url": "https://network.org/contact",
            }
        ],
    }
    fixed = link_saved_job(job, records())
    assert fixed["contacts"][0]["record_id"] == "A"
    assert fixed["baseline_records"][0]["id"] == "A"
    assert job["contacts"][0]["record_id"] == ""
    assert fixed["contacts"][0]["source_url"] == job["contacts"][0]["source_url"]
    assert link_saved_job(fixed, records()) == fixed


def test_missing_email_keeps_contact_routes_open():
    coverage = {
        "complete": True,
        "found": {"price": True, "phone": True, "address": True, "email": False},
    }
    assert not crawler.early_stop_reason(coverage, [(1, 1, "https://clinic.org/contact")], 12)
    coverage["found"]["email"] = True
    assert crawler.early_stop_reason(coverage, [(1, 1, "https://clinic.org/contact")], 12)


def test_email_support_sources_are_discovered():
    for path in ("/medical-records", "/patient-relations", "/patient-support.pdf"):
        assert focus.priority("https://clinic.org" + path) == 1
        assert not focus.skip_reason("https://clinic.org" + path, depth=1)


@pytest.mark.parametrize("explicit_limit,expected", [(None, True), (1, False)])
def test_contact_followup_survives_normal_budget_but_respects_user_limit(
    monkeypatch, explicit_limit, expected
):
    import asyncio

    from clearprice.scraping import browser

    job = {
        "hospitals": [{"name": "Clinic", "url": "https://clinic.org/"}],
        "max_pages": explicit_limit,
        "max_depth": None,
        "pages": [],
        "results": [],
        "warnings": [],
    }

    async def fetch(client, url, seed):
        if url.endswith("robots.txt"):
            return url, "text/plain", b"User-agent: *\nAllow: /"
        if url.endswith("sitemap.xml"):
            return url, "text/xml", b"<urlset></urlset>"
        if url.endswith("/contact"):
            return url, "text/html", b"<html><p>info@clinic.org</p></html>"
        return url, "text/html", b'<html><a href="/contact">Contact</a></html>'

    async def sleep(_):
        pass

    monkeypatch.setattr(focus, "MAX_PAGES", 1)
    monkeypatch.setattr(crawler, "fetch", fetch)
    monkeypatch.setattr(crawler.asyncio, "sleep", sleep)
    monkeypatch.setattr(browser, "needs_render", lambda *a: False)
    asyncio.run(crawler.crawl(job, lambda _: None))
    assert any(c["kind"] == "email" for c in job["contacts"]) == expected
    assert job["hospitals"][0]["focused_attempts"] <= 1 + focus.EMAIL_FOLLOWUP_PAGES


def test_relinked_email_creates_directory_proposal():
    from clearprice.directory.store import build_proposals

    rows = records()
    for row in rows:
        row["source"] = {}
    job = {
        "id": "scan",
        "hospitals": [{"name": "North Imaging", "url": "https://network.org/"}],
        "contacts": [
            {
                "kind": "email",
                "field": "Current usable email",
                "record_id": "",
                "scan_provider_index": 0,
                "value": "info@clinic.org",
                "source_url": "https://network.org/contact",
            }
        ],
    }
    proposals = build_proposals(job, rows)
    assert len(proposals) == 1
    assert proposals[0]["record_id"] == "A"
