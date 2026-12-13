"""The dashboard's inline script must parse, or the page stays blank."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

import pytest

from core.dashboard import DashboardServer

_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.IGNORECASE | re.DOTALL)


def _open(url):
    request = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _status():
    return {
        "mode": "paper",
        "equity": 10516.51,
        "initial_equity": 10000,
        "daily_pnl": 12.34,
        "drawdown_pct": 4.02,
        "open_positions": 0,
        "bots": [],
        "positions": [],
        "closed_trades": [],
        "trade_log": [],
        "copy_pots": [
            {
                "id": "stocks",
                "label": "Stock copy pot",
                "equity": 1000.25,
                "budget": 1000,
                "pnl": 0.25,
                "drawdown_pct": 0,
                "halted": False,
                "open_count": 0,
                "recent_fills": [],
            },
            {
                "id": "crypto-a",
                "label": "Crypto pot A",
                "equity": 1000.00,
                "budget": 1000,
                "pnl": 0,
                "drawdown_pct": 1.5,
                "halted": False,
                "open_count": 2,
                "recent_fills": [{"symbol": "BTC", "side": "sell"}],
            },
            {
                "id": "crypto-b",
                "label": "Crypto pot B",
                "equity": 1010.50,
                "budget": 1000,
                "pnl": 10.50,
                "drawdown_pct": 0,
                "halted": False,
                "open_count": 1,
                "recent_fills": [],
            },
        ],
    }


def _serve(port):
    server = DashboardServer(host="127.0.0.1", port=port, get_status=_status)
    server.start()
    return server


def _wait(url):
    last = None
    for _ in range(30):
        try:
            code, raw = _open(url)
            if code == 200:
                return raw.decode()
            last = code
        except Exception as exc:
            last = exc
        time.sleep(0.05)
    raise AssertionError(f"dashboard did not answer {url}: {last}")


def _inline_scripts(html):
    scripts = []
    for attrs, body in _SCRIPT.findall(html):
        if re.search(r"\bsrc\s*=", attrs, re.IGNORECASE):
            continue
        if body.strip():
            scripts.append(body)
    return scripts


def _chrome():
    """Prefer the real binary. A wrapper that pins a debugging port hangs headless."""
    stable = "/usr/bin/google-chrome-stable"
    if os.path.isfile(stable) and os.access(stable, os.X_OK):
        return stable
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def test_served_dashboard_scripts_pass_node_check():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed, so the inline script was not syntax-checked")

    server = _serve(18796)
    try:
        pages = {
            "/": _wait("http://127.0.0.1:18796/"),
            "/performance": _wait("http://127.0.0.1:18796/performance"),
        }
        checked = 0
        for path, html in pages.items():
            scripts = _inline_scripts(html)
            assert scripts, f"{path} served no inline script"
            for index, source in enumerate(scripts):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as handle:
                    handle.write(source)
                    script_path = handle.name
                try:
                    result = subprocess.run(
                        [node, "--check", script_path],
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                finally:
                    os.unlink(script_path)
                assert result.returncode == 0, (
                    f"{path} inline script {index} failed node --check:\n{result.stderr}"
                )
                checked += 1
        assert checked >= 1
    finally:
        server.stop()


def test_headless_dashboard_renders_equity_and_copy_pot():
    chrome = _chrome()
    if chrome is None:
        pytest.skip("Headless Chrome is not installed, so the dashboard was not loaded in a browser")

    server = _serve(18797)
    try:
        _wait("http://127.0.0.1:18797/")
        with tempfile.TemporaryDirectory(prefix="dashboard-chrome-") as profile:
            try:
                result = subprocess.run(
                    [
                        chrome,
                        "--headless=new",
                        "--disable-gpu",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        f"--user-data-dir={profile}",
                        "--no-first-run",
                        "--virtual-time-budget=8000",
                        "--timeout=12000",
                        "--dump-dom",
                        "http://127.0.0.1:18797/",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=25,
                )
            except subprocess.TimeoutExpired as exc:
                pytest.fail(f"Headless Chrome did not finish loading the dashboard: {exc}")
        assert result.returncode == 0, result.stderr[-1500:]
        page = result.stdout
        # Locale may insert a thousands separator. The cents must still show.
        assert "516.51" in page
        assert "Stock copy pot: Equity $1000.25 of $1000.00" in page
        assert "Crypto pot A: Equity $1000.00 of $1000.00" in page
        assert "Crypto pot B: Equity $1010.50 of $1000.00" in page
        assert "2 open positions" in page
        assert "1 open position." in page
        assert "Loading…" not in page
        for token in ("SyntaxError", "Uncaught", "already been declared"):
            assert token not in result.stderr, result.stderr[-1500:]
    finally:
        server.stop()
