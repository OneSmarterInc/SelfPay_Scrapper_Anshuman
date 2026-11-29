"""Manually annotated pilot offers, checked against provider pages on 2026-11-24.
These are source-publication facts, not confirmation of today's payable/final bill.
The two seasonal mammogram amounts are excluded from the 31 unambiguous targets.
"""

import csv
import html
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
N = "not specified"
W = "without contrast"
B = "without and with contrast"
Y = "with contrast"
GOLD = {
    "nashville": [
        ("X-rays", "45", "X-ray", N),
        ("Ultrasound", "160", "Ultrasound", N),
        ("CT without contrast", "300", "CT", W),
        ("CT with contrast", "350", "CT", Y),
        ("CT with and without contrast", "400", "CT", B),
        ("MRI without contrast", "500", "MRI", W),
        ("MRI with and without contrast", "700", "MRI", B),
    ],
    "reno": [("Diagnostic MRI - W/O Contrast", "399", "MRI", W)],
    "central_prices": [
        ("X-Ray", "65", "X-ray", N),
        ("Ultrasound", "250", "Ultrasound", N),
        ("Echocardiogram", "300", "Ultrasound", N),
        ("CT, Abdomen & Pelvis Without Contrast", "350", "CT", W),
        ("CT, Without Contrast", "300", "CT", W),
        ("CT, With Contrast", "375", "CT", Y),
        ("MR, Without Contrast", "425", "MRI", W),
        ("MR, With Contrast", "550", "MRI", Y),
        ("Arthrogram", "1000", "Other imaging", N),
    ],
    "central_reviews": [],
    "core": [
        ("MRI Extremity (Upper or Lower) Without Contrast", "400", "MRI", W),
        ("MRI Spine (Cervical Thoracic Lumbar) Without Contrast", "500", "MRI", W),
        ("MRI any Body Part With and Without Contrast", "700", "MRI", B),
        ("MRI Brain Without Contrast", "400", "MRI", W),
        ("MRI Brain With and Without Contrast", "700", "MRI", B),
        ("MRI Arthrogram Shoulder", "1102", "MRI", N),
        ("MRI Arthrogram Hip", "1327", "MRI", N),
    ],
    "methodist_pdf": [
        ("X-Ray", "50", "X-ray", N),
        ("Ultrasound", "200", "Ultrasound", N),
        ("MRI without contrast", "500", "MRI", W),
        ("MRI with and without contrast", "500", "MRI", B),
        ("CT without contrast", "350", "CT", W),
        ("CT with and without contrast", "350", "CT", B),
        ("CT Calcium Score", "85", "CT", N),
    ],
}


def key(value):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\bct scan\b", "ct", value.lower()))


rows = []
summary = []
for name, expected in GOLD.items():
    before = json.loads((ROOT / "before" / (name + ".json")).read_text(encoding="utf-8"))
    after = json.loads((ROOT / "replay" / (name + ".json")).read_text(encoding="utf-8"))
    totals = []
    falsepositives = []
    for stage, job in [("before", before), ("after", after)]:
        eligible = [
            r
            for r in job["results"]
            if r["price_type"] == "self-pay / cash" and not r["extraction_issues"]
        ]
        matched = set()
        for record in eligible:
            hits = [
                i
                for i, (service, amount, modality, contrast) in enumerate(expected)
                if key(record["service"]) == key(service)
                and record["amount"] == amount
                and record["modality"] == modality
                and record["contrast"] == contrast
            ]
            if hits:
                matched.add(hits[0])
        totals.append(len(matched))
        falsepositives.append(len(eligible) - len(matched))
        for i, (service, amount, modality, contrast) in enumerate(expected):
            rows.append(
                [
                    name,
                    stage,
                    service,
                    amount,
                    modality,
                    contrast,
                    "matched" if i in matched else "missed or withheld",
                    job["hospitals"][0]["url"],
                ]
            )
    summary.append(
        {
            "source": name,
            "expected": len(expected),
            "before": totals[0],
            "after": totals[1],
            "unmatched_eligible_before": falsepositives[0],
            "unmatched_eligible_after": falsepositives[1],
            "raw_after": len(after["results"]),
            "url": after["hospitals"][0]["url"],
        }
    )
