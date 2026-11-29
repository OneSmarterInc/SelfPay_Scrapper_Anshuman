"""Replay the final extractor against hash-verified fetched snapshots; no network or DB writes."""

import hashlib
import io
import json
from pathlib import Path

from pypdf import PdfReader

from clearprice.extraction.html import extract_html
from clearprice.extraction.imaging import enrich
from clearprice.extraction.pdf import extract_pdf_page

ROOT = Path(__file__).resolve().parent
out = ROOT / "replay"
out.mkdir(exist_ok=True)
for file in (ROOT / "after").glob("*.json"):
    job = json.loads(file.read_text(encoding="utf-8"))
    results = []
    for page in job["pages"]:
        digest = page.get("content_sha256")
        if not digest:
            continue
        sources = list((ROOT / "after").glob(digest + ".*"))
        assert len(sources) == 1
        raw = sources[0].read_bytes()
        assert hashlib.sha256(raw).hexdigest() == digest
        if raw.startswith(b"%PDF"):
            records = []
            for number, pdfpage in enumerate(PdfReader(io.BytesIO(raw)).pages, 1):
                records.extend(extract_pdf_page(pdfpage, page["url"], number)[0])
        else:
            records = extract_html(raw, page["url"])
        for row in records:
            row = enrich(row)
            if row:
                row.update(
                    content_sha256=digest,
                    crawl_route=page["crawl_route"],
                    retrieved_at=page["retrieved_at"],
                )
                results.append(row)
    job["results"] = results
    job["benchmark_mode"] = "Offline extraction replay; live recheck status is not asserted"
    (out / file.name).write_text(json.dumps(job, indent=2, ensure_ascii=False), encoding="utf-8")
    eligible = [
        r for r in results if r["price_type"] == "self-pay / cash" and not r["extraction_issues"]
    ]
    print(
        file.stem,
        len(results),
        "raw;",
        len(eligible),
        "eligible",
        [(r["service"], r["amount"], r["contrast"]) for r in eligible],
    )
