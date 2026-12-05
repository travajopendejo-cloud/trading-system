"""Watch copy-test wallets without blocking the sniper loop.

The socket is tried first. If it drops, the next step polls and the following
step tries the socket again. Nothing here is allowed to raise into the caller.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from meme_sniper.core.settings import describe_rpc

logger = logging.getLogger(__name__)

POLL_SECONDS = 60.0


def ws_url_for(http_url: str) -> str:
    """Turn an https RPC URL into a websocket URL. The key, if any, stays in the URL only."""
    url = (http_url or "").strip()
    if url.startswith("https://"):
        return "wss://" + url[len("https://") :]
    if url.startswith("http://"):
        return "ws://" + url[len("http://") :]
    if url.startswith("wss://") or url.startswith("ws://"):
        return url
    return "wss://api.mainnet-beta.solana.com"


class CopyFeed:
    def __init__(
        self,
        *,
        listen: Callable[[], Awaitable[None]],
        poll: Callable[[], Awaitable[None]],
        poll_interval: float = POLL_SECONDS,
    ) -> None:
        self.listen = listen
        self.poll = poll
        self.poll_interval = min(POLL_SECONDS, max(0.0, float(poll_interval)))
        self.mode = "websocket"
        self.connected = False
        self.reconnects = 0
        self.last_error = ""
        self.running = False

    def status(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "connected": self.connected,
            "reconnects": self.reconnects,
            "last_error": self.last_error,
        }

    async def step(self) -> None:
        """One listen attempt. On failure, poll once and count a reconnect."""
        try:
            self.mode = "websocket"
            await self.listen()
            self.connected = True
            self.last_error = ""
        except asyncio.CancelledError:
            self.connected = False
            raise
        except Exception:
            self.connected = False
            self.mode = "poll"
            self.reconnects += 1
            self.last_error = "websocket dropped; polling"
            try:
                await self.poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.last_error = "poll failed"
                logger.info("Copy test poll failed")

    async def run(self) -> None:
        self.running = True
        while self.running:
            await self.step()
            if not self.running:
                break
            try:
                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                self.running = False
                raise


def logs_subscribe_request(wallet: str, request_id: int) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "logsSubscribe",
        "params": [{"mentions": [wallet]}, {"commitment": "confirmed"}],
    }


def signature_from_logs(message: dict[str, Any]) -> str:
    """Pull a signature out of a logsNotification. Empty when it is not one."""
    if not isinstance(message, dict):
        return ""
    params = message.get("params") or {}
    result = params.get("result") if isinstance(params, dict) else None
    value = result.get("value") if isinstance(result, dict) else None
    if isinstance(value, dict) and isinstance(value.get("signature"), str):
        return value["signature"]
    return ""


def safe_feed_label(http_url: str) -> str:
    return describe_rpc(http_url)
