import asyncio
import json
import time
from collections import Counter

import httpx
import pytest
from test_parallel_crawler import job_for

import clearprice.scraping.browser as browser
import clearprice.scraping.crawler as crawler
from clearprice.scraping.cache import ACTIVE_CACHE, ResponseCache
from clearprice.scraping.retry_frontier import MAX_RECOVERY_SOURCES

ORIGIN = "https://example.com"
PRICE = b"<html><h1>Self-pay cash USD</h1><p>MRI without contrast $399</p></html>"


def scenario(monkeypatch, cap=3, targets=("z-mri",), failure=None):
    job = job_for(["example.com"])
    job.pop("concurrency")
    job["hospitals"][0]["url"] = ORIGIN + "/"
    job["max_pages"] = cap
    calls = []
    counts = Counter()

    async def once(client, url, seed):
        calls.append((url, crawler.FETCH_MODE.get()))
        counts[url] += 1
        if url.endswith("robots.txt"):
            return url, "text/plain", b"User-agent: *\nAllow: /\nCrawl-delay: 2"
        if url.endswith("sitemap.xml"):
            return url, "text/xml", b"<urlset/>"
        if url.endswith("cms-hpt.txt"):
            return url, "text/plain", b""
        if any(url.endswith("/" + target) for target in targets):
            if failure is not None:
                failure(url, counts[url])
            elif counts[url] == 1:
                raise httpx.ReadError("temporary disconnect")
            return url, "text/html", PRICE
        links = '<a href="/contact">Contact</a>' + "".join(
            f'<a href="/{t}">{t}</a>' for t in targets
        )
        return url, "text/html", ("<html>" + links + "</html>").encode()

    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(crawler, "_fetch_once", once)
    monkeypatch.setattr(crawler.asyncio, "sleep", sleep)
    monkeypatch.setattr(browser, "needs_render", lambda *args: False)
    return job, calls, counts, delays


def test_recovery_after_last_page_slot_is_fresh_and_independently_verified(monkeypatch):
    job, calls, counts, delays = scenario(monkeypatch)
    checkpoints = []
    cache = ResponseCache()
    target = ORIGIN + "/z-mri"

    def save(current):
        checkpoints.append(json.loads(json.dumps(current)))
        if any(p["status"] == "deferred" for p in current["pages"]):
            # Another worker could have filled the scan cache while this route failed.
            stale = PRICE.replace(b"399", b"999")
            cache.entries[cache.key(target, ORIGIN)] = (
                time.monotonic(),
                "2000-01-01T00:00:00+00:00",
                (target, "text/html", stale),
            )
            cache.bytes = len(stale)

    async def run():
        token = ACTIVE_CACHE.set(cache)
        try:
            await crawler.crawl(job, save)
        finally:
            ACTIVE_CACHE.reset(token)

    asyncio.run(run())
    assert counts[target] == 3  # initial failure, fresh recovery, independent verification
    assert [mode for url, mode in calls if url == target] == ["fast", "slow", "normal"]
    assert counts[ORIGIN + "/contact"] == 0  # no extra normal routes after the cap
    assert max(j["checkpoint"]["attempted"] for j in checkpoints) == 3
    assert job["hospitals"][0]["retry_summary"] == {
        "attempts": 1,
        "recovered": 1,
        "unresolved_urls": [],
        "limit": MAX_RECOVERY_SOURCES,
    }
    assert any(page["status"] == "recovered" for page in job["pages"])
    assert job["results"]
    assert {r["amount"] for r in job["results"]} == {"399"}
    recovered = next(p for p in job["pages"] if p.get("recovery_attempt"))
    assert not recovered["retrieved_at"].startswith("2000-")
    assert all(r["verification_status"] == "repeated source match" for r in job["results"])
    assert delays and min(delays) >= 2  # robots crawl delay retained


