import json
import sys
from pathlib import Path

key = sys.argv[1]
job = json.loads(
    (Path(__file__).resolve().parents[1] / "data" / (key + ".json")).read_text(encoding="utf-8")
)
expected = {
    "D-18": (
        "payment-and-financing",
        {
            "Whole Spine MRI": "999",
            "Neuro-Spine MRI": "1499",
            "Whole Body MRI": "1999",
            "Whole Body MRI — Complete": "5999",
            "Diagnostic MRI - W/O Contrast": "399",
        },
    ),
    "D-23": (
        "affordable-cash-prices",
        {
            "X-Ray": "65",
            "Ultrasound": "250",
            "Echocardiogram": "300",
            "CT, Abdomen & Pelvis Without Contrast": "350",
            "CT, Without Contrast": "300",
            "CT, With Contrast": "375",
            "MR, Without Contrast": "425",
            "MR, With Contrast": "550",
            "Arthrogram": "1000",
        },
    ),
    "D-22": (
        "self-pay-payment-options",
        {
            "X-rays": "45",
            "Ultrasound": "160",
            "CT without contrast": "300",
            "CT with contrast": "350",
            "CT with and without contrast": "400",
            "MRI without contrast": "500",
            "MRI with and without contrast": "700",
        },
    ),
}
report = {"scan_id": key, "status": job["status"], "centers": []}
for hospital in job["hospitals"]:
    rid = hospital["record_id"]
    part, prices = expected[rid]
    rows = [
        r for r in job["results"] if r.get("record_id") == rid and part in r.get("source_url", "")
    ]
    eligible = [
        r
        for r in rows
        if r.get("price_type") == "self-pay / cash"
        and r.get("currency") == "USD"
        and not r.get("extraction_issues")
        and r.get("verification_status") == "repeated source match"
    ]
    found = {(r["service"], r["amount"]) for r in eligible}
    matched = [name for name, amount in prices.items() if (name, amount) in found]
    report["centers"].append(
        {
            "id": rid,
            "name": hospital["name"],
            "expected": len(prices),
            "matched": len(matched),
            "missing": [name for name in prices if name not in matched],
            "unexpected": [list(item) for item in found if prices.get(item[0]) != item[1]],
            "attempted_pages": hospital.get("attempted_pages"),
            "remaining_routes": hospital.get("remaining_routes"),
            "stop_reason": hospital.get("stop_reason"),
            "required_details": hospital.get("required_details"),
            "source": eligible[0]["source_url"] if eligible else None,
            "flagged": [
                {
                    "service": r["service"],
                    "amount": r["amount"],
                    "issues": r.get("extraction_issues"),
                }
                for r in rows
                if r.get("extraction_issues")
            ],
        }
    )
sequence = []
for page in job["pages"]:
    if not sequence or sequence[-1] != page["hospital"]:
        sequence.append(page["hospital"])
report["center_order"] = sequence
report["correct_center_progression"] = sequence == [h["name"] for h in job["hospitals"]]
report["all_expected_matched"] = all(
    c["matched"] == c["expected"] and not c["unexpected"] for c in report["centers"]
)
report["page_errors"] = [
    {"url": p["url"], "detail": p.get("detail")}
    for p in job["pages"]
    if p["status"] in ("error", "blocked")
]
if job["status"] == "completed":
    (Path(__file__).parent / ("live-validation-" + key[:8] + ".json")).write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
print(json.dumps(report, ensure_ascii=True, indent=2))
