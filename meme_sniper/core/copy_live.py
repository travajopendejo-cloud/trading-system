"""Live paper copy-test feed. Failures stay inside this task.

The public RPC is the default. HELIUS_API_KEY or SOLANA_RPC_URL may point at
another endpoint. Those values are never written into a log line.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from meme_sniper.core.constants import DEXSCREENER_TOKEN_URL, QUOTE_MINTS
from meme_sniper.core.copy_feed import CopyFeed, logs_subscribe_request, signature_from_logs, ws_url_for
from meme_sniper.core.copy_test import COPY_TEST_WALLETS
from meme_sniper.core.http_client import TemporaryFetchError
from meme_sniper.core.parsers import token_info_from_dexscreener
from meme_sniper.core.settings import solana_rpc_url

logger = logging.getLogger(__name__)

NAMES = {row["address"]: row["name"] for row in COPY_TEST_WALLETS}


def owner_deltas(tx: dict[str, Any] | None, wallet: str) -> dict[str, float]:
    """Change in the wallet's token balances. Quotes are left out."""
    if not isinstance(tx, dict) or (tx.get("meta") or {}).get("err"):
        return {}
    meta = tx.get("meta") or {}

    def totals(kind: str) -> dict[str, float]:
        found: dict[str, float] = {}
        for row in meta.get(kind) or []:
            if not isinstance(row, dict) or row.get("owner") != wallet:
                continue
            mint = row.get("mint")
            if not isinstance(mint, str) or mint in QUOTE_MINTS:
                continue
            try:
                amount = float((row.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            except (TypeError, ValueError):
                amount = 0.0
            found[mint] = found.get(mint, 0.0) + amount
        return found

    before = totals("preTokenBalances")
    after = totals("postTokenBalances")
    deltas: dict[str, float] = {}
    for mint in set(before) | set(after):
        deltas[mint] = after.get(mint, 0.0) - before.get(mint, 0.0)
    return deltas


def block_time(tx: dict[str, Any] | None, fallback: datetime) -> datetime:
    if not isinstance(tx, dict):
        return fallback
    raw = tx.get("blockTime")
    if raw is None:
        raw = (tx.get("meta") or {}).get("blockTime")
    try:
        return datetime.fromtimestamp(int(raw), timezone.utc)
    except (TypeError, ValueError, OSError):
        return fallback


class CopyTestRunner:
    def __init__(self, http: Any, book: Any) -> None:
        self.http = http
        self.book = book
        self.rpc_url = solana_rpc_url()
        self.seen: set[str] = set()
        self._seen_order: list[str] = []
        self._prices: dict[str, tuple[float, float]] = {}
        self._tx_at: list[float] = []
        self.primed = False
        self.feed = CopyFeed(listen=self.listen, poll=self.poll)

    def _remember(self, signature: str) -> None:
        from core.bounds import remember

        remember(self.seen, self._seen_order, signature, 2000)

    async def listen(self) -> None:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=8, sock_read=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.ws_connect(ws_url_for(self.rpc_url), heartbeat=20.0) as socket:
                self.feed.connected = True
                for index, wallet in enumerate(COPY_TEST_WALLETS, start=1):
                    await socket.send_json(logs_subscribe_request(wallet["address"], index))
                async for message in socket:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        try:
                            body = message.json()
                        except Exception:
                            continue
                        signature = signature_from_logs(body if isinstance(body, dict) else {})
                        if signature:
                            await self._handle_signature(signature)
                    elif message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        raise ConnectionError("websocket dropped")

    async def poll(self) -> None:
        for wallet in COPY_TEST_WALLETS:
            try:
                rows = await self._rpc(
                    "getSignaturesForAddress",
                    [wallet["address"], {"limit": 5, "commitment": "confirmed"}],
                )
            except Exception:
                continue
            if not isinstance(rows, list):
                continue
            fresh: list[str] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                signature = str(row.get("signature") or "")
                if not signature or signature in self.seen or row.get("err"):
                    if signature:
                        self._remember(signature)
                    continue
                self._remember(signature)
                fresh.append(signature)
            if not self.primed:
                continue
            for signature in fresh:
                await self._handle_signature(signature, wallet["address"])
        self.primed = True
        await self._mark_open()

    async def _handle_signature(self, signature: str, wallet_hint: str = "") -> None:
        if signature in self.seen and wallet_hint == "":
            return
        self._remember(signature)
        if not self.primed:
            return
        if not self._allow_transaction():
            return
        try:
            tx = await self._rpc(
                "getTransaction",
                [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}],
            )
        except Exception:
            return
        if not isinstance(tx, dict):
            return
        wallets = [wallet_hint] if wallet_hint else [row["address"] for row in COPY_TEST_WALLETS]
        for address in wallets:
            if not address:
                continue
            await self._apply(tx, address, signature)

    async def _apply(self, tx: dict[str, Any], wallet: str, signature: str) -> None:
        now = datetime.now(timezone.utc)
        when = block_time(tx, now)
        for mint, delta in owner_deltas(tx, wallet).items():
            if delta > 1:
                price = await self._price(mint)
                if price is None:
                    self.book._skip(mint[:6], "No price after the wallet buy")
                    continue
                self.book.open_copy(
                    wallet=NAMES.get(wallet, wallet[:6]),
                    wallet_address=wallet,
                    token=mint,
                    symbol=mint[:6],
                    wallet_time=when,
                    wallet_price=price,
                    observed_price=price,
                    observed_time=now,
                    signature=signature,
                )
            elif delta < -1 and self.book._key(wallet, mint) in self.book.positions:
                price = await self._price(mint)
                if price is None:
                    continue
                self.book.close_copy(
                    wallet_address=wallet,
                    token=mint,
                    observed_price=price,
                    observed_time=now,
                    reason="wallet sell",
                    wallet_exit_price=price,
                )

    async def _mark_open(self) -> None:
        now = datetime.now(timezone.utc)
        for row in list(self.book.positions.values()):
            price = await self._price(row["token"])
            if price is None:
                continue
            self.book.mark(row["wallet_address"], row["token"], price, now)

    def _allow_transaction(self) -> bool:
        """At most two full transactions a minute. A busy wallet must not download every swap."""
        import time

        now = time.time()
        self._tx_at = [stamp for stamp in self._tx_at if now - stamp < 60]
        if len(self._tx_at) >= 2:
            return False
        self._tx_at.append(now)
        return True

    async def _price(self, mint: str) -> float | None:
        import time

        cached = self._prices.get(mint)
        now = time.time()
        if cached and now - cached[0] < 60:
            return cached[1]
        try:
            payload = await self.http.get_json(DEXSCREENER_TOKEN_URL.format(mint=mint))
        except Exception:
            return cached[1] if cached else None
        token = token_info_from_dexscreener(payload, mint, max_age_seconds=None)
        if token is None or token.price <= 0:
            return cached[1] if cached else None
        price = float(token.price)
        self._prices[mint] = (now, price)
        if len(self._prices) > 100:
            oldest = sorted(self._prices, key=lambda key: self._prices[key][0])[:50]
            for key in oldest:
                self._prices.pop(key, None)
        return price

    async def _rpc(self, method: str, params: list[Any]) -> Any:
        data = await self.http.post_json(
            self.rpc_url,
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        if not isinstance(data, dict):
            raise TemporaryFetchError("RPC returned nothing useful")
        if data.get("error"):
            raise TemporaryFetchError("RPC rejected the request")
        return data.get("result")
