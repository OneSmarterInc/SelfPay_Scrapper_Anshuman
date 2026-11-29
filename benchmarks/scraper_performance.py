"""Repeatable offline benchmark; writes only to temporary directories.

Run: python -m benchmarks.scraper_performance --browser --ocr --output report.json
Timings measure fixtures, not a promise about provider website response times.
"""

import argparse
import asyncio
import io
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from clearprice.scraping.cache import ResponseCache
from clearprice.storage import checkpoints


def measure(operation):
    started = time.perf_counter()
    result = operation()
    return result, round(time.perf_counter() - started, 4)


def checkpoint_benchmark():
    job = {
        "id": "fixture",
        "status": "running",
        "hospitals": [{"name": str(i)} for i in range(400)],
        "checkpoint": {"version": 2, "workers": {}},
        "pages": [],
        "contacts": [],
        "entities": [],
        "results": [
            {
                "id": f"{owner}:{row}",
                "scan_provider_index": owner,
                "evidence": "MRI without contrast $399 " + "x" * 1000,
            }
            for owner in range(400)
            for row in range(80)
        ],
    }
    report = {"centers": 400, "findings": len(job["results"]), "updates": 12}
    original = json.dumps
    with tempfile.TemporaryDirectory(prefix="clearprice-benchmark-") as directory:
        for label, incremental in (("full_json", False), ("incremental", True)):
            path = Path(directory) / (label + ".json")
            checkpoints.write_snapshot(path, job)
            _, setup = (
                measure(lambda: checkpoints.write_checkpoint(path, job, set(range(400))))
                if incremental
                else (None, 0)
            )
            serialized = 0

            def counted(value, *args, **kwargs):
                nonlocal serialized
                text = original(value, *args, **kwargs)
                serialized += len(text.encode("utf-8"))
                return text

            def updates():
                for update in range(12):
                    owner = update % 400
                    job["results"][owner * 80]["review"] = str(update)
                    if incremental:
                        checkpoints.write_checkpoint(path, job, {owner})
                    else:
                        checkpoints.write_snapshot(path, job)

            with patch.object(checkpoints.json, "dumps", counted):
                _, seconds = measure(updates)
            restored = checkpoints.load_snapshot(path)
            assert {row["id"]: row for row in restored["results"]} == {
                row["id"]: row for row in job["results"]
            }
            report[label] = {
                "seconds": seconds,
                "initialization_seconds": setup,
                "serialized_bytes": serialized,
            }
    return report


def fetch_benchmark():
    async def scenario(cached):
        cache = ResponseCache()
        requests = 0

        async def fetch(client, url, seed):
            nonlocal requests
            requests += 1
            await asyncio.sleep(0.002)
            return url, "text/html", b"MRI without contrast $399"

        started = time.perf_counter()
        for _ in range(20):
            for route in ("/", "/pricing"):
                url = "https://example.com" + route
                if cached:
                    await cache.fetch(None, url, "https://example.com/", fetch)
                else:
                    await fetch(None, url, "https://example.com/")
            # Each branch still independently verifies its price over the network.
            await fetch(None, "https://example.com/pricing", "https://example.com/")
        return {"requests": requests, "seconds": round(time.perf_counter() - started, 4)}

    return {
        "branches": 20,
        "uncached": asyncio.run(scenario(False)),
        "cached": asyncio.run(scenario(True)),
    }


def browser_benchmark():
    from clearprice.scraping.browser import close_renderers, render_page, render_sync

    raw = b"<html><div id='app'></div><script>setTimeout(()=>{document.getElementById('app').innerText='MRI without contrast $399'},200)</script></html>"
    url = "https://example.com/pricing"

    def cold():
        for _ in range(3):
            _, result, _ = render_sync(url, url, raw)
            assert b"MRI without contrast $399</div>" in result

    async def pooled():
        try:
            for _ in range(3):
                _, result, _ = await render_page(url, url, raw)
                assert b"MRI without contrast $399</div>" in result
        finally:
            await close_renderers()

    _, baseline = measure(cold)
    _, optimized = measure(lambda: asyncio.run(pooled()))
    return {
        "pages": 3,
        "new_browser_per_page_seconds": baseline,
        "reused_browser_seconds": optimized,
    }


def ocr_benchmark():
    from PIL import Image, ImageDraw, ImageFont

    from clearprice.extraction import ocr

    image = Image.new("RGB", (1800, 900), "white")
    font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 48)
    ImageDraw.Draw(image).text((80, 200), "MRI without contrast $399", font=font, fill="black")
    stream = io.BytesIO()
    image.save(stream, format="PDF", resolution=150)
    raw = stream.getvalue()
    ocr._recognize(raw, 1)  # Warm the model equally before both measurements.
    _, baseline = measure(lambda: [ocr._recognize(raw, 1) for _ in range(3)])

    def cached():
        for index in range(3):
            rows, _ = ocr.ocr_page(raw, 1, f"https://example.com/{index}.pdf")
            assert any(row["amount"] == "399" for row in rows)

    _, optimized = measure(cached)
    return {
        "identical_pdf_pages": 3,
        "uncached_recognition_seconds": baseline,
        "cached_with_evidence_seconds": optimized,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--ocr", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = {
        "scope": "Offline fixtures; excludes live provider network latency",
        "checkpoints": checkpoint_benchmark(),
        "shared_fetch": fetch_benchmark(),
    }
    if args.browser:
        report["browser"] = browser_benchmark()
    if args.ocr:
        report["ocr"] = ocr_benchmark()
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
