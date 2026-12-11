"""Background loop: discover tokens, watch wallets, and mark paper exits.

Network errors are logged and skipped. They do not stop the rest of the app.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from meme_sniper.core.discovery import TokenDiscovery
from meme_sniper.core.filters import TokenInfo
from meme_sniper.core.http_client import HttpJson
from meme_sniper.core.parsers import ObservedBuy, looks_like_mint
from meme_sniper.core.safety import SafetyChecker
from meme_sniper.core.settings import describe_rpc, helius_api_key, solana_rpc_url
from meme_sniper.core.copy_live import CopyTestRunner
from meme_sniper.core.copy_test import CopyBook
from meme_sniper.core.scanner import MemeScanner
from meme_sniper.core.sniper import MemeSniper, assert_paper_only
from meme_sniper.core.wallet_copy import TRACKED_WALLETS
from meme_sniper.core.wallet_monitor import WalletMonitor
from core.trade_log import RESIZE_FRACTION, _event

logger = logging.getLogger(__name__)


class MemeSniperService:
    def __init__(
        self,
        config: dict[str, Any],
        http: HttpJson | None = None,
        discovery: TokenDiscovery | None = None,
        wallets: WalletMonitor | None = None,
        safety: SafetyChecker | None = None,
    ) -> None:
        self.config = config
        self.sniper = MemeSniper(config)
        sources = config.get("sources") or {}
        self.discovery_enabled = bool(sources.get("discovery", True))
        self.copy_enabled = bool(sources.get("wallet_copy", True))
        self.interval = max(10.0, float(sources.get("poll_interval_seconds", 45)))
        self.min_wallet_buy_usd = float(sources.get("min_wallet_buy_usd", 25))
        self.http = http or HttpJson()
        rpc_url = solana_rpc_url()
        self.rpc_description = describe_rpc(rpc_url)
        self.safety = safety or SafetyChecker(self.http, rpc_url)
        min_liquidity = float((config.get("filters") or {}).get("min_liquidity_usd", 800))
        self.discovery = discovery or TokenDiscovery(
            self.http,
            max_age_seconds=float(sources.get("max_token_age_minutes", 180)) * 60.0,
            max_per_poll=int(sources.get("max_tokens_per_poll", 3)),
        )
        if discovery is None:
            self.discovery.min_liquidity_usd = min_liquidity
        self.wallets = wallets or WalletMonitor(
            wallets=list(TRACKED_WALLETS),
            http=self.http,
            rpc_url=rpc_url,
            helius_api_key=helius_api_key(),
            max_signatures=int(sources.get("max_signatures_per_poll", 25)),
            max_transactions=int(sources.get("max_transactions_per_poll", 8)),
        )
        self.running = False
        self.last_error: str | None = None
        self.cycles = 0
        self._attempts: dict[str, int] = {}
        self.store = None
        self._sniper_amounts: dict[str, float] = {}
        self._sniper_seen_trades: set[tuple] = set()
        scanner_cfg = config.get("scanner") or {}
        self.scanner_enabled = bool(scanner_cfg.get("enabled", True))
        self.scanner = MemeScanner(self.http, config)
        self.scanner_candidates: list[dict[str, Any]] = []
        self.scanner_rejections: list[dict[str, str]] = []
        self._scanner_checked_at = 0.0
        self.copy_book = CopyBook(lambda: self.store)
        self.copy_runner: CopyTestRunner | None = None

    def use_allocated_capital(self) -> None:
        """An empty book uses the configured slice, not a stale saved bankroll."""
        target = float((self.config.get("capital") or {}).get("initial") or 0)
        if target <= 0:
            return
        risk = self.sniper.risk
        if risk.positions or risk.closed_trades:
            return
        risk.initial_capital = target
        risk.capital = target
        risk.daily_pnl = 0.0

    def restore_state(self, data: dict | None) -> None:
        if not data:
            return
        self.sniper.risk.restore(data.get("risk"))
        seen = data.get("seen_mints") or []
        self.discovery.seen.update(str(mint) for mint in seen)
        signatures = data.get("seen_signatures") or []
        for signature in signatures:
            if signature not in self.wallets.seen:
                self.wallets.seen.add(str(signature))
                self.wallets.seen_order.append(str(signature))
        self._remember_sniper_book()
        recent = data.get("scanner_recent") or {}
        if isinstance(recent, dict):
            for mint, stamp in recent.items():
                try:
                    self.sniper.scanner_recent[str(mint)] = datetime.fromisoformat(str(stamp))
                except ValueError:
                    continue

    def _remember_sniper_book(self) -> None:
        self._sniper_amounts = {pos.symbol: float(pos.amount) for pos in self.sniper.risk.positions.values()}
        self._sniper_seen_trades = {self._sniper_trade_key(trade) for trade in self.sniper.risk.closed_trades}

    @staticmethod
    def _sniper_trade_key(trade) -> tuple:
        closed = trade.closed_at.isoformat() if getattr(trade, "closed_at", None) else ""
        return (trade.symbol, closed, round(float(trade.amount), 8), trade.reason)

    def _record_sniper_fills(self) -> None:
        """Write fills that happened after the saved book. Restored rows are not logged again."""
        if self.store is None:
            return
        current = {pos.symbol: pos for pos in self.sniper.risk.positions.values()}
        events = []
        for symbol, pos in current.items():
            old_amount = self._sniper_amounts.get(symbol, 0.0)
            if old_amount > 0:
                continue
            opened = pos.entry_time.isoformat() if pos.entry_time else None
            events.append(
                _event(
                    bot="meme_sniper",
                    symbol=symbol,
                    side="long",
                    action="open",
                    amount=pos.amount,
                    price=pos.entry_price,
                    reason="rebalance",
                    decision_date=opened or "",
                    realized_pnl=None,
                    recorded_at=opened,
                    event_key=f"open|meme_sniper|{symbol}|long|{round(float(pos.entry_price), 8)}",
                )
            )
        for trade in self.sniper.risk.closed_trades:
            key = self._sniper_trade_key(trade)
            if key in self._sniper_seen_trades:
                continue
            still = current.get(trade.symbol)
            action = "reduce" if still is not None and still.amount > 0 else "close"
            old_amount = self._sniper_amounts.get(trade.symbol, trade.amount)
            if action == "reduce" and old_amount > 0 and trade.amount < old_amount * RESIZE_FRACTION:
                self._sniper_seen_trades.add(key)
                continue
            text = (trade.reason or "").lower()
            if text in {"sl", "stop", "stop-out", "time"}:
                reason = "stop-out"
            elif text in {"2x", "3x"}:
                reason = text
            else:
                reason = "rebalance"
            closed = trade.closed_at.isoformat() if trade.closed_at else None
            events.append(
                _event(
                    bot="meme_sniper",
                    symbol=trade.symbol,
                    side="long",
                    action=action,
                    amount=trade.amount,
                    price=trade.exit_price,
                    reason=reason,
                    decision_date=closed or "",
                    realized_pnl=trade.pnl,
                    recorded_at=closed,
                    event_key="|".join(["meme_sniper", closed or "", trade.symbol, action, "long", f"{trade.amount:.8f}"]),
                )
            )
        grown = []
        for symbol, pos in current.items():
            old_amount = self._sniper_amounts.get(symbol, 0.0)
            if old_amount <= 0 or pos.amount <= old_amount:
                continue
            added = pos.amount - old_amount
            if added < max(old_amount, pos.amount) * RESIZE_FRACTION:
                continue
            grown.append(
                _event(
                    bot="meme_sniper",
                    symbol=symbol,
                    side="long",
                    action="increase",
                    amount=added,
                    price=pos.entry_price,
                    reason="rebalance",
                    decision_date="",
                    realized_pnl=None,
                )
            )
        self.store.append_trade_events(events + grown)
        self._remember_sniper_book()

    def snapshot_state(self) -> dict:
        return {
            "risk": self.sniper.risk.snapshot(),
            "seen_mints": list(self.discovery.seen)[-3000:],
            "seen_signatures": list(self.wallets.seen_order)[-3000:],
            "scanner_recent": {
                mint: stamp.isoformat() for mint, stamp in self.sniper.scanner_recent.items()
            },
        }

    def _persist(self) -> None:
        if self.store is None:
            return
        self._record_sniper_fills()
        self.store.save_blob("meme_sniper", self.snapshot_state())
        self.store.record_equity("meme_sniper", self.sniper.risk.capital)

    async def run(self) -> None:
        try:
            assert_paper_only(self.sniper)
        except Exception as exc:
            self.last_error = str(exc)
            self.running = False
            logger.error("%s", exc)
            return

        self.running = True
        helius_state = "on" if self.wallets.helius_api_key else "off, using public RPC if it answers"
        logger.info("Meme sniper paper loop starting. RPC: %s. Helius: %s", self.rpc_description, helius_state)
        for wallet in TRACKED_WALLETS:
            state = "ON" if wallet.enabled else "OFF"
            logger.info("Tracked wallet %s %s — %s", state, wallet.name, wallet.notes)

        if self.copy_enabled:
            await self.wallets.prime()

        copy_task = asyncio.create_task(self._run_copy_test(), name="copy_test")
        try:
            await self._trade_loop()
        finally:
            copy_task.cancel()
            try:
                await copy_task
            except (asyncio.CancelledError, Exception):
                pass

    async def _trade_loop(self) -> None:
        while self.running:
            try:
                await self.cycle()
            except asyncio.CancelledError:
                self.running = False
                raise
            except Exception as exc:
                self.last_error = str(exc)
                logger.exception("Meme sniper cycle failed")
            try:
                await asyncio.sleep(self.interval)
            except asyncio.CancelledError:
                self.running = False
                raise

    async def _run_copy_test(self) -> None:
        """Own task. A dropped socket or a slow RPC must not stop the sniper."""
        try:
            self.copy_runner = CopyTestRunner(self.http, self.copy_book)
            await self.copy_runner.feed.run()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Paper copy test stopped")

    async def cycle(self) -> None:
        self.cycles += 1
        if self.discovery_enabled:
            try:
                tokens = await self.discovery.poll()
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("Discovery failed: %s", exc)
                tokens = []
            for token in tokens:
                await self._consider_new_token(token)

        if self.copy_enabled:
            try:
                buys = await self.wallets.poll()
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("Wallet poll failed: %s", exc)
                buys = []
            for buy in buys:
                await self._consider_copy(buy)

        await self._scan_candidates()
        await self._refresh_exits()
        if len(self._attempts) > 300:
            self._attempts = dict(list(self._attempts.items())[-200:])
        self._persist()

    async def _consider_new_token(self, token: TokenInfo) -> None:
        if token.price <= 0 or token.liquidity_usd < self.sniper.filters.min_liquidity_usd:
            self.discovery.seen.add(token.address)
            logger.info(
                "Skipped %s before safety checks: liquidity $%.0f",
                token.symbol,
                token.liquidity_usd,
            )
            return
        enriched = await self._safe_enrich(token)
        if not enriched.safety_checked:
            attempts = self._attempts.get(token.address, 0) + 1
            self._attempts[token.address] = attempts
            if attempts >= 3:
                self.discovery.seen.add(token.address)
            logger.info(
                "Safety data not ready for %s (%s)",
                token.symbol,
                enriched.safety_note or "unknown",
            )
            return
        self.discovery.seen.add(token.address)
        self.sniper.open_trade(enriched, source=enriched.source or "discovery")

    async def _consider_copy(self, buy: ObservedBuy) -> None:
        try:
            token = await self.discovery.lookup(buy.token_address, max_age_seconds=None)
        except Exception as exc:
            logger.info("Copy lookup delayed for %s: %s", buy.token_address[:6], exc)
            return
        if token is None:
            logger.info("Copy skipped, no market data for %s", buy.token_address[:6])
            return
        token.source = "copy"
        enriched = await self._safe_enrich(token)
        allowed, reason = self.sniper.evaluate_token(enriched)
        if not allowed:
            logger.info("Copy skipped for %s: %s", enriched.symbol, reason)
            return
        spent = enriched.price * buy.token_amount if enriched.price > 0 else 0.0
        signal = self.sniper.wallet_copy.should_copy(
            wallet_address=buy.wallet_address,
            token_address=buy.token_address,
            token_symbol=enriched.symbol,
            entry_price=enriched.price,
            size_usd=spent,
            min_wallet_buy_usd=self.min_wallet_buy_usd,
        )
        if signal is None:
            logger.info("Copy not taken for %s (wallet spent about $%.0f)", enriched.symbol, spent)
            return
        self.sniper.handle_copy_signal(signal, enriched)

    async def _safe_enrich(self, token: TokenInfo) -> TokenInfo:
        try:
            return await self.safety.enrich(token)
        except Exception as exc:
            token.safety_checked = False
            token.safety_note = str(exc)
            self.last_error = str(exc)
            return token

    async def _scan_candidates(self) -> None:
        if not self.scanner_enabled:
            return
        now = time.monotonic()
        if self._scanner_checked_at and now - self._scanner_checked_at < self.scanner.interval_seconds:
            return
        self._scanner_checked_at = now
        try:
            result = await self.scanner.poll()
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("Scanner failed: %s", exc)
            return
        self.scanner_candidates = [
            {"symbol": token.symbol, "address": token.address, "price": token.price}
            for token in result.candidates
        ]
        self.scanner_rejections = result.rejections[-20:]
        for rejection in self.scanner_rejections:
            self.sniper.note_rejection(rejection.get("symbol") or "", rejection.get("reason") or "")
        moment = datetime.now(timezone.utc)
        for token in result.candidates:
            self.sniper.open_scanner_trade(token, now=moment)

    async def _refresh_exits(self) -> None:
        now = datetime.now(timezone.utc)
        for key, pos in list(self.sniper.risk.positions.items()):
            mint = pos.token_address if looks_like_mint(pos.token_address) else ""
            if not mint and looks_like_mint(pos.key):
                mint = pos.key
            pair = getattr(pos, "pair_address", "") or ""
            if not mint and not pair:
                logger.info("No mint or pair for %s, so it was not priced", pos.symbol)
                continue
            price = None
            try:
                price = await self.discovery.price_usd(mint, pair)
            except TypeError:
                try:
                    price = await self.discovery.price_usd(mint)
                except Exception as exc:
                    logger.info("Price refresh failed for %s: %s", pos.symbol, exc)
            except Exception as exc:
                logger.info("Price refresh failed for %s: %s", pos.symbol, exc)
            if price is None or price <= 0:
                continue
            self.sniper.check_position(key, price, now=now)

    def dashboard_positions(self) -> list[dict]:
        return self.sniper.dashboard_positions()

    def dashboard_trades(self, limit: int = 15) -> list[dict]:
        return self.sniper.dashboard_trades(limit)

    def status_summary(self) -> dict[str, Any]:
        return {
            "mode": "paper",
            "enabled": self.running,
            "capital": round(self.sniper.risk.capital, 2),
            "daily_pnl": round(self.sniper.risk.daily_pnl, 2),
            "tracked_wallets": [wallet.name for wallet in TRACKED_WALLETS if wallet.enabled],
            "disabled_wallets": [wallet.name for wallet in TRACKED_WALLETS if not wallet.enabled],
            "last_error": self.last_error,
            "rpc": self.rpc_description,
            "helius": bool(self.wallets.helius_api_key),
            "rejections": list(self.sniper.rejections),
            "scanner": {
                "enabled": self.scanner_enabled,
                "candidates": list(self.scanner_candidates),
                "rejections": list(self.scanner_rejections),
            },
            "copy_test": self.copy_book.status(
                self.copy_runner.feed.status() if self.copy_runner is not None else {"mode": "starting", "connected": False}
            ),
            "copying": [
                wallet.name
                for wallet in TRACKED_WALLETS
                if wallet.enabled and wallet.copy_allowed
            ],
        }
