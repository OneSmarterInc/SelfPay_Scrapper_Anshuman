import asyncio
import copy
import json
from contextlib import contextmanager

import pytest

from clearprice.scraping.cache import ACTIVE_CACHE, ResponseCache, shared_fetch
from clearprice.storage.checkpoints import load_snapshot, sidecar, write_checkpoint, write_snapshot


def fixture_job():
    return {
        "id": "test",
        "status": "running",
        "hospitals": [{"name": "A"}, {"name": "B"}],
        "warnings": [],
        "results": [{"id": "old", "scan_provider_index": 0}],
        "pages": [],
        "contacts": [],
        "entities": [],
        "checkpoint": {
            "version": 2,
            "workers": {"1": {"checkpoint": {"queue": ["next"]}}},
            "pending_indices": [],
            "completed_indices": [0],
        },
    }


def test_incremental_checkpoint_recovers_changed_deleted_and_untouched_rows(tmp_path):
    path = tmp_path / "scan.json"
    job = fixture_job()
    write_checkpoint(path, job, {0, 1})
    base_bytes = path.read_bytes()
    job["results"].append({"id": "new", "scan_provider_index": 1})
    job["checkpoint"]["workers"]["1"]["checkpoint"]["queue"] = ["later"]
    write_checkpoint(path, job, {1})
    assert path.read_bytes() == base_bytes
    assert load_snapshot(path) == job
    job["results"] = [row for row in job["results"] if row["scan_provider_index"] != 1]
    del job["checkpoint"]["workers"]["1"]
    job["checkpoint"]["completed_indices"].append(1)
    write_checkpoint(path, job, {1})
    assert load_snapshot(path) == job


def test_compaction_invalidates_stale_journal_and_preserves_review(tmp_path):
    path = tmp_path / "scan.json"
    job = fixture_job()
    write_checkpoint(path, job, {0, 1})
    stale = sidecar(path).read_bytes()
    job["results"][0]["review"] = "approved"
    job["status"] = "paused"
    write_snapshot(path, job)
    sidecar(path).write_bytes(stale)  # crash after JSON replace, before journal removal
    assert load_snapshot(path) == job
    job["status"] = "running"
    write_checkpoint(path, job, set())
    assert load_snapshot(path) == job


def test_checkpoint_failure_rolls_back_previous_frontier(tmp_path, monkeypatch):
    path = tmp_path / "scan.json"
    job = fixture_job()
    write_checkpoint(path, job, {0, 1})
    original = copy.deepcopy(job)
    job["checkpoint"]["workers"]["1"]["checkpoint"]["queue"] = ["changed"]
    job["results"].append({"scan_provider_index": 1, "bad": object()})
    with pytest.raises(TypeError):
        write_checkpoint(path, job, {1})
    assert load_snapshot(path) == original


def test_shared_fetch_deduplicates_but_verification_is_independent(monkeypatch):
    import clearprice.scraping.crawler as crawler

    calls = []

    async def fetch(client, url, seed):
        calls.append(url)
        await asyncio.sleep(0)
        return url, "text/html", str(len(calls)).encode()

    monkeypatch.setattr(crawler, "fetch", fetch)

    async def scenario():
        token = ACTIVE_CACHE.set(ResponseCache())
        try:
            first, second = await asyncio.gather(
                *(
                    shared_fetch(None, "https://example.com/pricing", "https://example.com/")
                    for _ in range(2)
                )
            )
            assert first == second
            verified = await crawler.fetch(None, first[0], "https://example.com/")
            assert verified[2] != first[2]
            assert len(calls) == 2
        finally:
            ACTIVE_CACHE.reset(token)

    asyncio.run(scenario())


def test_cache_is_bounded_and_never_caches_failures():
    cache = ResponseCache(max_bytes=4, max_entries=2)
    calls = 0

    async def operation(client, url, seed):
        nonlocal calls
        calls += 1
        if url == "fail":
            raise ValueError("failed")
        return url, "text/plain", b"abc"

    async def scenario():
        for url in ("a", "b", "a"):
            await cache.fetch(None, url, "https://example.com", operation)
        for _ in range(2):
            with pytest.raises(ValueError):
                await cache.fetch(None, "fail", "https://example.com", operation)
        assert cache.bytes == 3 and len(cache.entries) == 1 and calls == 5
        assert not cache.locks

    asyncio.run(scenario())


def test_ocr_cache_reconstructs_source_specific_review_evidence(monkeypatch):
    import clearprice.extraction.ocr as ocr

    calls = []

    def recognize(raw, number):
        calls.append((raw, number))
        return ((((0, 0), (500, 0), (500, 20), (0, 20)), "MRI without contrast $399", 0.99),)

    monkeypatch.setattr(ocr, "_recognize", recognize)
    monkeypatch.setattr(ocr, "_cache", ocr.OrderedDict())
    monkeypatch.setattr(ocr, "_cache_bytes", 0)
    first, _ = ocr.ocr_page(b"pdf-content", 1, "https://a.example/prices.pdf")
    second, _ = ocr.ocr_page(b"pdf-content", 1, "https://b.example/prices.pdf")
    assert len(calls) == 1
    assert first and second and second[0]["source_url"] == "https://b.example/prices.pdf"
    assert first[0]["id"] != second[0]["id"]
    first[0]["extraction_issues"].clear()
    assert second[0]["extraction_issues"] and second[0]["confidence"] == "needs review"
    ocr.ocr_page(b"changed-pdf", 1, "https://b.example/prices.pdf")
    assert len(calls) == 2


