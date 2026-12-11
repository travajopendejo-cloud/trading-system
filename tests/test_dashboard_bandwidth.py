"""The status page should stay small, and a HEAD health check should answer."""

from __future__ import annotations

import gzip
import json
import time
import urllib.error
import urllib.request

from core.dashboard import STATUS_LOG_LIMIT, DashboardServer


def _open(url, headers=None, method=None):
    request = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def test_status_sends_recent_fills_and_full_history_is_separate():
    calls = {"status": 0, "trades": 0}

    def status():
        calls["status"] += 1
        return {"equity": 10507.45, "trade_log": [{"n": index} for index in range(40)]}

    def trades():
        calls["trades"] += 1
        return {"trades": [{"n": index} for index in range(40)]}

    server = DashboardServer(host="127.0.0.1", port=18793, get_status=status, get_trades=trades)
    server.start()
    try:
        body = None
        for _ in range(20):
            try:
                code, _headers, raw = _open("http://127.0.0.1:18793/api/status")
                if code == 200:
                    body = json.loads(raw.decode())
                    break
            except Exception:
                time.sleep(0.05)
        assert body is not None
        assert len(body["trade_log"]) == STATUS_LOG_LIMIT
        assert body["trade_log"][0]["n"] == 0
        assert calls["trades"] == 0
        code, _headers, raw = _open("http://127.0.0.1:18793/api/trades")
        full = json.loads(raw.decode())
        assert code == 200
        assert len(full["trades"]) == 40
        assert calls["trades"] == 1
    finally:
        server.stop()


def test_json_and_html_gzip_when_the_client_asks():
    def status():
        return {"trade_log": [{"note": "x" * 80} for _ in range(20)], "equity": 1}

    server = DashboardServer(host="127.0.0.1", port=18794, get_status=status)
    server.start()
    try:
        ready = False
        for _ in range(20):
            try:
                code, _headers, _raw = _open("http://127.0.0.1:18794/health")
                if code == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.05)
        assert ready
        code, headers, raw = _open(
            "http://127.0.0.1:18794/api/status",
            headers={"Accept-Encoding": "gzip"},
        )
        assert code == 200
        assert headers.get("Content-Encoding") == "gzip"
        data = json.loads(gzip.decompress(raw).decode())
        assert data["equity"] == 1
        code, headers, raw = _open("http://127.0.0.1:18794/", headers={"Accept-Encoding": "gzip"})
        assert code == 200
        assert headers.get("Content-Encoding") == "gzip"
        page = gzip.decompress(raw).decode()
        assert "180000" in page
        assert "visibilitychange" in page
        assert "Show full history" in page
    finally:
        server.stop()


def test_head_health_is_200_and_static_files_can_be_cached():
    beats = {"n": 0}

    def beat():
        beats["n"] += 1

    server = DashboardServer(host="127.0.0.1", port=18795, touch_heartbeat=beat)
    server.start()
    try:
        code = None
        for _ in range(20):
            try:
                code, headers, raw = _open("http://127.0.0.1:18795/health", method="HEAD")
                if code == 200:
                    break
            except Exception:
                time.sleep(0.05)
        assert code == 200
        assert raw == b""
        assert beats["n"] == 0
        code, _headers, raw = _open("http://127.0.0.1:18795/health")
        assert code == 200
        assert json.loads(raw.decode())["ok"] is True
        assert beats["n"] == 1
        code, headers, raw = _open("http://127.0.0.1:18795/static/dagobert-bg.webp")
        assert code == 200
        assert headers.get("Cache-Control") == "public, max-age=86400"
        etag = headers.get("ETag")
        assert etag
        assert len(raw) < 120_000
        code, _headers, raw = _open(
            "http://127.0.0.1:18795/static/dagobert-bg.webp",
            headers={"If-None-Match": etag},
        )
        assert code == 304
        assert raw == b""
    finally:
        server.stop()