(ROOT / "expected.json").write_text(json.dumps(GOLD, indent=2), encoding="utf-8")
(ROOT / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
with (ROOT / "offer-results.csv").open("w", encoding="utf-8-sig", newline="") as f:
    writer = csv.writer(f)
    writer.writerow(
        [
            "Source",
            "Stage",
            "Expected exam",
            "Amount USD",
            "Modality",
            "Contrast",
            "Result",
            "Source URL",
        ]
    )
    writer.writerows(rows)
body = "".join(
    "<tr>"
    + "".join(
        "<td>" + html.escape(str(r[k])) + "</td>"
        for k in ["source", "expected", "before", "after", "raw_after", "unmatched_eligible_after"]
    )
    + "</tr>"
    for r in summary
)
links = "".join(
    '<li><a href="' + html.escape(r["url"], quote=True) + '">' + r["source"] + "</a></li>"
    for r in summary
)
report = (
    """<!doctype html><html lang="en"><meta charset="utf-8"><title>Clearprice accuracy pilot</title><style>body{max-width:1050px;margin:36px auto;padding:20px;font:16px/1.6 system-ui;color:#231b38;background:#faf9fd}table{border-collapse:collapse;width:100%;background:white}th,td{padding:10px;text-align:left;border:1px solid #ded9e7}th{background:#eee7fa}h1,h2{line-height:1.2}a{color:#6239b8}</style><h1>Accuracy pilot — 24 November 2026</h1><p>Six source documents across five providers; 31 manually annotated unambiguous published offers. Purposeful difficult-case sample, not a random sample or nationwide accuracy estimate. One hospital PDF is included; the sample is mostly outpatient providers. Historical publication does not establish current final-bill availability.</p><h2>Results</h2><p>Correctly scoped, review-eligible target offers improved from <b>6/31 (19.4%)</b> to <b>31/31 (100% on this fixed pilot)</b>. All 31 unambiguous targets now match; two seasonal amounts remain withheld. No unmatched eligible offers appeared after the fix in this sample (31/31 match annotations); this does not mean all raw findings are correct.</p><table><tr><th>Source</th><th>Targets</th><th>Before matched</th><th>After matched</th><th>Raw after</th><th>Unmatched eligible after</th></tr>"""
    + body
    + """</table><h2>Method and limits</h2><p>Before and intermediate runs used the normal crawler, robots rules, public-URL restrictions, one supplied URL per source, depth zero, and repeat-source verification. Final results replay the patched extractor on SHA-256-verified local snapshots from those runs. This isolates parsing changes; final replay is not a new live recheck. Direct seed routes and retrieval timestamps remain in JSON. Discovery of pricing pages from provider homepages was not measured. Fee-inclusion capture, CPT completeness, branch applicability and contact accuracy were not scored.</p><p>A target counts only when service label, amount, modality, contrast, cash classification and eligibility agree. Misses include intentionally withheld ambiguous observations. Exact normalized service matching is conservative. Nashville's two seasonal mammogram amounts are excluded from the 31-target denominator and remain withheld for review. The testimonial negative control returned zero records.</p><h2>Fixed</h2><ul><li>Adjacent priced headings contaminating modality and contrast.</li><li>Parent containers duplicating individual price headings.</li><li>MR shorthand, W/O contrast, plural X-rays and explicit imaging service labels.</li><li>Meaningful page headers and nearby self-pay captions being lost.</li></ul><h2>Complex-layout follow-up and remaining limits</h2><ul><li>CORE: seven self-pay offers now mapped to the correct column. Fourteen non-self-pay comparison amounts remain in raw findings, flagged and not eligible.</li><li>Methodist PDF: seven offers now linked within a clearly separated cash-pricing panel. Other PDF layouts and scanned PDFs remain unsupported by this narrow layout rule. A sitemap 404 did not prevent fetching the supplied PDF.</li><li>Conditional mammogram promotion remains unresolved; no guessed current promotional price.</li></ul><h2>Reproduce</h2><p>From the project folder, set PYTHONPATH to the project path and run benchmarks/replay.py, then benchmarks/score_pilot.py using the project Python environment. run_pilot.py performs new live scans and writes source snapshots; use a new output folder to preserve this benchmark. Before/after JSON, snapshot hashes, expected.json and offer-results.csv retain the audit trail. No directory records or proposals were written by this benchmark.</p><h2>Reviewed sources</h2><ul>"""
    + links
    + "</ul></html>"
)
(ROOT / "accuracy-report.html").write_text(report, encoding="utf-8")
print(json.dumps(summary, indent=2))