def test_real_browser_reuses_process_with_isolated_contexts(monkeypatch):
    import clearprice.scraping.browser as browser

    sessions = []
    original = browser.browser_session

    @contextmanager
    def record_session():
        with original() as instance:
            sessions.append(id(instance))
            yield instance

    monkeypatch.setattr(browser, "browser_session", record_session)

    async def scenario():
        try:
            await browser.render_page(
                "https://example.com/",
                "https://example.com/",
                b"<html><script>localStorage.setItem('secret','leak')</script></html>",
            )
            _, raw, _ = await browser.render_page(
                "https://example.com/",
                "https://example.com/",
                b"<html><script>document.body.innerText=localStorage.getItem('secret')||'clean'</script></html>",
            )
            assert b"leak" not in raw and b"clean" in raw
            assert sessions[0] == sessions[1]
        finally:
            await browser.close_renderers()

    asyncio.run(scenario())


def test_page_deadlines_preserve_document_download_budget(monkeypatch):
    import clearprice.scraping.crawler as crawler

    deadlines = []

    async def once(*args):
        return "url", "type", b"ok"

    async def wait(awaitable, timeout):
        deadlines.append(timeout)
        return await awaitable

    monkeypatch.setattr(crawler, "_fetch_once", once)
    monkeypatch.setattr(crawler.asyncio, "wait_for", wait)

    async def scenario():
        for mode, url in (("fast", "pricing"), ("slow", "pricing"), ("fast", "prices.pdf")):
            token = crawler.FETCH_MODE.set(mode)
            try:
                await crawler.fetch(None, "https://example.com/" + url, "https://example.com/")
            finally:
                crawler.FETCH_MODE.reset(token)

    asyncio.run(scenario())
    assert deadlines == [20, 180, 180]


def test_slow_retry_runs_after_normal_routes_and_survives_pause(monkeypatch):
    from test_parallel_crawler import job_for

    import clearprice.scraping.crawler as crawler

    job = job_for(["example.com"])
    calls = []
    saved = []
    failed = False

    async def fetch(client, url, seed):
        nonlocal failed
        calls.append((url, crawler.FETCH_MODE.get()))
        if url.endswith("robots.txt"):
            return url, "text/plain", b"User-agent: *\nAllow: /"
        if url.endswith("sitemap.xml"):
            return url, "text/xml", b"<urlset/>"
        if url.endswith("cms-hpt.txt"):
            return url, "text/plain", b""
        if url.endswith("/pricing") and not failed:
            failed = True
            raise asyncio.TimeoutError()
        if url.endswith("/pricing"):
            return (
                url,
                "text/html",
                b"<html><h1>Self-pay cash USD</h1><p>MRI without contrast $399</p></html>",
            )
        return (
            url,
            "text/html",
            b'<html><a href="/pricing">Prices</a><a href="/contact">Contact</a></html>',
        )

    async def sleep(_):
        pass

    def save(current):
        if any(page.get("status") == "deferred" for page in current.get("pages", [])):
            current["pause_requested"] = True
        saved.append(copy.deepcopy(current))

    monkeypatch.setattr(crawler, "fetch", fetch)
    monkeypatch.setattr(crawler.asyncio, "sleep", sleep)
    # Exercise the serial frontier directly so the pause occurs exactly at the retry.
    job.pop("concurrency", None)
    asyncio.run(crawler.crawl(job, save))
    assert job["status"] == "paused"
    assert any(item[0] == 5 for item in job["checkpoint"]["queue"])
    restored = json.loads(json.dumps(job))
    restored["pause_requested"] = False
    asyncio.run(crawler.crawl(restored, lambda _: None))
    urls = [url for url, _ in calls]
    first = urls.index("https://example.com/pricing")
    second = urls.index("https://example.com/pricing", first + 1)
    assert urls.index("https://example.com/contact") < second
    assert calls[second][1] == "slow"
    assert restored["status"] == "completed" and restored["results"]
    assert all(row["verification_status"] == "repeated source match" for row in restored["results"])


def test_retry_after_too_long_is_not_accelerated():
    import httpx

    from clearprice.scraping.crawler import transient_error

    response = httpx.Response(
        429, headers={"Retry-After": "120"}, request=httpx.Request("GET", "https://example.com")
    )
    assert not transient_error(
        httpx.HTTPStatusError("rate limit", request=response.request, response=response)
    )


def test_revision_tracks_incremental_changes_and_partial_initialization(tmp_path):
    import sqlite3

    from clearprice.storage.checkpoints import revision

    path = tmp_path / "scan.json"
    job = fixture_job()
    write_snapshot(path, job)
    initial = revision(path)
    # A newly created journal without committed tables must not hide the JSON.
    sqlite3.connect(sidecar(path)).close()
    assert load_snapshot(path) == job
    write_checkpoint(path, job, {0, 1})
    assert revision(path) != initial
