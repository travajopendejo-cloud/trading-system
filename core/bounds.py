"""Small caps for lists that would otherwise grow for the life of the process."""

from __future__ import annotations


def rss_mb() -> float | None:
    """Current resident memory in megabytes. None when the OS does not say."""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except OSError:
        return None
    return None


def remember(seen: set[str], order: list[str], key: str, limit: int) -> bool:
    """Add a key once. Drop the oldest keys when the cap is passed. True if it was new."""
    if not key or key in seen:
        return False
    seen.add(key)
    order.append(key)
    while len(order) > limit:
        seen.discard(order.pop(0))
    return True


def cap_tail(items: list, limit: int) -> list:
    if limit <= 0 or len(items) <= limit:
        return items
    return items[-limit:]


def trim_oldest(mapping: dict, limit: int, older) -> None:
    """Drop the oldest entries until mapping is within limit. older(key) sorts ascending."""
    extra = len(mapping) - limit
    if extra <= 0:
        return
    for key in sorted(mapping, key=older)[:extra]:
        mapping.pop(key, None)
