import asyncio
from types import SimpleNamespace

import clearprice.scraping.crawler as crawler


class Page:
    images = []

    def __init__(self, text):
        self.text = text

    def extract_text(self, **kwargs):
        return self.text


def test_submitted_pdf_preserves_document_context_contacts_and_verification(monkeypatch):
    url = "https://example.com/prices.pdf"
    pages = [
        Page(
            "SELF-PAY PRICING\nMRI\n  Without Contrast                      $345\nPublished service list for this medical imaging facility."
        ),
        Page(
            "X-ray\n  All X-rays                           $80\nTO SCHEDULE\nP: 972.569.2717\nF: 972.569.2798\nADDRESS | 8000 W. Eldorado Pkwy, McKinney, TX 75070"
        ),
    ]
    calls = []

    async def fetch(client, target, seed):
        calls.append(target)
        if target.endswith("/robots.txt"):
            return target, "text/plain", b"User-agent: *\nAllow: /"
        if target.endswith("/sitemap.xml"):
            return target, "text/xml", b"<urlset/>"
        if target.endswith("/cms-hpt.txt"):
            return target, "text/plain", b""
        if target == url:
            return target, "application/pdf", b"%PDF-test"
        return target, "text/html", b"<html>No prices on homepage</html>"

    async def sleep(_):
        pass

    monkeypatch.setattr(crawler, "fetch", fetch)
    monkeypatch.setattr(crawler, "PdfReader", lambda _: SimpleNamespace(pages=pages))
    monkeypatch.setattr(crawler.asyncio, "sleep", sleep)
    job = {
        "id": "pdf-flow",
        "hospitals": [{"name": "Test Imaging", "url": url, "record_id": "one"}],
        "pages": [],
        "results": [],
        "warnings": [],
        "max_pages": 3,
        "max_depth": 1,
    }
    asyncio.run(crawler.crawl(job, lambda _: None))
    assert calls.count(url) == 2
    assert {(r["amount"], r["page"]) for r in job["results"]} == {("345", 1), ("80", 2)}
    assert all(
        r["price_type"] == "self-pay / cash" and r["verification_status"] == "repeated source match"
        for r in job["results"]
    )
    phones = [c for c in job["contacts"] if c["kind"] == "phone"]
    assert [c["value"] for c in phones] == ["972.569.2717"]
    assert all(c["page"] == 2 and c["content_sha256"] and c["crawl_route"] for c in job["contacts"])
