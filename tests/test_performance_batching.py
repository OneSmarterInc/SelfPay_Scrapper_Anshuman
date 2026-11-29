import asyncio
import copy
import json

from test_parallel_crawler import job_for

from clearprice.scraping.parallel import run


def test_thirty_centers_coalesce_saves_and_keep_all_results():
    job = job_for([f"{i}.example" for i in range(30)])
    job["concurrency"] = 30
    writes = []
    active = 0
    peak = 0

    async def serial(child, save, limits):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        child["status"] = "running"
        for i in range(10):
            child["results"].append({"id": child["id"] + str(i)})
            save(child)
            await asyncio.sleep(0)
        child["status"] = "completed"
        save(child)
        active -= 1

    asyncio.run(run(job, lambda j: writes.append(json.loads(json.dumps(j))), serial))
    assert peak == 30
    assert len(job["results"]) == 300
    assert len(writes) <= 32  # one initial save, completion saves, one final save
    assert writes[-1]["status"] == "completed"
    assert len(writes[-1]["results"]) == 300


def test_pause_flushes_dirty_findings_and_checkpoint():
    job = job_for([f"{i}.example" for i in range(30)])
    job["concurrency"] = 30
    writes = []

    async def serial(child, save, limits):
        child["status"] = "running"
        child["results"].append({"id": child["id"]})
        child["checkpoint"] = {"queue": ["next"], "lengths": {"results": 1}}
        save(child)
        await asyncio.sleep(0.01)
        job["pause_requested"] = True
        child["status"] = "paused"
        save(child)

    asyncio.run(run(job, lambda j: writes.append(copy.deepcopy(j)), serial))
    restored = json.loads(json.dumps(writes[-1]))
    assert restored["status"] == "paused"
    assert len(restored["results"]) == 30
    assert len(restored["checkpoint"]["workers"]) == 30
    assert all(
        c["checkpoint"]["queue"] == ["next"] for c in restored["checkpoint"]["workers"].values()
    )


def test_browser_slots_thirty_pdf_one():
    job = job_for(["a.example"])

    async def serial(child, save, limits):
        assert limits["browser"]._value == 30
        assert limits["pdf"]._value == 1
        child["status"] = "completed"
        save(child)

    asyncio.run(run(job, lambda j: None, serial))


def test_thirty_centers_share_thirty_browser_slots():
    from clearprice.scraping.crawler import limited

    async def scenario():
        job = job_for([f"{i}.example" for i in range(30)])
        job["concurrency"] = 30
        active = 0
        peak = 0
        finished = 0
        full = asyncio.Event()

        async def render():
            nonlocal active, peak, finished
            active += 1
            peak = max(peak, active)
            if active == 30:
                full.set()
            await asyncio.wait_for(full.wait(), 3)
            await asyncio.sleep(0.01)
            active -= 1
            finished += 1

        async def serial(child, save, limits):
            child["status"] = "running"
            await limited(limits["browser"], render)
            child["status"] = "completed"
            save(child)

        await run(job, lambda j: None, serial)
        assert peak == 30
        assert finished == 30
        assert job["completed_centers"] == 30

    asyncio.run(scenario())


def test_thirty_real_render_workers_overlap_with_small_default_executor(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import clearprice.scraping.browser as browser_render

    barrier = threading.Barrier(30, timeout=10)
    lock = threading.Lock()
    active = 0
    peak = 0

    def fake_render(url, seed, raw):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        barrier.wait()
        with lock:
            active -= 1
        return url, raw, []

    monkeypatch.setattr(browser_render, "render_sync", fake_render)

    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
        rows = await asyncio.gather(
            *(browser_render.render_page(str(i), "seed", b"page") for i in range(30))
        )
        assert len(rows) == 30

    asyncio.run(scenario())
    assert peak == 30
