"""A bounded recovery allowance independent of the new-page crawl budget."""

import heapq

RETRY_PRIORITY = 5
MAX_RECOVERY_SOURCES = 3


def take_route(queue, allow_new_pages):
    if allow_new_pages:
        return heapq.heappop(queue)
    candidates = [(item, index) for index, item in enumerate(queue) if item[0] == RETRY_PRIORITY]
    if not candidates:
        return None
    _, index = min(candidates)
    item = queue.pop(index)
    heapq.heapify(queue)
    return item


def can_defer(url, recovery):
    return url not in recovery and len(recovery) < MAX_RECOVERY_SOURCES


def can_attempt(url, recovery):
    attempted = sum(item.get("attempts", 0) for item in recovery.values())
    return attempted < MAX_RECOVERY_SOURCES and recovery.get(url, {}).get("attempts", 0) == 0


def summary(recovery):
    return {
        "attempts": sum(item.get("attempts", 0) for item in recovery.values()),
        "recovered": sum(item.get("state") == "recovered" for item in recovery.values()),
        "unresolved_urls": [
            url for url, item in recovery.items() if item.get("state") != "recovered"
        ],
        "limit": MAX_RECOVERY_SOURCES,
    }
