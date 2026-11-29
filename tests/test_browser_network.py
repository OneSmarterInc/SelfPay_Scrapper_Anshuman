import asyncio
from types import SimpleNamespace

import httpx

from clearprice.scraping.browser_network import RESOURCE_SLOTS, BrowserNetwork


class Route:
    def __init__(self, url="https://example.com/app.js", method="GET", kind="script"):
        self.request = SimpleNamespace(url=url, method=method, resource_type=kind)
        self.aborted = False
        self.response = None

    async def abort(self):
        self.aborted = True

    async def fulfill(self, **response):
        self.response = response


async def public_dns(*args, **kwargs):
    return [(2, 1, 6, "", ("93.184.216.34", 0))]


def test_resources_overlap_with_bounded_concurrency(monkeypatch):
    async def scenario():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", public_dns)
        network = BrowserNetwork("https://example.com/", "https://example.com/", b"page")
        await network.client.aclose()
        active = peak = 0
        full = asyncio.Event()

        async def respond(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == RESOURCE_SLOTS:
                full.set()
            await asyncio.wait_for(full.wait(), 2)
            await asyncio.sleep(0.01)
            active -= 1
            return httpx.Response(
                200, content=b"const price=399;", headers={"content-type": "text/javascript"}
            )

        network.client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
        routes = [Route(f"https://example.com/{i}.js") for i in range(12)]
        try:
            await asyncio.gather(*(network.intercept(route) for route in routes))
            assert peak == RESOURCE_SLOTS
            assert all(route.response and not route.aborted for route in routes)
        finally:
            await network.close()

    asyncio.run(scenario())


def test_private_redirect_is_validated_before_second_request(monkeypatch):
    async def scenario():
        calls = []

        async def dns(host, *args, **kwargs):
            return [
                (2, 1, 6, "", ("127.0.0.1" if host == "private.example" else "93.184.216.34", 0))
            ]

        async def respond(request):
            calls.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://private.example/secret"})

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
        network = BrowserNetwork("https://example.com/", "https://example.com/", b"page")
        await network.client.aclose()
        network.client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
        route = Route()
        try:
            await network.intercept(route)
            assert calls == ["https://example.com/app.js"]
            assert route.aborted and any("private" in warning for warning in network.warnings)
        finally:
            await network.close()

    asyncio.run(scenario())


def test_form_posts_and_external_frames_never_reach_network():
    async def scenario():
        network = BrowserNetwork("https://example.com/", "https://example.com/", b"page")
        routes = [Route(method="POST"), Route("https://other.example/", kind="document")]
        try:
            await asyncio.gather(*(network.intercept(route) for route in routes))
            assert all(route.aborted and route.response is None for route in routes)
        finally:
            await network.close()

    asyncio.run(scenario())


def test_aggregate_byte_budget_is_shared_by_concurrent_resources(monkeypatch):
    import clearprice.scraping.browser_network as module

    async def scenario():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", public_dns)
        monkeypatch.setattr(module, "MAX_RESOURCE_BYTES", 10)
        monkeypatch.setattr(module, "MAX_TOTAL_BYTES", 12)
        network = BrowserNetwork("https://example.com/", "https://example.com/", b"page")
        await network.client.aclose()
        network.client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"12345678")),
            trust_env=False,
        )
        routes = [Route(), Route("https://example.com/other.js")]
        try:
            await asyncio.gather(*(network.intercept(route) for route in routes))
            assert sum(route.aborted for route in routes) == 1
            assert sum(route.response is not None for route in routes) == 1
            assert network.transferred == 16
        finally:
            await network.close()

    asyncio.run(scenario())


def test_settle_waits_for_queued_resource_and_close_cancels_it():
    async def scenario():
        network = BrowserNetwork("https://example.com/", "https://example.com/", b"page")
        released = asyncio.Event()
        pending = asyncio.create_task(released.wait())
        network.tasks.add(pending)
        pending.add_done_callback(network.tasks.discard)
        settle = asyncio.create_task(network.settle())
        await asyncio.sleep(0)
        assert not settle.done()
        await network.close()
        await settle
        assert pending.cancelled() and not network.tasks

    asyncio.run(scenario())


def test_request_budget_aborts_before_dns_or_http():
    async def scenario():
        network = BrowserNetwork("https://example.com/", "https://example.com/", b"page")
        network.requests = 200
        route = Route()
        try:
            await network.intercept(route)
            assert route.aborted and route.response is None
            assert any("budget" in warning for warning in network.warnings)
        finally:
            await network.close()

    asyncio.run(scenario())


def test_single_oversized_resource_is_rejected(monkeypatch):
    import clearprice.scraping.browser_network as module

    async def scenario():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", public_dns)
        monkeypatch.setattr(module, "MAX_RESOURCE_BYTES", 10)
        network = BrowserNetwork("https://example.com/", "https://example.com/", b"page")
        await network.client.aclose()
        network.client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"12345678901")),
            trust_env=False,
        )
        route = Route()
        try:
            await network.intercept(route)
            assert route.aborted and route.response is None
            assert any("limit" in warning for warning in network.warnings)
        finally:
            await network.close()

    asyncio.run(scenario())
