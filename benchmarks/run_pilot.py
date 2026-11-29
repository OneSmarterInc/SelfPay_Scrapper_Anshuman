import asyncio
import json
import sys
from pathlib import Path

import clearprice.scraping.crawler as crawler
from clearprice.scraping.crawler import crawl

SOURCES = {
    "nashville": "https://www.nashvilleimaging.com/self-pay-payment-options",
    "reno": "https://advancedimagingreno.com/clinical-diagnostic-mri/",
    "central_prices": "https://centralparkaustin.com/affordable-cash-prices/",
    "central_reviews": "https://centralparkaustin.com/patient-reviews/",
    "core": "https://www.coreorthosports.com/orthopedic-services/mri/",
    "methodist_pdf": "https://methodistmckinneyhospital.com/wp-content/uploads/2023/08/Methodist_McK_Imaging_Flyer_FINAL-v2-with-hours.pdf",
}
ROOT = Path(__file__).resolve().parent

ROOT = ROOT / (sys.argv[1] if len(sys.argv) > 1 else "after")
ROOT.mkdir(exist_ok=True)

original_fetch = crawler.fetch


async def capture(client, url, seed):
    final, kind, raw = await original_fetch(client, url, seed)
    if url == seed:
        import hashlib

        digest = hashlib.sha256(raw).hexdigest()
        (ROOT / (digest + (".pdf" if raw.startswith(b"%PDF") else ".html"))).write_bytes(raw)
    return final, kind, raw


crawler.fetch = capture


async def main():
    for key, url in SOURCES.items():
        job = {
            "id": "benchmark-" + key,
            "status": "queued",
            "hospitals": [{"name": key, "url": url, "record_id": None}],
            "max_pages": 1,
            "max_depth": 0,
            "pages": [],
            "results": [],
            "warnings": [],
            "current_url": "",
            "cancel_requested": False,
        }
        await crawl(job, lambda j: None)
        (ROOT / (key + ".json")).write_text(
            json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            key,
            job["status"],
            len(job["results"]),
            [(p.get("status"), p.get("detail", "")) for p in job["pages"]],
            flush=True,
        )
        for r in job["results"]:
            print(
                json.dumps(
                    {
                        k: r.get(k)
                        for k in [
                            "service",
                            "amount",
                            "modality",
                            "contrast",
                            "price_type",
                            "extraction_issues",
                            "verification_status",
                            "page",
                        ]
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )


if __name__ == "__main__":
    asyncio.run(main())
