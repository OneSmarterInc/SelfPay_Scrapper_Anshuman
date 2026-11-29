"""Bounded raw-response reuse within a scan; verification always fetches afresh."""

import asyncio
import time
from collections import OrderedDict
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.parse import urlsplit

ACTIVE_CACHE = ContextVar("scan_response_cache", default=None)


class ResponseCache:
    def __init__(self, max_bytes=64 * 1024 * 1024, max_entries=1024, ttl=900):
        self.max_bytes, self.max_entries, self.ttl = max_bytes, max_entries, ttl
        self.entries = OrderedDict()
        self.bytes = self.hits = 0
        self.locks = {}

    def key(self, url, seed):
        return ((urlsplit(seed).hostname or "").removeprefix("www."), url)

    def get(self, key):
        item = self.entries.get(key)
        if item and time.monotonic() - item[0] < self.ttl:
            self.entries.move_to_end(key)
            return item
        if item:
            self.bytes -= len(self.entries.pop(key)[2][2])
        return None

    async def fetch(self, client, url, seed, operation):
        key = self.key(url, seed)
        lease = self.locks.setdefault(key, [asyncio.Lock(), 0])
        lock = lease[0]
        lease[1] += 1
        try:
            async with lock:
                item = self.get(key)
                if item:
                    self.hits += 1
                    return item[2]
                result = await operation(client, url, seed)
                size = len(result[2])
                if size <= self.max_bytes:
                    while self.entries and (
                        self.bytes + size > self.max_bytes or len(self.entries) >= self.max_entries
                    ):
                        _, old = self.entries.popitem(last=False)
                        self.bytes -= len(old[2][2])
                    self.entries[key] = (
                        time.monotonic(),
                        datetime.now(timezone.utc).isoformat(),
                        result,
                    )
                    self.bytes += size
                return result
        finally:
            lease[1] -= 1
            if lease[1] == 0:
                self.locks.pop(key, None)


async def shared_fetch(client, url, seed):
    from clearprice.scraping.crawler import canonical, fetch

    cache = ACTIVE_CACHE.get()
    return (
        await cache.fetch(client, canonical(url), seed, fetch)
        if cache
        else await fetch(client, url, seed)
    )
