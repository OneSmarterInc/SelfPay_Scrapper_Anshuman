"""Bounded concurrent forwarding for isolated browser contexts."""

import asyncio
import ipaddress
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx

RESOURCE_SLOTS = 8
MAX_RESOURCE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024


class BrowserNetwork:
    def __init__(self, url, seed, raw):
        self.url, self.seed, self.raw = url, seed, raw
        self.deadline = time.monotonic() + 40
        self.transferred = self.requests = 0
        self.warnings = []
        self.slots = asyncio.Semaphore(RESOURCE_SLOTS)
        self.tasks = set()
        self.client = httpx.AsyncClient(
            timeout=10,
            trust_env=False,
            limits=httpx.Limits(
                max_connections=RESOURCE_SLOTS, max_keepalive_connections=RESOURCE_SLOTS
            ),
        )

    async def close(self):
        pending = list(self.tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.client.aclose()

    async def settle(self):
        # Wait for queued resources as well as active HTTP requests. An idle
        # timeout must not discard a slow script that can still supply prices.
        while self.tasks:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                return
            _, pending = await asyncio.wait(tuple(self.tasks), timeout=remaining)
            if pending:
                return
            await asyncio.sleep(0)

    async def intercept(self, route):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            await self._intercept(route)
        finally:
            self.tasks.discard(task)

    async def _intercept(self, route):
        from clearprice.scraping.crawler import AGENT, canonical, same_site

        request = route.request
        self.requests += 1
        try:
            async with asyncio.timeout(max(0, self.deadline - time.monotonic())):
                if self.requests > 200:
                    raise ValueError("Rendering resource budget reached")
                if request.resource_type in ("image", "media", "font") or request.method not in (
                    "GET",
                    "HEAD",
                ):
                    return await route.abort()
                target = request.url
                if request.resource_type == "document" and not same_site(target, self.seed):
                    return await route.abort()
                if target == self.url and request.resource_type == "document":
                    return await route.fulfill(status=200, content_type="text/html", body=self.raw)
                async with self.slots:
                    for _ in range(6):
                        target = canonical(target)
                        addresses = await asyncio.get_running_loop().getaddrinfo(
                            urlsplit(target).hostname, None, family=0, type=socket.SOCK_STREAM
                        )
                        if not addresses or any(
                            not ipaddress.ip_address(item[4][0]).is_global for item in addresses
                        ):
                            raise ValueError("Local/private browser resource blocked")
                        async with self.client.stream(
                            "GET", target, headers={"User-Agent": AGENT}
                        ) as response:
                            if response.is_redirect:
                                target = urljoin(target, response.headers["location"])
                                if request.resource_type == "document" and not same_site(
                                    target, self.seed
                                ):
                                    raise ValueError("External frame redirect blocked")
                                continue
                            response.raise_for_status()
                            body = bytearray()
                            async for chunk in response.aiter_bytes():
                                body.extend(chunk)
                                self.transferred += len(chunk)
                                if (
                                    len(body) > MAX_RESOURCE_BYTES
                                    or self.transferred > MAX_TOTAL_BYTES
                                ):
                                    raise ValueError("Rendering resource limit reached")
                            headers = {
                                k: v
                                for k, v in response.headers.items()
                                if k.lower()
                                not in ("content-encoding", "content-length", "transfer-encoding")
                            }
                            return await route.fulfill(
                                status=response.status_code, body=bytes(body), headers=headers
                            )
                    raise ValueError("Too many resource redirects")
        except Exception as exc:
            self.warnings.append(str(exc) or type(exc).__name__)
            try:
                await route.abort()
            except Exception:
                pass  # Context closure can race an outstanding network handler.
