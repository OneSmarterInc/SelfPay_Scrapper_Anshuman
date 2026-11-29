import pytest

from clearprice.extraction.html import extract_html, extract_text


@pytest.mark.parametrize(
    "label,amount",
    [
        ("X-Ray", "65"),
        ("Ultrasound", "250"),
        ("CT, Without Contrast", "300"),
        ("MR, Without Contrast", "425"),
    ],
)
def test_spaced_hyphen_separates_a_published_service_from_its_price(label, amount):
    rows = extract_html(
        f"<h1>Affordable Cash Prices USD</h1><h3>{label} - ${amount}</h3>",
        "https://provider.example/pricing",
    )
    assert [(r["service"], r["amount"]) for r in rows] == [(label, amount)]


@pytest.mark.parametrize(
    "text",
    [
        "MRI refund -$499",
        "MRI refund - $499",
        "MRI -$499",
        "MRI − $499",
        "MRI credit - $499",
        "MRI | - $499",
        "- $499",
        "MRI refund -499 USD",
    ],
)
def test_actual_negative_or_refund_amounts_stay_excluded(text):
    assert not extract_text(text, "https://provider.example/pricing", context="Cash MRI prices")
