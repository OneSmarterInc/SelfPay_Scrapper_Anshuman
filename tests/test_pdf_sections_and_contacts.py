import pytest

from clearprice.extraction.imaging import enrich
from clearprice.extraction.pdf import extract_pdf_page, pricing_context
from clearprice.extraction.pdf_contacts import extract_pdf_contacts


class Page:
    def __init__(self, text, layout=None):
        self.text, self.layout = text, layout or text

    def extract_text(self, **kwargs):
        return self.layout if kwargs.get("extraction_mode") == "layout" else self.text


def test_section_table_joins_pdf_text_lines_without_ocr():
    page = Page(
        "SELF-PAY PRICING\nMRI\nWithout Contrast\n$345\nCT\nWithout Contrast\n$325",
        "     SELF-PAY PRICING\nMRI\n  Without Contrast                $345\nCT\n  Without Contrast                $325",
    )
    rows, _ = extract_pdf_page(page, "https://example.com/prices.pdf", 1)
    rows = [enrich(row) for row in rows]
    assert [(r["service"], r["amount"], r["modality"]) for r in rows] == [
        ("MRI Without Contrast", "345", "MRI"),
        ("CT Without Contrast", "325", "CT"),
    ]
    assert all(r["price_type"] == "self-pay / cash" for r in rows)
    assert all(r["page"] == 1 and "Without Contrast" in r["evidence"] for r in rows)


def test_document_cash_heading_carries_to_later_pdf_pages():
    context = pricing_context("SELF-PAY PRICING\nMRI\n")
    page = Page("X-ray\nAll X-rays\n$80", "X-ray\n  All X-rays                   $80")
    rows, _ = extract_pdf_page(page, "https://example.com/prices.pdf", 2, context)
    assert enrich(rows[0])["price_type"] == "self-pay / cash" and rows[0]["page"] == 2


def test_unknown_pdf_heading_does_not_inherit_previous_modality():
    page = Page(
        "SELF-PAY PRICING\nMRI\n  Without Contrast             $345\nAdministrative Fees\n  Cancellation                  $50"
    )
    rows, _ = extract_pdf_page(page, "https://example.com/prices.pdf", 1)
    assert [r["amount"] for r in rows] == ["345"]


def test_pdf_cpt_codes_and_estimate_qualifier_are_preserved():
    page = Page(
        "CPT Code Procedure\n2025 Self Pay\nPrice\n70551 MRI BRAIN W/O DYE          $311.51\nPrices are estimates."
    )
    rows, _ = extract_pdf_page(page, "https://example.com/prices.pdf", 1)
    assert rows[0]["cpt"] == "70551" and rows[0]["service"] == "MRI BRAIN W/O DYE"
    assert rows[0]["qualifier"] == "estimate - confirm current price"


def test_pdf_contacts_keep_page_and_exclude_separate_fax_labels():
    page = Page(
        "TO SCHEDULE\nP: 972.569.2717\nF:\n972.569.2798\nADDRESS | 8000 W. Eldorado Pkwy, McKinney, TX 75070"
    )
    rows = extract_pdf_contacts(page, "https://example.com/flyer.pdf", 2)
    assert {r["value"] for r in rows if r["kind"] == "phone"} == {"972.569.2717"}
    assert any(r["kind"] == "address" and "McKinney" in r["value"] for r in rows)
    assert all(r["page"] == 2 for r in rows)


def test_pdf_supervisor_mobile_remain_role_scoped():
    page = Page(
        "RADIOLOGY SUPERVISOR\nPerson Name\nP: 972.569.2736\nC: 214.629.2054\nTO SCHEDULE\nP: 972.569.2717"
    )
    rows = extract_pdf_contacts(page, "https://example.com/flyer.pdf", 2)
    assert all(
        r.get("scope_issues") for r in rows if r["value"] in ("972.569.2736", "214.629.2054")
    )
    assert not next(r for r in rows if r["value"] == "972.569.2717").get("scope_issues")