def test_failed_first_page_recovers_at_cap_one_without_crawling_new_links(monkeypatch):
    job, _, counts, _ = scenario(monkeypatch, cap=1, targets=("",))
    asyncio.run(crawler.crawl(job, lambda _: None))
    assert counts[ORIGIN + "/"] == 3
    assert counts[ORIGIN + "/cms-hpt.txt"] == counts[ORIGIN + "/contact"] == 0
    assert job["results"] and job["hospitals"][0]["retry_summary"]["recovered"] == 1


def test_capped_recovery_survives_json_pause_resume(monkeypatch):
    job, _, counts, _ = scenario(monkeypatch)

    def pause(j):
        if any(p["status"] == "deferred" for p in j["pages"]):
            j["pause_requested"] = True

    asyncio.run(crawler.crawl(job, pause))
    assert job["status"] == "paused"
    cp = job["checkpoint"]
    assert cp["attempted"] == 3
    assert cp["recovery"][ORIGIN + "/z-mri"]["attempts"] == 0
    restored = json.loads(json.dumps(job))
    restored["pause_requested"] = False
    asyncio.run(crawler.crawl(restored, lambda _: None))
    assert restored["status"] == "completed" and restored["results"]
    assert counts[ORIGIN + "/z-mri"] == 3
    assert restored["hospitals"][0]["retry_summary"]["recovered"] == 1


def test_persistent_errors_have_a_provider_limit_and_no_retry_loop(monkeypatch):
    def failure(url, count):
        raise httpx.ReadError("still down")

    targets = tuple(f"z-mri-{i}" for i in range(5))
    job, _, counts, _ = scenario(monkeypatch, cap=7, targets=targets, failure=failure)
    asyncio.run(crawler.crawl(job, lambda _: None))
    summary = job["hospitals"][0]["retry_summary"]
    assert job["status"] == "completed" and not job["results"]
    assert summary["attempts"] == MAX_RECOVERY_SOURCES == 3
    assert summary["recovered"] == 0 and len(summary["unresolved_urls"]) == 3
    assert sorted(counts[ORIGIN + "/" + t] for t in targets) == [1, 1, 2, 2, 2]
    assert job["hospitals"][0]["incomplete_sources"] == 5
    assert job["hospitals"][0]["coverage_status"] == "incomplete"


@pytest.mark.parametrize(
    "status,retry_after,recovered",
    [(404, "", False), (403, "", False), (429, "4", True), (503, "120", False)],
)
def test_status_recovery_respects_retry_after(monkeypatch, status, retry_after, recovered):
    def failure(url, count):
        if count == 1:
            response = httpx.Response(
                status, headers={"Retry-After": retry_after}, request=httpx.Request("GET", url)
            )
            raise httpx.HTTPStatusError("unavailable", request=response.request, response=response)

    job, _, counts, delays = scenario(monkeypatch, failure=failure)
    asyncio.run(crawler.crawl(job, lambda _: None))
    assert counts[ORIGIN + "/z-mri"] == (3 if recovered else 1)
    assert bool(job["results"]) == recovered
    if recovered:
        assert max(delays) >= 3.9


def test_checkpoint_recovery_counter_is_copied_and_not_reset(monkeypatch):
    job, _, counts, _ = scenario(monkeypatch, cap=4, targets=("z-mri-1", "z-mri-2"))

    def pause(j):
        if any(
            p.get("recovery_attempt") and p["status"] in ("read", "partial") for p in j["pages"]
        ):
            j["pause_requested"] = True

    asyncio.run(crawler.crawl(job, pause))
    assert job["status"] == "paused"
    assert sum(r["attempts"] for r in job["checkpoint"]["recovery"].values()) == 1
    restored = json.loads(json.dumps(job))
    restored["pause_requested"] = False
    asyncio.run(crawler.crawl(restored, lambda _: None))
    assert restored["hospitals"][0]["retry_summary"]["attempts"] == 2
    assert restored["hospitals"][0]["retry_summary"]["recovered"] == 2
    assert counts[ORIGIN + "/z-mri-1"] == counts[ORIGIN + "/z-mri-2"] == 3
