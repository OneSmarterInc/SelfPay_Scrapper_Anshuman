"""Local, isolated Chromium rendering for public provider pages."""

import asyncio
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial

from clearprice.paths import DATA_DIR

# Dedicated workers prevent the default executor (also used for DNS/PDFs)
# from silently imposing a lower rendering limit on machines with fewer cores.
RENDER_SLOTS = 30
_LOCAL = threading.local()


def render_loop():
    loop = getattr(_LOCAL, "loop", None)
    if loop is None or loop.is_closed():
        loop = _LOCAL.loop = asyncio.new_event_loop()
    return loop


async def launch_browser():
    from playwright.async_api import async_playwright

    runtime = await async_playwright().start()
    try:
        browser = await runtime.chromium.launch(headless=True)
    except BaseException:
        await runtime.stop()
        raise
    return runtime, browser


@contextmanager
def browser_session():
    managed = getattr(_LOCAL, "managed", False)
    browser = getattr(_LOCAL, "browser", None)
    if browser is not None and not browser.is_connected():
        close_thread_browser()
        browser = None
    if browser is None:
        _LOCAL.runtime, browser = render_loop().run_until_complete(launch_browser())
        _LOCAL.browser = browser
    try:
        yield browser
    finally:
        if not managed:
            close_thread_browser()


def close_thread_browser():
    browser, runtime = getattr(_LOCAL, "browser", None), getattr(_LOCAL, "runtime", None)
    loop = getattr(_LOCAL, "loop", None)
    _LOCAL.browser = _LOCAL.runtime = _LOCAL.loop = None
    if loop is None:
        return

    async def close():
        try:
            if browser is not None:
                await browser.close()
        finally:
            if runtime is not None:
                await runtime.stop()
        await loop.shutdown_asyncgens()
        await loop.shutdown_default_executor()

    try:
        loop.run_until_complete(close())
    finally:
        loop.close()


class RenderWorker:
    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="browser-render")
        self.timer = None
        self.generation = 0

    def render(self, url, seed, raw):
        _LOCAL.managed = True
        return render_sync(url, seed, raw)

    def close_if_idle(self, generation):
        if self.generation == generation:
            close_thread_browser()

    def idle(self):
        generation = self.generation
        self.timer = threading.Timer(
            30, lambda: self.executor.submit(self.close_if_idle, generation)
        )
        self.timer.daemon = True
        self.timer.start()


_WORKERS = [RenderWorker() for _ in range(RENDER_SLOTS)]
_AVAILABLE = queue.LifoQueue()
for _worker in _WORKERS:
    _AVAILABLE.put(_worker)


async def close_renderers():
    loop = asyncio.get_running_loop()
    futures = []
    for worker in _WORKERS:
        worker.generation += 1
        if worker.timer:
            worker.timer.cancel()
        futures.append(loop.run_in_executor(worker.executor, close_thread_browser))
    await asyncio.gather(*futures)


BROWSER_DIR = DATA_DIR / "browsers"
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(BROWSER_DIR))


def needs_render(raw, has_prices, priority):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw, "html.parser")
    scripts = [
        tag
        for tag in soup.find_all("script")
        if tag.get("type", "").lower() not in ("application/ld+json", "application/json")
    ]
    if not scripts:
        return False
    if any(soup.find(id=x) is not None for x in ("__next", "root", "app")):
        return True
    for node in soup(["script", "style"]):
        node.decompose()
    return len(soup.get_text(" ", strip=True)) < 180 or (not has_prices and priority <= 3)


async def render_async(browser, url, seed, raw):
    from playwright.async_api import TimeoutError as BrowserTimeout

    from clearprice.scraping.browser_network import BrowserNetwork
    from clearprice.scraping.crawler import AGENT, same_site

    network = BrowserNetwork(url, seed, raw)
    context = None
    try:
        context = await browser.new_context(
            service_workers="block", accept_downloads=False, user_agent=AGENT
        )

        async def block_websocket(ws):
            await ws.close()

        await context.route_web_socket("**/*", block_websocket)
        await context.route("**/*", network.intercept)
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except BrowserTimeout:
            pass
        await network.settle()
        await page.wait_for_timeout(1200)
        for _ in range(3):
            if time.monotonic() > network.deadline:
                break
            await page.evaluate("window.scrollBy(0, window.innerHeight)")
            await page.wait_for_timeout(400)
        await network.settle()
        result = (await page.content()).encode("utf-8")
        if not same_site(page.url, seed):
            raise ValueError("External browser navigation skipped")
        if len(result) > 20 * 1024 * 1024:
            raise ValueError("Rendered document exceeds 20 MB")
        return page.url, result, list(dict.fromkeys(network.warnings))[:5]
    finally:
        try:
            if context is not None:
                await context.close()
        finally:
            await network.close()


def render_sync(url, seed, raw):
    with browser_session() as browser:
        return render_loop().run_until_complete(render_async(browser, url, seed, raw))


async def render_page(url, seed, raw):
    while True:
        try:
            worker = _AVAILABLE.get_nowait()
            break
        except queue.Empty:
            await asyncio.sleep(0.01)
    worker.generation += 1
    if worker.timer:
        worker.timer.cancel()
    future = asyncio.get_running_loop().run_in_executor(
        worker.executor, partial(worker.render, url, seed, raw)
    )
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        await asyncio.gather(future, return_exceptions=True)
        raise
    finally:
        worker.idle()
        _AVAILABLE.put(worker)
