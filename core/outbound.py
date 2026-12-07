"""Count bytes this process downloads.

Render bills these as service-initiated bandwidth. The counter is the wire
size, before gzip is unpacked.
"""

from __future__ import annotations

import gzip
import json
import threading
import urllib.request
from typing import Any
from urllib.parse import urlparse

_LOCK = threading.Lock()
_HITS: dict[tuple[str, str], list[int]] = {}


def note(url: str, nbytes: int) -> None:
    parsed = urlparse(url)
    host = parsed.netloc or "unknown"
    path = parsed.path or "/"
    with _LOCK:
        row = _HITS.setdefault((host, path), [0, 0])
        row[0] += 1
        row[1] += max(0, int(nbytes))


def reset() -> None:
    with _LOCK:
        _HITS.clear()


def report() -> dict[str, Any]:
    with _LOCK:
        items = [((host, path), list(row)) for (host, path), row in _HITS.items()]
    by_host: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    total_count = 0
    for (host, path), (count, nbytes) in items:
        total_bytes += nbytes
        total_count += count
        bucket = by_host.setdefault(host, {"host": host, "bytes": 0, "count": 0, "paths": []})
        bucket["bytes"] += nbytes
        bucket["count"] += count
        bucket["paths"].append({"path": path, "bytes": nbytes, "count": count})
    hosts = sorted(by_host.values(), key=lambda row: row["bytes"], reverse=True)
    for host in hosts:
        host["paths"] = sorted(host["paths"], key=lambda row: row["bytes"], reverse=True)[:6]
    return {"total_bytes": total_bytes, "total_count": total_count, "hosts": hosts[:12]}


def conditional_request(url: str, etag: str | None = None) -> urllib.request.Request:
    """A GET that can send If-None-Match. An unchanged file then comes back empty."""
    headers = {
        "User-Agent": "trading-system",
        "Accept": "text/yaml, text/plain, */*",
    }
    if etag:
        headers["If-None-Match"] = etag
    return urllib.request.Request(url, headers=headers)


def conditional_get(url: str, etag: str | None = None, timeout: float = 12.0) -> dict[str, Any]:
    """Download a URL, or record a 304 as zero body bytes."""
    import urllib.error

    request = conditional_request(url, etag)
    if not request.has_header("Accept-encoding"):
        request.add_header("Accept-Encoding", "gzip")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            note(response.geturl() or url, len(raw))
            if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
                raw = gzip.decompress(raw)
            return {"status": int(getattr(response, "status", 200)), "body": raw, "etag": response.headers.get("ETag")}
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            note(getattr(exc, "url", None) or url, 0)
            header = exc.headers.get("ETag") if exc.headers else None
            return {"status": 304, "body": b"", "etag": header or etag}
        raise


def read_http(request: urllib.request.Request, timeout: float) -> bytes:
    """Download one response. Asks for gzip and counts the bytes on the wire."""
    if not request.has_header("Accept-encoding"):
        request.add_header("Accept-Encoding", "gzip")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        note(response.geturl() or request.full_url, len(raw))
        if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return raw


def post_json(url: str, body: dict, timeout: float = 8.0) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "trading-system",
        },
    )
    return json.loads(read_http(request, timeout).decode() or "null")
