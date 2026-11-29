import asyncio
import json

from clearprice.scraping import crawler, focus


def test_old_report_observations_are_retained_and_manual_reviews_preserved():
    saved = {
        "id": "old",
        "source_url": "https://example.com/chna/report.pdf",
        "amount": "399",
        "review": "unreviewed",
    }
    accepted = {**saved, "id": "manual", "review": "accepted"}
    job = {"results": [saved, accepted]}
    focus.qualify_saved(job)
    focus.qualify_saved(job)
    assert len(saved["extraction_issues"]) == 1
    assert saved["id"] == "old" and saved["amount"] == "399" and saved["review"] == "unreviewed"
    assert "extraction_issues" not in accepted


def test_prices_contacts_and_imaging_are_kept_but_reports_and_sibling_branches_are_not():
    seed = "https://example.com/facilities/shelby-hospital"
    assert not focus.skip_reason(seed, seed=seed)
    for url, label in [
        ("/pricing", ""),
        ("/contact", ""),
        ("/services/mri", ""),
        ("/opaque.pdf", "Cash pricing"),
        ("/referral.pdf", "Referral form"),
    ]:
        assert not focus.skip_reason("https://example.com" + url, label, seed=seed, depth=1)
    for url, label in [
        ("/chna/report.pdf", "Community Health Needs Assessment"),
        ("/about/annual-report.pdf", ""),
        ("/news", ""),
        ("/facilities/princeton-hospital", ""),
        ("/opaque.pdf", "Download"),
    ]:
        assert focus.skip_reason("https://example.com" + url, label, seed=seed, depth=1)
    assert focus.priority("https://example.com/services/mri") == 0
    assert focus.priority("https://example.com/pricing") < focus.priority(
        "https://example.com/contact"
    )


def test_ocr_ignores_logos_and_keeps_scanned_pricing():
    assert not focus.needs_ocr(1000, True, False, "Our history and hospital logo", "")
    assert not focus.needs_ocr(40, False, True, "MRI cash $399", "")
    assert focus.needs_ocr(0, False, False, "", "SELF-PAY PRICING")
    assert focus.needs_ocr(100, True, False, "SELF-PAY PRICING", "")
    assert focus.unrelated_pdf(
        "https://example.com/download", "Community Health Needs Assessment 2026"
    )


def test_legacy_frontier_keeps_saved_evidence_and_uses_a_fresh_focused_budget(
    monkeypatch,
):
    origin = "https://example.com/"
    report = origin + "chna/report.pdf"
    price = origin + "pricing"
    job = {
        "id": "legacy-focus",
        "hospitals": [{"name": "Clinic", "url": origin, "record_id": "one"}],
        "pages": [{"url": origin, "status": "read", "provider_index": 0}],
        "results": [
            {
                "id": "saved",
                "record_id": "one",
                "hospital": "Clinic",
                "source_url": origin,
            }
        ],
        "contacts": [],
        "entities": [],
        "warnings": [],
        "max_pages": None,
        "max_depth": None,
    }
    crawler.checkpoint(
        job,
        0,
        [(0, 2, report), (0, 2, price)],
        {origin, report, price},
        {origin},
        {
            report: [{"url": report, "via": "Community Health Needs Assessment"}],
            price: [{"url": price, "via": "Cash prices"}],
        },
        391,
    )
    restored = json.loads(json.dumps(job))
    calls = []

    async def fetch(client, url, seed):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return url, "text/plain", b"User-agent: *\nAllow: /"
        assert url == price
        return (
            url,
            "text/html",
            b"<html><h1>Self-pay cash USD</h1><p>MRI without contrast $399</p></html>",
        )

    async def sleep(_):
        pass

    monkeypatch.setattr(crawler, "fetch", fetch)
    monkeypatch.setattr(crawler.asyncio, "sleep", sleep)
    asyncio.run(crawler.crawl(restored, lambda _: None))
    assert report not in calls and calls.count(price) == 2
    assert {"saved"} < {r["id"] for r in restored["results"]}
    assert restored["pages"][0]["url"] == origin
    hospital = restored["hospitals"][0]
    assert hospital["focused_attempts"] == 1
    assert any(r["url"] == report for r in hospital["focused_deferred_routes"])
    assert hospital["coverage_status"] == "incomplete"


def test_mixed_site_preserves_price_phone_email_and_address_without_fetching_reports(
    monkeypatch,
):
    from test_scan_flow_audit import CONTACT, PRICE, run

    pages = {
        "/": '<a href="/pricing">Cash pricing</a><a href="/contact">Contact</a><a href="/chna/report.pdf">Community health needs assessment</a>',
        "/pricing": PRICE,
        "/contact": CONTACT + '<a href="mailto:scheduling@example.com">Email</a>',
        "/chna/report.pdf": "Not fetched",
        **{f"/news/{i}": "Not fetched" for i in range(50)},
    }
    job, calls = run(monkeypatch, pages, limit=None)
    assert not any("/chna/" in u or "/news/" in u for u in calls)
    assert job["hospitals"][0]["required_details"]["complete"]
    assert job["hospitals"][0]["required_details"]["found"]["email"]
    assert {r["amount"] for r in job["results"]} == {"399"}


def test_ocr_budget_preserves_later_text_prices_and_marks_image_coverage_partial(
    monkeypatch,
):
    from types import SimpleNamespace

    from test_pdf_scan_flow import Page

    from clearprice.extraction import ocr
    from clearprice.scraping import browser

    pages = (
        [Page("SELF-PAY PRICING")]
        + [Page("") for _ in range(5)]
        + [
            Page(
                "MRI\n  Without Contrast                      $345\nPublished service list for this medical imaging facility."
            )
        ]
    )
    calls = []

    def recognize(raw, number, url, **kwargs):
        calls.append(number)
        return [], 100

    async def fetch(client, url, seed):
        if url.endswith("/robots.txt"):
            return url, "text/plain", b"User-agent: *\nAllow: /"
        if url.endswith("/sitemap.xml"):
            return url, "text/xml", b"<urlset/>"
        if url.endswith("/cms-hpt.txt"):
            return url, "text/plain", b""
        if url.endswith("/prices.pdf"):
            return url, "application/pdf", b"%PDF-test"
        return url, "text/html", b"<html>Homepage</html>"

    async def sleep(_):
        pass

    monkeypatch.setattr(ocr, "ocr_page", recognize)
    monkeypatch.setattr(browser, "needs_render", lambda *args: False)
    monkeypatch.setattr(crawler, "fetch", fetch)
    monkeypatch.setattr(crawler, "PdfReader", lambda _: SimpleNamespace(pages=pages))
    monkeypatch.setattr(crawler.asyncio, "sleep", sleep)
    job = {
        "id": "ocr-budget",
        "hospitals": [
            {
                "name": "Clinic",
                "url": "https://example.com/prices.pdf",
                "record_id": "one",
            }
        ],
        "max_pages": 3,
        "pages": [],
        "results": [],
        "contacts": [],
        "warnings": [],
    }
    asyncio.run(crawler.crawl(job, lambda _: None))
    assert len(calls) == focus.MAX_OCR_PAGES
    assert {r["amount"] for r in job["results"]} == {"345"}
    assert any(
        p["status"] == "partial" and "focused OCR budget" in p["detail"] for p in job["pages"]
    )
    assert job["hospitals"][0]["coverage_status"] == "incomplete"