def test_wrapped_pdf_exam_label_keeps_per_study_qualification():
    page = Page(
        "CASH PRICE LIST\nUltrasound (excluding vascular studies)\n(Per study/CPT code-i.e. Abd/Pelvis = 2 studies)          $150"
    )
    rows, _ = extract_pdf_page(page, "https://example.com/prices.pdf", 1)
    assert (
        len(rows) == 1 and "Ultrasound" in rows[0]["service"] and "2 studies" in rows[0]["service"]
    )
    assert enrich(rows[0])["price_type"] == "self-pay / cash"


@pytest.mark.parametrize(
    "label,contrast",
    [
        ("MRI w/out contrast", "without contrast"),
        ("General MRIs w/out", "without contrast"),
        ("General MRIs w/ only", "with contrast"),
        ("MRI with/without contrast", "without and with contrast"),
        ("MRI w/o & w/dye", "without and with contrast"),
    ],
)
def test_published_contrast_abbreviations(label, contrast):
    from clearprice.extraction.html import extract_text

    row = enrich(
        extract_text(label + " $399", "https://example.com/pricing", context="Self-pay prices")[0]
    )
    assert row["contrast"] == contrast


def test_cash_pay_column_is_eligible_without_promoting_exam_price_column():
    from clearprice.extraction.html import extract_html

    html = "<h1>MRI pricing</h1><table><tr><th>Exam</th><th>Exam Price</th><th>Cash pay</th></tr><tr><td>MRI Brain without contrast</td><td>$1080</td><td>$550</td></tr></table>"
    rows = [enrich(r) for r in extract_html(html, "https://example.com/pricing")]
    assert next(r for r in rows if r["amount"] == "550")["price_type"] == "self-pay / cash"
    assert next(r for r in rows if r["amount"] == "1080")["price_type"] != "self-pay / cash"


def test_promo_and_sedation_are_not_plain_full_exam_offers():
    from clearprice.extraction.html import extract_text

    promo = enrich(
        extract_text(
            "Mammography $99 Promo", "https://example.com/pricing", context="Self-pay prices"
        )[0]
    )
    assert promo["qualifier"] != "listed"
    sedation = enrich(
        extract_text(
            "MRI IV Sedation Adult Min 2 hr $1509",
            "https://example.com/pricing",
            context="Self-pay prices",
        )[0]
    )
    assert sedation["extraction_issues"]


def test_priced_dexa_row_is_not_misread_as_a_heading():
    page = Page(
        "SELF-PAY PRICING\nX-ray\n  DEXA (bone density scan)                   $150\n  Body Composition with DEXA                $195"
    )
    rows, _ = extract_pdf_page(page, "https://example.com/prices.pdf", 1)
    assert [(r["service"], r["amount"]) for r in rows] == [
        ("DEXA (bone density scan)", "150"),
        ("Body Composition with DEXA", "195"),
    ]
    assert all(not r["extraction_issues"] for r in rows)


def test_cpt_code_column_is_preserved_in_metadata_and_cash_negation_is_honored():
    from clearprice.extraction.html import extract_html, extract_text

    html = "<h1>MRI pricing</h1><table><tr><th>CPT code</th><th>Exam</th><th>Cash pay</th></tr><tr><td>70551</td><td>MRI Brain without contrast</td><td>$550</td></tr></table>"
    row = enrich(extract_html(html, "https://example.com/pricing")[0])
    assert row["cpt"] == "70551"
    negated = enrich(
        extract_text("MRI $550", "https://example.com/pricing", context="Cash pay not accepted")[0]
    )
    assert negated["price_type"] != "self-pay / cash"


def test_ie_in_printed_service_scope_is_not_a_personal_anecdote():
    from clearprice.extraction.html import extract_text

    row = enrich(
        extract_text(
            "Ultrasound per study (i.e. Abd/Pelvis = 2 studies) $150",
            "https://example.com/pricing",
            context="Cash price list",
        )[0]
    )
    assert not row["extraction_issues"]
