import asyncio

import httpx
import pytest
from test_parallel_crawler import job_for
from test_pdf_sections_and_contacts import Page

from clearprice.extraction.contacts import extract_contacts
from clearprice.extraction.html import extract_html
from clearprice.extraction.imaging import enrich
from clearprice.extraction.pdf import extract_pdf_page

URL = "https://example.com/pricing"


def rows(html):
    return [r for r in (enrich(r) for r in extract_html(html, URL)) if r]


def test_starkey_adjacent_address_does_not_include_the_phone():
    raw = b"<footer><div><p>2253 Heart Pine Ave,</p><p>Odessa, FL 33556</p><p>Phone: 813-723-5911</p></div></footer>"
    contacts, _ = extract_contacts(raw, URL)
    address = next(c for c in contacts if c["kind"] == "address")
    assert address["value"] == "2253 Heart Pine Ave, Odessa, FL 33556"
    assert address["evidence"] == address["value"]
    assert any(c["kind"] == "phone" and c["value"] == "813-723-5911" for c in contacts)


@pytest.mark.parametrize(
    "body",
    [
        "<div><p>2253 Heart Pine Ave,</p></div><div><p>Odessa, FL 33556</p></div>",
        "<p>2253 Heart Pine Ave,</p><h3>Other branch</h3><p>Odessa, FL 33556</p>",
        "<p>MRI $2253</p><p>Odessa, FL 33556</p>",
        "<p>2253 Heart Pine Ave,</p><p>Odessa</p>",
        "<p>2253 Heart Pine Ave,</p><p>Phone: 813-723-5911</p><p>Odessa, FL 33556</p>",
    ],
)
def test_address_parts_cannot_cross_containers_or_unrelated_lines(body):
    contacts, _ = extract_contacts(body, URL)
    assert not [c for c in contacts if c["kind"] == "address"]


def test_cash_pricing_table_keeps_exact_exam_scope():
    found = rows(
        "<h1>Cash Pricing</h1><table><tr><th>Radiology</th><th>Price</th></tr><tr><td>CT With Contrast (Includes IV/Labs)</td><td>$400</td></tr></table>"
    )
    assert len(found) == 1
    assert found[0]["price_type"] == "self-pay / cash"
    assert found[0]["service"] == "CT With Contrast (Includes IV/Labs)"
    assert "Cash Pricing" in found[0]["context"]


def test_card_keeps_page_cash_heading_and_per_body_part_evidence():
    found = rows(
        "<h1>Self-Pay Price List</h1><div><h2>X-Ray</h2><div><span>X-Ray (per body part)</span><span>$50</span></div></div>"
    )
    assert len(found) == 1 and found[0]["amount"] == "50"
    assert found[0]["price_type"] == "self-pay / cash"
    assert "per body part" in found[0]["context"]


def test_numbered_self_pay_declaration_is_kept_inside_its_package_section():
    found = rows(
        """<h1>Imaging</h1><section><header><h2>Screening packages</h2><p>Four self-pay screening packages, each interpreted by a radiologist.</p></header><article><h3>Whole Spine MRI</h3><p>$999</p></article></section><section><h2>Other services</h2><article><h3>Diagnostic MRI</h3><p>$1500</p></article></section>"""
    )
    cash = next(r for r in found if r["amount"] == "999")
    other = next(r for r in found if r["amount"] == "1500")
    assert cash["price_type"] == "self-pay / cash"
    assert "Four self-pay" in cash["context"]
    assert other["price_type"] != "self-pay / cash"


def test_cash_context_does_not_make_insurance_column_eligible():
    found = rows(
        "<h1>Cash Pricing</h1><table><tr><th>Exam</th><th>Cash Price</th><th>Insurance Rate</th></tr><tr><td>MRI without contrast</td><td>$399</td><td>$1200</td></tr></table>"
    )
    assert next(r for r in found if r["amount"] == "399")["price_type"] == "self-pay / cash"
    insurance = next(r for r in found if r["amount"] == "1200")
    assert insurance["price_type"] != "self-pay / cash" and insurance["extraction_issues"]


def test_cash_named_url_is_not_evidence_without_a_source_declaration():
    found = [
        enrich(r)
        for r in extract_html(
            "<h1>Imaging</h1><p>MRI $399</p>", "https://example.com/cash-pricing/"
        )
    ]
    assert found[0]["price_type"] != "self-pay / cash"


@pytest.mark.parametrize(
    "declaration", ["Cash pricing is not available", "Cash prices not accepted"]
)
def test_negated_cash_pricing_heading_is_not_a_cash_offer(declaration):
    found = rows(f"<h1>{declaration}</h1><p>MRI $399</p>")
    assert found[0]["price_type"] != "self-pay / cash"


def test_pdf_fallback_keeps_declared_cash_scope_and_ambiguous_amount_warnings():
    page = Page(
        "MRI scan without contrast $495\nMRI scan with contrast $645\nEchocardiogram $500 with Definity $800\nSELF-PAY PRICE"
    )
    found, _ = extract_pdf_page(page, URL + ".pdf", 1)
    found = [enrich(r) for r in found]
    assert all(r["price_type"] == "self-pay / cash" for r in found)
    assert all(r["page"] == 1 for r in found)
    assert not next(r for r in found if r["amount"] == "495")["extraction_issues"]
    assert all(r["extraction_issues"] for r in found if r["amount"] in ("500", "800"))


def test_pdf_insurance_heading_overrides_document_cash_heading():
    found, _ = extract_pdf_page(
        Page("INSURANCE RATES\nMRI without contrast $1200"), URL + ".pdf", 2, "SELF-PAY PRICE"
    )
    assert enrich(found[0])["price_type"] != "self-pay / cash"


@pytest.mark.parametrize("failure", [403, "network"])
def test_unavailable_robots_has_explicit_coverage_and_never_fetches_prices(monkeypatch, failure):
    import clearprice.scraping.crawler as crawler

    job = job_for(["example.com"])
    job.pop("concurrency")
    calls = []

    async def fetch(client, url, seed):
        calls.append(url)
        if failure == "network":
            raise httpx.ReadError("temporary transport failure")
        response = httpx.Response(failure, request=httpx.Request("GET", url))
        raise httpx.HTTPStatusError("Access denied", request=response.request, response=response)

    monkeypatch.setattr(crawler, "fetch", fetch)
    asyncio.run(crawler.crawl(job, lambda _: None))
    hospital = job["hospitals"][0]
    assert hospital["coverage_status"] == "blocked or unavailable"
    assert hospital["access_issue"]["stage"] == "robots"
    assert hospital["access_issue"]["next_step"]
    assert calls == ["https://example.com/robots.txt"] and not job["results"]
