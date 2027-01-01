"""Central orchestrator / portfolio manager."""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import structlog

from core.bounds import rss_mb
from core.outbound import report as outbound_report
from core.config import GlobalConfig, load_bot_config, get_settings
from core.mock_exchange import MockExchangeClient
from core.risk import RiskManager
from core.metrics import Metrics
from core.telegram_notifier import TelegramNotifier
from core.dashboard import DashboardServer
from bots.ensemble_trend_bot import EnsembleTrendBot
from bots.swing_bot import SwingBot
from core.allocation import portfolio_allocations, scale_sniper_config
from core.btc_benchmark import MonthlyBtcBuyer
from core.insider_cluster import InsiderBook, load_insider_config
from core.peter_calls import PeterCalls
from core.stock_benchmark import StockPot, load_stock_config
from core.live_prices import cached_quote
from core.live_prices import quote as live_quote
from core.copy_pot import CopyPots
from core.hyperliquid_desk import HyperliquidDesk
from core.hyperliquid_research import maybe_run as maybe_run_research
from core.positions import coin_position, entry_from_orders, unrealized_pnl
from core.trade_log import (
    backfill_open_event,
    later_resize_date,
    migrate_realized_pnl,
    reconcile_size_event,
    with_summary,
)
from core.performance import calendar_pnl, summarize
from core.portfolio_guard import PortfolioGuard
from core.state_store import StateStore

logger = structlog.get_logger(__name__)


class _MemeSniperAdapter:
    """Lets the dashboard start and stop the paper meme sniper like the other bots."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.name = "meme_sniper"
        self.running = False
        self.config = type("Cfg", (), {"symbols": ["paper SOL memes"]})()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._task and not self._task.done():
            self.running = True
            return
        self.running = True
        self.service.running = True
        self._task = asyncio.create_task(self.service.run(), name="meme_sniper")

    async def stop(self) -> None:
        self.running = False
        self.service.running = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


# The morning of 5 Dec 2026 the process restarted and daily P&L was measured
# from $10,000. Before that restart the account was $10,759 with a daily P&L of $55,
# so the day's open was $10,704. Both figures are account equity from before the
# bad meme fills. They are not a guess at a later high.
KNOWN_DAY_OPEN = {"2026-12-05": 10704.0}
RECORDED_ACCOUNT_LEVELS = (
    ("2026-12-05T00:00:00Z", 10759.0),
    ("2026-12-05T00:00:00Z", 10704.0),
)
# Owner-approved manual high-water mark.
# On 7 Dec 2026 the live dashboard showed equity about $10,551 at 3.7% drawdown,
# so the peak was $10,957. That mark was not left in stored history after the
# peak repair. This value may only raise the peak, never lower it.
OWNER_APPROVED_PEAK = 10957.00


def bot_class(name: str):
    """Paper bots stay imported. The unused ones pull in pandas and ccxt, so they load only if enabled."""
    if name == "ensemble_trend":
        return EnsembleTrendBot
    if name == "swing":
        return SwingBot
    if name == "trend_bot":
        from bots.trend_bot import TrendBot

        return TrendBot
    if name == "mean_reversion_bot":
        from bots.mean_reversion_bot import MeanReversionBot

        return MeanReversionBot
    if name == "breakout_bot":
        from bots.breakout_bot import BreakoutBot

        return BreakoutBot
    return None


# One hung download must not freeze the paper loop for hours. Each step gives up
# on its own, and the stop check still runs after a timeout.
STEP_TIMEOUT = 75
LOOP_IDLE_SEC = 60
# A healthy pass writes a heartbeat about once a minute. Older than this means
# the loop is stuck or dead, and a /health ping should wake it.
LOOP_STALE_SEC = 120


class Orchestrator:
    def __init__(self, global_cfg: GlobalConfig) -> None:
        self.cfg = global_cfg
        self.settings = get_settings()
        self.bots: Dict[str, Any] = {}
        self.exchange: Any | None = None
        self.risk: RiskManager | None = None
        self.metrics = Metrics()
        self.telegram: TelegramNotifier | None = None
        self.dashboard: DashboardServer | None = None
        self._monitor_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.initial_equity = float(global_cfg.trading.get("initial_equity", 10_000))
        self.meme_sniper = None
        self.guard = PortfolioGuard()
        self.store = StateStore.local()
        self.hyperliquid = HyperliquidDesk(lambda: self.store, self.guard)
        self.benchmark = MonthlyBtcBuyer(self.initial_equity, lambda: self.store)
        stocks = load_stock_config()
        self.stocks = StockPot(stocks["budget"], stocks["tickers"], lambda: self.store, buys=stocks["buys"])
        insider = load_insider_config()
        self.insider = InsiderBook(
            lambda: self.store,
            budget=insider["budget"],
            max_positions=insider["max_positions"],
            cost=insider["cost"],
            min_dollars=insider["min_cluster_dollars"],
            min_price=insider["min_price"],
            hold_days=insider["hold_trading_days"],
            byte_cap=insider["daily_byte_cap"],
            min_interval=1.0 / insider["requests_per_second"],
        )
        self.peter = PeterCalls(lambda: self.store)
        self.copy_pots = CopyPots(lambda: self.store)
        self.copy_pot = self.copy_pots.get("stocks") or self.copy_pots.pots[0]
        self._hyperliquid_task: asyncio.Task | None = None
        self._loop_wake: asyncio.Event | None = None

    async def start(self) -> None:
        logger.info("orchestrator_starting")
        self._loop = asyncio.get_running_loop()
        self.store = self._open_store()
        saved_guard = self.store.load_blob("portfolio_guard")
        self.guard.load_state(saved_guard if isinstance(saved_guard, dict) else None)

        # Paper never downloads the Binance market catalog. That catalog, plus the
        # ccxt session that holds it, was a large part of the 512 MB limit.
        mode = (self.settings.trading_mode or "paper").lower()
        if mode in ("mock", "demo", "paper"):
            logger.info("paper_skips_exchange_catalog")
            self.exchange = MockExchangeClient(seed=42)
        else:
            from core.exchange import ExchangeClient

            self.exchange = ExchangeClient(
                exchange_id=self.cfg.exchange.get("id", "binance"),
                api_key=self.settings.api_key,
                api_secret=self.settings.api_secret,
                password=self.settings.passphrase,
                sandbox=self.cfg.exchange.get("sandbox", True),
                default_type=self.cfg.exchange.get("options", {}).get("defaultType", "future"),
            )
            await self.exchange.connect()

        # Risk
        self.risk = RiskManager(
            initial_equity=self.initial_equity,
            max_drawdown_pct=self.cfg.risk.max_drawdown_pct,
            daily_loss_limit_pct=self.cfg.risk.daily_loss_limit_pct,
            max_total_exposure_pct=self.cfg.risk.max_total_exposure_pct,
            max_open_positions=self.cfg.risk.max_open_positions,
        )
        saved_risk = self.store.load_blob("risk")
        self.risk.load_state(saved_risk if isinstance(saved_risk, dict) else None)
        self.store.bind_risk(self.risk)

        # Telegram
        self.telegram = TelegramNotifier(
            token=self.settings.telegram_bot_token,
            chat_id=self.settings.telegram_chat_id,
            enabled=self.settings.telegram_enabled and self.cfg.telegram.enabled,
            rate_limit_per_minute=self.cfg.telegram.rate_limit_per_minute,
        )
        await self.telegram.start()

        # Metrics
        if self.cfg.metrics.enabled:
            port = self.settings.metrics_port or self.cfg.metrics.port
            self.metrics.start_server(port)
            self.metrics.set_system_info(
                {
                    "mode": self.settings.trading_mode,
                    "exchange": self.cfg.exchange.get("id", "binance"),
                }
            )

        # Capital allocation & bot creation
        total_equity = self.initial_equity
        mode = self.settings.trading_mode

        for bot_entry in self.cfg.bots:
            if not bot_entry.get("enabled", True):
                continue
            name = bot_entry["name"]
            cfg_path = bot_entry["config_file"]
            bot_cfg = load_bot_config(cfg_path)

            allocation_pct = self.cfg.capital_allocation.get(name, 0.0)
            allocated = self._allocation_map().get(name, total_equity * allocation_pct)

            bot_cls = bot_class(name)
            if not bot_cls:
                logger.warning("unknown_bot", name=name)
                continue

            bot = bot_cls.from_config(
                config=bot_cfg,
                exchange=self.exchange,
                risk_manager=self.risk,
                metrics=self.metrics,
                telegram=self.telegram,
                allocated_equity=allocated,
                trading_mode=mode,
            )
            self.bots[name] = bot
            if hasattr(bot, "attach_store"):
                bot.attach_store(self.store)
            if hasattr(bot, "attach_guard"):
                bot.attach_guard(self.guard)
            await bot.start()
            logger.info("bot_launched", name=name, allocation=allocated)

        # Web dashboard
        import os
        dash_port = int(os.environ.get("PORT", os.environ.get("DASHBOARD_PORT", "8080")))
        self.dashboard = DashboardServer(
            host="0.0.0.0",
            port=dash_port,
            get_status=self.get_status,
            control_bot=self._sync_control_bot,
            get_metrics=self.metrics.generate,
            get_performance=self.get_performance,
            get_trades=self.get_trade_log,
            get_copy_pot=self.get_copy_pot,
            get_copy_test=self.get_copy_test,
            get_research=self.get_research,
            touch_heartbeat=self.touch_heartbeat,
            nudge_loop=self.nudge_trading_loop,
            database_ok=self.database_ok,
        )
        # Load the desk before the dashboard can persist a fresh book over it.
        self.hyperliquid.load()
        self._restore_marks()
        self.hyperliquid.apply_owner_pause_decision()
        self.hyperliquid.apply_top_ups()
        self.dashboard.start()

        try:
            await self._start_meme_sniper()
        except Exception as exc:
            logger.exception("meme_sniper_not_started", error=str(exc))

        await self.telegram.notify_status(
            "System Started",
            f"Mode: {mode}\nBots: {', '.join(self.bots.keys())}\nEquity: {total_equity:.2f}\nDashboard: http://localhost:8080",
        )

        self._monitor_task = asyncio.create_task(self._monitor_loop())
        self._ensure_runtime_state()
        self._hyperliquid_task = asyncio.create_task(self._run_hyperliquid())
        logger.info("orchestrator_started", bots=list(self.bots.keys()), dashboard="http://localhost:8080")

    async def stop(self) -> None:
        logger.info("orchestrator_stopping")
        if self._monitor_task:
            self._monitor_task.cancel()
        if self._hyperliquid_task:
            self._hyperliquid_task.cancel()
        if self.dashboard:
            self.dashboard.stop()
        for bot in self.bots.values():
            await bot.stop()
        if self.telegram:
            await self.telegram.stop()
        if self.exchange:
            await self.exchange.close()
        logger.info("orchestrator_stopped")

    async def _step(self, func, *args, label: str) -> None:
        """Run one paper step off the event loop. A hang is abandoned, not waited out."""
        try:
            await asyncio.wait_for(asyncio.to_thread(func, *args), timeout=STEP_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("trading_step_timeout", step=label)
        except Exception as exc:
            logger.warning("trading_step_failed", step=label, error=str(exc))

    async def _trading_pass(self) -> None:
        """One catch-up of prices, stops, and the paper pots. A failed step does not skip the rest."""
        await self._step(self.hyperliquid.refresh_from_public, label="hyperliquid")
        await self._step(maybe_run_research, self.hyperliquid, label="research")
        # Stop and profit-lock checks. These still run when an earlier download timed out.
        await self._step(self._protect_trend_profits, label="stops")
        await self._step(self._tick_benchmark, None, label="benchmark")
        await self._step(self.stocks.tick, label="stocks")
        await self._step(self.insider.poll, label="insider_poll")
        await self._step(self.insider.tick, label="insider")
        await self._step(self._tick_peter, True, label="peter")
        await self._step(self.copy_pots.tick, label="copy_pots")

    async def _run_hyperliquid(self) -> None:
        """Public-price paper loop. It records its own pulse, so a page load is not required."""
        self._loop_wake = asyncio.Event()
        while True:
            try:
                await self._trading_pass()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("trading_loop_failed", error=str(exc))
            try:
                self.touch_heartbeat()
            except Exception as exc:
                logger.warning("heartbeat_failed", error=str(exc))
            wake = self._loop_wake
            if wake is None:
                await asyncio.sleep(LOOP_IDLE_SEC)
                continue
            wake.clear()
            try:
                await asyncio.wait_for(wake.wait(), timeout=LOOP_IDLE_SEC)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    def _ensure_hyperliquid_task(self) -> bool:
        """Start the paper loop again when the task has exited. Safe to call from any thread."""
        task = getattr(self, "_hyperliquid_task", None)
        if task is not None and not task.done():
            return False
        loop = getattr(self, "_loop", None)
        if loop is None or not loop.is_running():
            return False

        def _start() -> None:
            current = getattr(self, "_hyperliquid_task", None)
            if current is not None and not current.done():
                return
            self._hyperliquid_task = loop.create_task(self._run_hyperliquid())
            logger.warning("trading_loop_restarted")

        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            _start()
        else:
            loop.call_soon_threadsafe(_start)
        return True

    def heartbeat_age_sec(self) -> float | None:
        stamp = None
        try:
            stamp = self.store.last_heartbeat() if self.store is not None else None
        except Exception:
            return None
        if not stamp:
            return None
        from datetime import datetime, timezone

        try:
            moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - moment.astimezone(timezone.utc)).total_seconds()

    def nudge_trading_loop(self) -> None:
        """From /health: restart a dead loop, or wake a stale one so stops catch up."""
        self._ensure_hyperliquid_task()
        age = self.heartbeat_age_sec()
        if age is not None and age <= LOOP_STALE_SEC:
            return
        wake = getattr(self, "_loop_wake", None)
        loop = getattr(self, "_loop", None)
        if wake is None or loop is None or not loop.is_running():
            return
        loop.call_soon_threadsafe(wake.set)

    def _refresh_marks(self) -> None:
        """One shared price pull for the desk, the trend bot, and the swing bot."""
        needed = bool(getattr(self.hyperliquid, "positions", None))
        if not needed:
            for bot in self.bots.values():
                weights = getattr(bot, "weights", {}) or {}
                if any(abs(float(weight)) > 1e-9 for weight in weights.values()):
                    needed = True
                    break
        if needed:
            self.hyperliquid.adopt_quotes(live_quote)
            self._save_marks()

    def _protect_trend_profits(self) -> None:
        """Bank a trend gain on a fresh mark. A stale mark is left alone."""
        for bot in self.bots.values():
            if not hasattr(bot, "protect_profits"):
                continue
            for symbol in list(getattr(bot, "weights", {}) or {}):
                quote = live_quote(symbol)
                bot.protect_profits(
                    symbol,
                    quote.get("price"),
                    bool(quote.get("stale")) or not quote.get("price"),
                )

    def _weight_positions(self) -> tuple[list[dict], float]:
        """Open coin positions marked with the shared live price, never the entry."""
        self._protect_trend_profits()
        rows: list[dict] = []
        unrealized = 0.0
        for name, bot in self.bots.items():
            bot_equity = float(getattr(bot, "allocated_equity", 0) or getattr(bot, "equity", 0) or 0)
            for symbol, weight in (getattr(bot, "weights", {}) or {}).items():
                if abs(weight) <= 1e-9 or bot_equity <= 0:
                    continue
                mark_row = live_quote(symbol)
                mark = mark_row.get("price")
                entry = (getattr(bot, "entry_prices", {}) or {}).get(symbol)
                if not entry:
                    entry = entry_from_orders(getattr(bot, "paper_orders", []) or [], symbol)
                if not entry or float(entry) <= 0:
                    continue
                entry = float(entry)
                sized = coin_position(weight, bot_equity, entry)
                if mark and float(mark) > 0:
                    unrealized += unrealized_pnl(sized["amount"], entry, float(mark))
                row = {
                    "bot": name,
                    "symbol": symbol,
                    "side": "long" if weight > 0 else "short",
                    "amount": round(abs(sized["amount"]), 8),
                    "notional": round(sized["notional"], 2),
                    "weight": round(weight, 4),
                    "entry_price": entry,
                    "mark_price": None if not mark else float(mark),
                    "stale": True if not mark else bool(mark_row.get("stale")),
                    "price_age_seconds": mark_row.get("price_age_seconds"),
                }
                if hasattr(bot, "profit_lock_view"):
                    row.update(bot.profit_lock_view(symbol))
                rows.append(row)
        return rows, unrealized

    def get_status(self) -> dict[str, Any]:
        """Return current system status for the dashboard API."""
        self._ensure_runtime_state()
        bots_info = []
        for name, bot in self.bots.items():
            status = "stopped"
            if getattr(bot, "running", False):
                status = "running"
            symbols = ",".join(getattr(bot.config, "symbols", [])[:3])
            bots_info.append({
                "name": name,
                "status": status,
                "symbols": symbols,
                "note": getattr(bot, "status_note", "") or "",
            })

        positions = []
        if self.risk:
            for pos in self.risk.get_positions():
                positions.append({
                    "bot": pos.bot_name,
                    "symbol": pos.symbol,
                    "side": pos.side,
                    "amount": pos.amount,
                    "entry_price": pos.entry_price,
                })
        self._refresh_marks()
        weighted, _unrealized = self._weight_positions()
        positions.extend(weighted)

        # Closed trades history
        closed_trades = []
        if self.risk:
            for t in self.risk.get_closed_trades(limit=15):
                closed_trades.append({
                    "bot": t.bot_name,
                    "symbol": t.symbol,
                    "side": t.side,
                    "amount": t.amount,
                    "entry_price": t.entry_price,
                    "exit_price": t.exit_price,
                    "pnl": t.pnl,
                    "opened_at": t.opened_at.isoformat(),
                    "closed_at": t.closed_at.isoformat(),
                })

        service = getattr(self, "meme_sniper", None)
        if service is not None:
            try:
                positions.extend(service.dashboard_positions())
                closed_trades.extend(service.dashboard_trades(limit=15))
            except Exception as exc:
                logger.warning("meme_sniper_status_failed", error=str(exc))
        closed_trades.sort(key=lambda row: row.get("closed_at") or "", reverse=True)
        closed_trades = closed_trades[:15]

        for row in self.hyperliquid.status().get("positions") or []:
            positions.append(row)
        # Same marked equity as /api/performance. Realized P&L is the trade log,
        # including ensemble closes the old risk manager never recorded.
        marked_equity = self._marked_books()[2]
        self._sync_guard(marked_equity)
        equity = marked_equity
        self._tick_benchmark(marked_equity)
        try:
            self.stocks.tick()
        except Exception as exc:
            logger.warning("stock_pot_failed", error=str(exc))
        try:
            self.insider.tick()
        except Exception as exc:
            logger.warning("insider_tick_failed", error=str(exc))
        try:
            self._tick_peter(False)
        except Exception as exc:
            logger.warning("peter_calls_failed", error=str(exc))
        daily_pnl = self._daily_pnl(marked_equity)
        drop = self.guard.portfolio_drawdown()
        drawdown = 0.0 if drop is None else round(max(0.0, -float(drop)), 4)

        return {
            "mode": self._reported_mode(),
            "equity": equity,
            "initial_equity": self.initial_equity,
            "daily_pnl": daily_pnl,
            "drawdown_pct": drawdown,
            "open_positions": len(positions),
            "bots": bots_info,
            "positions": positions,
            "closed_trades": closed_trades,
            "halted": self.risk.halted if self.risk else False,
            "sniper": self._sniper_status(),
            "hyperliquid": self.hyperliquid.status(),
            "research": self._research_summary(),
            "allocation": self._allocation_for_status(),
            "risk_guard": self.guard.status(),
            "calendar": self._calendar(),
            "storage_mode": self.store.mode if self.store.mode != "sqlite" else "database",
            "last_heartbeat": self.store.last_heartbeat(),
            "trade_log": self.trade_log(limit=20),
            "rss_mb": rss_mb(),
            "outbound": outbound_report(),
            "benchmark": self._benchmark_status(marked_equity),
            "stocks": self.stocks.status(),
            "insider": self.insider.status(),
            "peter_calls": self.peter.status(comparisons=self._peter_compare()),
            "copy_pots": self._copy_pot_status(),
        }

    def _copy_pot_status(self) -> list:
        """One small card per pot. The full fill list is /api/copy-pot."""
        try:
            return self.copy_pots.status_cards()
        except Exception as exc:
            logger.warning("copy_pot_status_failed", error=str(exc))
            return []

    def get_copy_pot(self) -> dict:
        try:
            return self.copy_pots.full_state()
        except Exception as exc:
            logger.warning("copy_pot_history_failed", error=str(exc))
            return {"paper": True, "pots": []}

    def _tick_benchmark(self, book_equity: float | None) -> None:
        """One monthly Bitcoin buy from the mark already in memory. No new download."""
        from datetime import datetime, timezone

        quote = cached_quote("BTCUSDT")
        self.benchmark.maybe_buy(
            quote.get("price"),
            bool(quote.get("stale")) or not quote.get("price"),
            datetime.now(timezone.utc),
            book_equity,
        )

    def _tick_peter(self, refresh: bool) -> None:
        """Score Peter's calls off marks already in memory. GitHub is polled from the loop only."""
        from datetime import datetime, timezone

        if refresh:
            self.peter.refresh_file(datetime.now(timezone.utc))
        self.peter.tick(datetime.now(timezone.utc), self._peter_quotes(), self._peter_compare())

    def _peter_quotes(self) -> dict:
        quotes = {}
        for coin in ("BTC", "ETH", "SOL", "HYPE"):
            row = cached_quote(coin)
            price = row.get("price")
            quotes[coin] = {"price": price, "stale": bool(row.get("stale")) or not price}
        return quotes

    def _trend_equity(self) -> float | None:
        bot = self.bots.get("ensemble_trend")
        if bot is None:
            return None
        equity = float(getattr(bot, "allocated_equity", 0) or 0)
        if equity <= 0:
            return None
        total = 0.0
        for symbol, weight in (getattr(bot, "weights", {}) or {}).items():
            if abs(float(weight)) <= 1e-9:
                continue
            mark = cached_quote(symbol).get("price")
            entry = (getattr(bot, "entry_prices", {}) or {}).get(symbol)
            if not mark or not entry or float(mark) <= 0 or float(entry) <= 0:
                continue
            sized = coin_position(float(weight), equity, float(entry))
            total += unrealized_pnl(sized["amount"], float(entry), float(mark))
        return equity + total

    def _peter_compare(self) -> dict:
        desk = None
        try:
            # Deposits are capital. Peter's comparison keeps the trading result.
            desk = float(self.hyperliquid.mark_equity()) - float(self.hyperliquid.deposited)
        except Exception:
            desk = None
        benchmark = None
        try:
            page = self.benchmark.status(cached_quote("BTCUSDT").get("price"), None)
            if page.get("value"):
                benchmark = float(page["value"])
        except Exception:
            benchmark = None
        return {"desk": desk, "trend": self._trend_equity(), "benchmark": benchmark}

    def _benchmark_status(self, book_equity: float | None) -> dict:
        quote = cached_quote("BTCUSDT")
        page = self.benchmark.status(quote.get("price"), book_equity)
        page["stale"] = bool(quote.get("stale")) or not quote.get("price")
        return page

    def trade_log(self, limit: int | None = None) -> list[dict]:
        self._backfill_trade_log()
        self._reconcile_trade_log()
        return [with_summary(row) for row in self.store.trade_events(limit=limit)]

    def _reconcile_trade_log(self) -> None:
        """Insert one increase or reduce when the open coin count and the log disagree."""
        try:
            logged = self.store.trade_events()
        except Exception:
            return
        extra = []
        for pos in self._reported_positions():
            bot = self.bots.get(pos["bot"])
            orders = getattr(bot, "paper_orders", []) if bot is not None else []
            item = dict(pos)
            item["resized_at"] = later_resize_date(orders, pos["symbol"], logged, pos["bot"], pos.get("side") or "long")
            event = reconcile_size_event(item, logged)
            if event:
                extra.append(event)
                logged.append(event)
        if extra:
            self.store.append_trade_events(extra)

    def _reported_positions(self) -> list[dict]:
        """The same coin amounts the status page shows."""
        self._refresh_marks()
        rows, _unrealized = self._weight_positions()
        service = getattr(self, "meme_sniper", None)
        if service is not None:
            try:
                rows.extend(service.dashboard_positions())
            except Exception as exc:
                logger.warning("meme_sniper_reconcile_failed", error=str(exc))
        return rows

    def get_trade_log(self) -> dict:
        return {"trades": self.trade_log(limit=None)}

    def _research_summary(self) -> dict:
        saved = self.get_research()
        return {
            "ran_at": saved.get("ran_at"),
            "switched": bool(saved.get("switched")),
            "current_passed": saved.get("current_passed"),
            "mode": saved.get("mode") or self.hyperliquid.mode,
        }

    def get_research(self) -> dict:
        saved = self.store.load_blob("hyperliquid_research")
        if not isinstance(saved, dict):
            return {"ran": False, "rows": [], "switched": False, "current_passed": None}
        return saved

    def get_copy_test(self) -> dict:
        service = getattr(self, "meme_sniper", None)
        book = getattr(service, "copy_book", None) if service is not None else None
        if book is None:
            return {"summary": [], "trades": [], "feed": {"mode": "starting", "connected": False}}
        feed = None
        runner = getattr(service, "copy_runner", None)
        if runner is not None:
            feed = runner.feed.status()
        return book.public_state(feed)

    def _backfill_trade_log(self) -> None:
        """An open position with no fill row gets one open event so the log is not blank."""
        try:
            existing = {(row["bot"], row["symbol"]) for row in self.store.trade_events()}
        except Exception:
            return
        events = []
        for name, bot in self.bots.items():
            if not hasattr(bot, "_position_rows"):
                continue
            opened_on: dict[str, str] = {}
            for order in getattr(bot, "paper_orders", []) or []:
                symbol = str(order.get("symbol") or "")
                if symbol and symbol not in opened_on and order.get("date"):
                    opened_on[symbol] = str(order["date"])
            for pos in bot._position_rows():
                symbol = str(pos.get("symbol") or "")
                if not symbol or (name, symbol) in existing:
                    continue
                event = backfill_open_event(
                    bot=name,
                    symbol=symbol,
                    side=str(pos.get("side") or "long"),
                    amount=float(pos.get("amount") or 0),
                    entry_price=pos.get("entry_price"),
                    opened_at=opened_on.get(symbol),
                )
                if event:
                    events.append(event)
                    existing.add((name, symbol))
        service = getattr(self, "meme_sniper", None)
        sniper = getattr(service, "sniper", None) if service is not None else None
        risk = getattr(sniper, "risk", None) if sniper is not None else None
        if risk is not None:
            for pos in risk.positions.values():
                if ("meme_sniper", pos.symbol) in existing:
                    continue
                opened = pos.entry_time.isoformat() if getattr(pos, "entry_time", None) else None
                event = backfill_open_event(
                    bot="meme_sniper",
                    symbol=pos.symbol,
                    side="long",
                    amount=float(pos.amount),
                    entry_price=pos.entry_price,
                    opened_at=opened,
                )
                if event:
                    events.append(event)
                    existing.add(("meme_sniper", pos.symbol))
        if events:
            self.store.append_trade_events(events)

    def _reported_mode(self) -> str:
        """mock and demo still paper-trade. The badge should not say MOCK."""
        raw = (self.settings.trading_mode or "paper").lower()
        if raw in ("", "paper", "mock", "demo"):
            return "paper"
        return raw

    def _ensure_runtime_state(self) -> None:
        if getattr(self, "_runtime_ready", False):
            return
        self._runtime_ready = True
        self._restore_baseline()
        self._restore_marks()
        self._migrate_realized_pnl()
        self._migrate_meme_prices()
        self._rebase_saved_daily_open()
        self._rebase_meme_daily_open()

    def _account_already_running(self) -> bool:
        if self.store is None:
            return False
        for name in ("hyperliquid_desk", "portfolio_guard", "risk"):
            blob = self.store.load_blob(name)
            if isinstance(blob, dict) and blob:
                return True
        return False

    def _restore_baseline(self) -> None:
        saved = self.store.load_blob("daily_baseline") if self.store is not None else None
        if isinstance(saved, dict) and saved.get("day") and saved.get("open_equity") is not None:
            self._pnl_day = str(saved["day"])
            self._pnl_open = float(saved["open_equity"])
            if saved.get("last_marked") is not None:
                try:
                    marked = float(saved["last_marked"])
                except (TypeError, ValueError):
                    marked = 0.0
                if marked > 0:
                    self._last_marked = marked
            return
        from datetime import datetime, timezone

        today = datetime.now(timezone.utc).date().isoformat()
        if today in KNOWN_DAY_OPEN and self._account_already_running():
            self._pnl_day = today
            self._pnl_open = float(KNOWN_DAY_OPEN[today])
            self._save_baseline()

    def _save_baseline(self) -> None:
        if self.store is None or getattr(self, "_pnl_open", None) is None:
            return
        payload = {
            "day": self._pnl_day,
            "open_equity": round(float(self._pnl_open), 2),
            "trade_log_basis": True,
        }
        last_marked = getattr(self, "_last_marked", None)
        if last_marked is not None:
            payload["last_marked"] = round(float(last_marked), 2)
        if payload == getattr(self, "_baseline_saved", None):
            return
        self._baseline_saved = payload
        self.store.save_blob("daily_baseline", payload)

    def _rebase_meme_daily_open(self) -> None:
        """Take bogus meme profits out of today's open, once.

        Those fills were booked on an earlier day, so removing them is not
        today's loss. Leaving them in the open would show a huge down day and
        could trip the daily loss halt.
        """
        if self.store is None:
            return
        saved = self.store.load_blob("daily_baseline")
        if not isinstance(saved, dict) or saved.get("open_equity") is None or not saved.get("day"):
            return
        migration = self.store.load_blob("meme_price_migration")
        if not isinstance(migration, dict) or migration.get("daily_open_adjusted"):
            return
        day = str(saved["day"])
        delta = 0.0
        found = False
        for row in (migration.get("events") or {}).values():
            if not isinstance(row, dict) or not row.get("corrected"):
                continue
            found = True
            if str(row.get("recorded_at") or "")[:10] >= day:
                continue
            try:
                delta += float(row["corrected"]["realized_pnl"]) - float(row.get("original_pnl") or 0)
            except (TypeError, ValueError):
                continue
        if not found:
            return
        payload = {
            "day": day,
            "open_equity": round(float(saved["open_equity"]) + delta, 2),
            "trade_log_basis": True,
        }
        if saved.get("last_marked") is not None:
            payload["last_marked"] = saved["last_marked"]
        elif getattr(self, "_last_marked", None) is not None:
            payload["last_marked"] = round(float(self._last_marked), 2)
        self._pnl_day = day
        self._pnl_open = float(payload["open_equity"])
        self._baseline_saved = payload
        self.store.save_blob("daily_baseline", payload)
        migration["daily_open_adjusted"] = True
        migration["daily_open_delta"] = round(delta, 2)
        self.store.save_blob("meme_price_migration", migration)

    def _restore_marks(self) -> None:
        from datetime import datetime, timezone

        from core.live_prices import restore_marks

        saved = self.store.load_blob("live_marks") if self.store is not None else None
        if not isinstance(saved, dict):
            return
        restore_marks(saved)
        for coin, row in (saved.get("coins") or {}).items():
            try:
                price = float(row.get("price") or 0)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            stamp = row.get("at")
            moment = None
            if isinstance(stamp, (int, float)):
                moment = datetime.fromtimestamp(float(stamp), timezone.utc)
            self.hyperliquid.last_quotes[coin] = {
                "mid": price,
                "funding": float(row.get("funding") or 0),
                "at": moment,
                "stale": True,
            }

    def _save_marks(self) -> None:
        from core.live_prices import export_marks

        if self.store is None:
            return
        payload = export_marks()
        brief = {coin: row.get("price") for coin, row in (payload.get("coins") or {}).items()}
        if not brief or brief == getattr(self, "_marks_saved", None):
            return
        self._marks_saved = brief
        self.store.save_blob("live_marks", payload)

    def _sync_guard(self, marked_equity: float | None = None) -> None:
        equity = self.initial_equity if marked_equity is None else float(marked_equity)
        if equity <= 0:
            return
        if self.guard.peak <= 0:
            self.guard.peak = max(float(self.initial_equity), equity)
        change = equity - float(self.initial_equity)
        self.guard.note_account(equity, change)
        if marked_equity is not None:
            self._rebase_peak_once(equity)
        if self.risk is not None:
            self.risk.equity = equity
            self.risk.peak_equity = max(float(self.risk.peak_equity), float(self.initial_equity), equity)
            self.risk.daily_pnl = self._daily_pnl(equity)
        if marked_equity is not None:
            self._rebase_meme_peak(equity)
        self._save_risk_state()

    def _save_risk_state(self) -> None:
        """Write the peak, the pause list, and the day open. Skip when nothing changed."""
        if self.store is None:
            return
        import time

        now = time.time()
        guard_state = self.guard.export_state()
        if guard_state != getattr(self, "_guard_saved", None):
            self._guard_saved = guard_state
            self.store.save_blob("portfolio_guard", guard_state)
        if self.risk is None:
            return
        peak = round(float(self.risk.peak_equity), 2)
        halted = bool(self.risk.halted)
        due = now - float(getattr(self, "_risk_saved_at", 0) or 0) >= 60
        if due or peak != getattr(self, "_saved_peak", None) or halted != getattr(self, "_saved_halt", None):
            self._saved_peak = peak
            self._saved_halt = halted
            self._risk_saved_at = now
            self.store.save_blob("risk", self.risk.export_state())

    def _previous_close_equity(self, today: str) -> float:
        """Equity to measure today from: last mark, yesterday's close, then realized history."""
        last = getattr(self, "_last_marked", None)
        if last is not None:
            try:
                marked = float(last)
            except (TypeError, ValueError):
                marked = 0.0
            if marked > 0:
                return marked
        saved = self.store.load_blob("daily_baseline") if self.store is not None else None
        if isinstance(saved, dict) and saved.get("last_marked") is not None:
            try:
                marked = float(saved["last_marked"])
            except (TypeError, ValueError):
                marked = 0.0
            if marked > 0:
                return marked
        prior_snapshot = None
        try:
            rows = self.store.equity_rows() if self.store is not None else []
        except Exception:
            rows = []
        for row in rows:
            if str(row.get("scope") or "") != "account":
                continue
            stamp = str(row.get("recorded_at") or "")
            if not stamp or stamp[:10] >= today:
                continue
            try:
                level = float(row.get("equity") or 0)
            except (TypeError, ValueError):
                continue
            if level > 0:
                prior_snapshot = level
        if prior_snapshot is not None:
            return prior_snapshot
        realized = 0.0
        found_prior = False
        try:
            events = self.store.trade_events() if self.store is not None else []
        except Exception:
            events = []
        for event in events:
            if event.get("action") not in ("close", "reduce"):
                continue
            if event.get("realized_pnl") is None:
                continue
            day = str(event.get("recorded_at") or "")[:10]
            if day and day < today:
                realized += float(event["realized_pnl"])
                found_prior = True
        if found_prior:
            return float(self.initial_equity) + realized
        saved_day = str((saved or {}).get("day") or "") if isinstance(saved, dict) else ""
        if saved_day and saved_day < today and self.risk is not None:
            try:
                equity = float(self.risk.equity or 0)
            except (TypeError, ValueError):
                equity = 0.0
            if equity > 0:
                return equity
        return float(self.initial_equity)

    def _open_reset_to_initial(self, today: str) -> bool:
        """True when today's stored open is the original $10,000 despite earlier trading."""
        if getattr(self, "_pnl_open", None) is None:
            return False
        if abs(float(self._pnl_open) - float(self.initial_equity)) > 0.02:
            return False
        if today in KNOWN_DAY_OPEN:
            return False
        try:
            events = self.store.trade_events() if self.store is not None else []
        except Exception:
            events = []
        for event in events:
            if event.get("action") not in ("close", "reduce"):
                continue
            if event.get("realized_pnl") is None:
                continue
            day = str(event.get("recorded_at") or "")[:10]
            if day and day < today:
                return True
        return False

    def _daily_pnl(self, marked_equity: float) -> float:
        from datetime import datetime, timezone

        self._ensure_runtime_state()
        today = datetime.now(timezone.utc).date().isoformat()
        rolled = getattr(self, "_pnl_day", None) != today or getattr(self, "_pnl_open", None) is None
        if rolled or self._open_reset_to_initial(today):
            previous = self._previous_close_equity(today)
            self._pnl_day = today
            self._pnl_open = round(float(previous), 2)
        self._last_marked = float(marked_equity)
        self._save_baseline()
        return float(marked_equity) - float(self._pnl_open)

    def _sniper_settings(self) -> tuple[bool, float]:
        from meme_sniper.core.settings import meme_sniper_enabled

        section = self.cfg.meme_sniper or {}
        enabled = True
        share = 0.20
        if isinstance(section, dict):
            enabled = bool(section.get("enabled", True))
            share = section.get("portfolio_share", 0.20)
        return meme_sniper_enabled(enabled), share

    def allocation_rows(self) -> list[dict]:
        enabled, share = self._sniper_settings()
        return portfolio_allocations(
            self.initial_equity,
            self.cfg.capital_allocation,
            sniper_share=share,
            sniper_enabled=enabled,
        )

    def _allocation_map(self) -> dict[str, float]:
        return {row["key"]: float(row["usd"]) for row in self.allocation_rows()}

    def _allocation_for_status(self) -> list[dict]:
        return [
            {
                "key": row["key"],
                "name": row["name"],
                "pct": round(float(row["pct"]), 1),
                "usd": round(float(row["usd"]), 2),
            }
            for row in self.allocation_rows()
        ]

    def _closed_for_reports(self) -> list[dict]:
        """Closed paper results from the trade log, plus any older in-memory trades."""
        combined: list[dict] = []

        def add(bot: str, symbol: str, pnl: float, closed_at) -> None:
            if hasattr(closed_at, "isoformat"):
                closed_at = closed_at.isoformat()
            stamp = str(closed_at or "")
            amount = float(pnl)
            for existing in combined:
                if (
                    existing["bot"] == bot
                    and existing["symbol"] == symbol
                    and abs(existing["pnl"] - amount) < 0.05
                    and existing["closed_at"][:16] == stamp[:16]
                ):
                    return
            combined.append({"bot": bot, "symbol": symbol, "pnl": amount, "closed_at": stamp})

        if self.store is not None:
            try:
                for event in self.store.trade_events():
                    if event.get("action") not in ("close", "reduce"):
                        continue
                    if event.get("realized_pnl") is None:
                        continue
                    add(str(event.get("bot") or ""), str(event.get("symbol") or ""), float(event["realized_pnl"]), event.get("recorded_at"))
            except Exception as exc:
                logger.warning("trade_log_performance_failed", error=str(exc))
        if self.risk:
            for trade in list(self.risk.closed_trades):
                add(trade.bot_name, trade.symbol, trade.pnl, trade.closed_at)
        service = getattr(self, "meme_sniper", None)
        if service is not None:
            try:
                for trade in list(service.sniper.risk.closed_trades):
                    add("meme_sniper", trade.symbol, trade.pnl, trade.closed_at)
            except Exception as exc:
                logger.warning("meme_sniper_performance_failed", error=str(exc))
        return combined

    def _bot_unrealized(self, bot: Any) -> float:
        equity = float(getattr(bot, "allocated_equity", 0) or getattr(bot, "equity", 0) or 0)
        total = 0.0
        for symbol, weight in (getattr(bot, "weights", {}) or {}).items():
            if abs(weight) <= 1e-9 or equity <= 0:
                continue
            mark_row = live_quote(symbol)
            mark = mark_row.get("price")
            if not mark or float(mark) <= 0:
                continue
            entry = (getattr(bot, "entry_prices", {}) or {}).get(symbol)
            if not entry or float(entry) <= 0:
                continue
            sized = coin_position(weight, equity, float(entry))
            total += unrealized_pnl(sized["amount"], float(entry), float(mark))
        return total

    def _ensemble_cost_rate(self) -> float:
        """Fee plus slippage for one side. Profit-lock exits pay the same cost as a daily close."""
        bot = self.bots.get("ensemble_trend")
        params = getattr(bot, "_params", None)
        if callable(params):
            try:
                return float(params().cost)
            except Exception:
                pass
        from core.config import load_bot_config

        raw = load_bot_config("config/ensemble_trend.yaml").parameters or {}
        return float(raw.get("fee_rate", 0.001)) + float(raw.get("slippage_rate", 0.001))

    def _migrate_realized_pnl(self) -> None:
        if self.store is None:
            return
        try:
            migrate_realized_pnl(self.store, self._ensemble_cost_rate())
        except Exception as exc:
            logger.warning("realized_pnl_migration_failed", error=str(exc))

    def _rebase_saved_daily_open(self) -> None:
        """The stored day-open used the old equity, which omitted trend closes.

        Adds trend P&L booked before that day, once. Today's closes stay in today's P&L.
        """
        if self.store is None:
            return
        saved = self.store.load_blob("daily_baseline")
        if not isinstance(saved, dict) or saved.get("trade_log_basis"):
            return
        if saved.get("open_equity") is None or not saved.get("day"):
            return
        day = str(saved["day"])
        extra = 0.0
        try:
            events = self.store.trade_events()
        except Exception:
            events = []
        for event in events:
            if event.get("bot") != "ensemble_trend":
                continue
            if event.get("action") not in ("close", "reduce"):
                continue
            if event.get("realized_pnl") is None:
                continue
            if str(event.get("recorded_at") or "")[:10] >= day:
                continue
            extra += float(event["realized_pnl"])
        payload = {
            "day": day,
            "open_equity": round(float(saved["open_equity"]) + extra, 2),
            "trade_log_basis": True,
        }
        if saved.get("last_marked") is not None:
            payload["last_marked"] = saved["last_marked"]
        elif getattr(self, "_last_marked", None) is not None:
            payload["last_marked"] = round(float(self._last_marked), 2)
        self._pnl_day = day
        self._pnl_open = float(payload["open_equity"])
        self._baseline_saved = payload
        self.store.save_blob("daily_baseline", payload)

    def _rebase_peak_once(self, equity: float) -> None:
        """Keep the marked high-water mark when the corrected book is still near it.

        Bar-by-bar account history is not stored. The persisted peak is the best
        high of the old mark-to-market equity. Closed trend gains were missing
        from equity, not from that high. If that peak would still cut size in
        half after the correction, it is not a usable high, so the peak becomes
        the corrected equity instead.
        """
        if self.store is None or equity <= 0:
            return
        saved = self.store.load_blob("equity_peak_basis")
        if isinstance(saved, dict) and int(saved.get("version") or 0) >= 1:
            return
        previous = float(self.guard.peak or 0)
        chosen = max(previous, float(equity))
        drop = (chosen - float(equity)) / chosen if chosen > 0 else 0.0
        if drop >= 0.10:
            chosen = float(equity)
            note = (
                "Peak set to corrected equity. The stored peak still implied a 10% drop, "
                "and the old equity curve cannot be rebuilt bar by bar."
            )
        else:
            note = (
                "Kept the persisted peak. It is the high of marked equity. "
                "Corrected equity puts closed trend gains back, so the drop from this peak is the real one."
            )
        self.guard.peak = chosen
        if self.risk is not None and float(self.risk.peak_equity) > chosen:
            self.risk.peak_equity = chosen
        self.store.save_blob(
            "equity_peak_basis",
            {
                "version": 1,
                "peak": round(chosen, 2),
                "equity": round(float(equity), 2),
                "previous_peak": round(previous, 2),
                "note": note,
            },
        )

    def _meme_exit_cost(self) -> float:
        """Scanner fee plus slippage. Corrected meme sells pay this once."""
        try:
            from meme_sniper.core.settings import load_sniper_config

            scanner = load_sniper_config().get("scanner") or {}
            return float(scanner.get("cost_rate", 0.02))
        except Exception:
            return 0.02

    def _migrate_meme_prices(self) -> None:
        """Reprice meme exits that jumped more than 20x, then reload the sniper book."""
        if self.store is None:
            return
        from core.meme_price_fix import migrate_meme_prices, reconcile_sniper_cash

        try:
            migrate_meme_prices(self.store, cost_rate=self._meme_exit_cost())
        except Exception as exc:
            logger.warning("meme_price_migration_failed", error=str(exc))
            return
        try:
            initial = float(self._allocation_map().get("meme_sniper") or 200.0)
            reconcile_sniper_cash(self.store, initial_capital=initial)
        except Exception as exc:
            logger.warning("sniper_cash_reconcile_failed", error=str(exc))
        service = getattr(self, "meme_sniper", None)
        if service is None:
            return
        saved = self.store.load_blob("meme_sniper")
        if not isinstance(saved, dict) or not isinstance(saved.get("risk"), dict):
            return
        try:
            service.sniper.risk.restore(saved["risk"])
            service._remember_sniper_book()
        except Exception as exc:
            logger.warning("meme_price_reload_failed", error=str(exc))

    def _rebase_meme_peak(self, equity: float) -> None:
        """Set the high-water mark from the corrected account history.

        Realized closes miss mark-to-market highs. Snapshots and the recorded
        5 Dec levels are included. Fake meme profit is removed only from points
        after those fills. A real earlier high is never lowered, and a peak that
        is just the fake profit is not kept. Running this again does not move
        the peak down.
        """
        if self.store is None or equity <= 0:
            return
        saved = self.store.load_blob("equity_peak_basis")
        if isinstance(saved, dict) and int(saved.get("version") or 0) >= 3:
            self._apply_owner_peak()
            return
        migration = self.store.load_blob("meme_price_migration")
        corrected = []
        if isinstance(migration, dict):
            corrected = [
                row
                for row in (migration.get("events") or {}).values()
                if isinstance(row, dict) and row.get("corrected")
            ]
        if not corrected:
            return
        from core.meme_price_fix import choose_drawdown_peak, corrected_account_points, fake_pnl_total

        try:
            snapshots = self.store.equity_rows()
        except Exception:
            snapshots = []
        honest_points = corrected_account_points(
            self.store.trade_events(),
            self.initial_equity,
            snapshots,
            list(RECORDED_ACCOUNT_LEVELS),
            corrected,
            current_equity=float(equity),
        )
        honest = max(honest_points) if honest_points else float(equity)
        fake = fake_pnl_total(corrected)
        stored = [float(self.guard.peak or 0)]
        if self.risk is not None:
            stored.append(float(self.risk.peak_equity or 0))
        if isinstance(saved, dict):
            stored.append(float(saved.get("peak") or 0))
            stored.append(float(saved.get("previous_peak") or 0))
        chosen = max(choose_drawdown_peak(honest, stored, fake), honest, float(equity))
        previous = float(self.guard.peak or 0)
        self.guard.peak = chosen
        self.guard.equity = float(equity)
        if self.risk is not None:
            self.risk.peak_equity = chosen
            self.risk.equity = float(equity)
        scopes = sorted({str(row.get("scope") or "") for row in snapshots if isinstance(row, dict)})
        self.store.save_blob(
            "equity_peak_basis",
            {
                "version": 3,
                "peak": round(chosen, 2),
                "equity": round(float(equity), 2),
                "previous_peak": round(previous, 2),
                "honest_peak": round(honest, 2),
                "scopes": scopes,
                "note": (
                    "Peak is the max of the corrected account history: realized closes, "
                    "account equity snapshots with fake meme profit removed only after those fills, "
                    "and the recorded 5 Dec account levels ($10,759 and the $10,704 day open). "
                    "Bot bankroll rows are not the account. No bar-by-bar account series was stored, "
                    "so a later mark high that lived only in the old guard peak cannot be rebuilt "
                    "once that peak was replaced. A fake meme high is not used. "
                    "This step does not lower a real peak."
                ),
            },
        )
        self._guard_saved = None
        self._saved_peak = None
        self._apply_owner_peak()

    def _apply_owner_peak(self) -> None:
        """Raise the peak to the owner-approved 7 Dec 2026 high, once.

        On 7 Dec 2026 the live dashboard showed equity about $10,551 at 3.7%
        drawdown, so the high-water mark was $10,957. The owner approved that
        figure. It only raises the peak. The correction rule from the history
        repair still refuses to lower a real high.
        """
        if self.store is None:
            return
        saved = self.store.load_blob("equity_peak_basis")
        if not isinstance(saved, dict) or int(saved.get("version") or 0) < 3:
            return
        if saved.get("owner_peak_applied"):
            return
        if float(self.guard.peak or 0) < OWNER_APPROVED_PEAK:
            self.guard.peak = OWNER_APPROVED_PEAK
        if self.risk is not None and float(self.risk.peak_equity or 0) < OWNER_APPROVED_PEAK:
            self.risk.peak_equity = OWNER_APPROVED_PEAK
        updated = dict(saved)
        updated["owner_peak_applied"] = True
        updated["owner_peak"] = OWNER_APPROVED_PEAK
        updated["peak"] = round(max(float(updated.get("peak") or 0), float(self.guard.peak or 0)), 2)
        updated["owner_peak_source"] = (
            "Owner-approved manual value. On 7 Dec 2026 the live dashboard showed "
            "equity about $10,551 at 3.7% drawdown, so the high-water mark was $10,957."
        )
        self.store.save_blob("equity_peak_basis", updated)
        self._guard_saved = None
        self._saved_peak = None

    def _sniper_open_pnl(self, combined: list[dict]) -> float:
        """Open sniper P&L. Closed sniper trades are already in the trade log."""
        service = getattr(self, "meme_sniper", None)
        risk = getattr(getattr(service, "sniper", None), "risk", None)
        if risk is None:
            return 0.0
        total = float(risk.capital) - float(risk.initial_capital)
        logged = sum(float(item["pnl"]) for item in combined if item.get("bot") == "meme_sniper")
        return total - logged

    def _marked_books(self) -> tuple[list[dict], list[dict], float]:
        """Bot reports and the one account equity both pages show."""
        rows = self.allocation_rows()
        grouped: dict[str, list[dict]] = {row["key"]: [] for row in rows}
        combined = self._closed_for_reports()
        for item in combined:
            grouped.setdefault(item["bot"], []).append(item)

        starts = {row["key"]: float(row["usd"]) for row in rows}
        service = getattr(self, "meme_sniper", None)
        if service is not None:
            try:
                starts["meme_sniper"] = float(service.sniper.risk.initial_capital)
            except Exception:
                pass
        for name, bot in self.bots.items():
            allocated = getattr(bot, "allocated_equity", None)
            if allocated is not None and name in starts:
                starts[name] = float(allocated)

        bots = []
        for row in rows:
            report = summarize(row["name"], starts.get(row["key"], row["usd"]), grouped.get(row["key"], []))
            report["key"] = row["key"]
            report["allocation_pct"] = round(float(row["pct"]), 1)
            bots.append(report)
        desk = getattr(self, "hyperliquid", None)
        if desk is not None:
            desk.apply_top_ups()
        # The original $1,000 slice is inside the $10,000 account. A later deposit
        # is new capital, so the headline only picks up the desk's trading P&L.
        desk_live = desk is not None and (
            desk.positions or desk.closed or abs(desk.cash - desk.contributed) > 0.01
        )
        if desk_live:
            for report in bots:
                if report["key"] != "hyperliquid":
                    continue
                equity = desk.mark_equity()
                pnl = equity - float(desk.contributed)
                report["equity"] = round(equity, 2)
                report["total_pnl"] = round(pnl, 2)
                report["starting_equity"] = round(float(desk.contributed), 2)
        for report in bots:
            if report["key"] == "hyperliquid":
                continue
            if report["key"] == "meme_sniper":
                extra = self._sniper_open_pnl(combined)
            else:
                bot = self.bots.get(report["key"])
                extra = 0.0 if bot is None else self._bot_unrealized(bot)
            if abs(extra) >= 0.005:
                report["equity"] = round(float(report["equity"]) + extra, 2)
                report["total_pnl"] = round(float(report["equity"]) - float(report["starting_equity"]), 2)
        marked = round(
            self.initial_equity + sum(float(report["equity"]) - float(report["starting_equity"]) for report in bots),
            2,
        )
        return bots, combined, marked

    def get_performance(self) -> dict:
        """Closed-trade results for the performance page."""
        self._ensure_runtime_state()
        self._refresh_marks()
        self._weight_positions()
        rows = self.allocation_rows()
        bots, combined, marked = self._marked_books()
        portfolio = summarize("Whole portfolio", self.initial_equity, combined)
        portfolio["equity"] = marked
        portfolio["total_pnl"] = round(marked - self.initial_equity, 2)
        sniper_pct = next((row["pct"] for row in rows if row["key"] == "meme_sniper"), 0.0)
        from backtest.harness import load_report

        backtests = load_report() or {}
        self._sync_guard(marked)
        return {
            "mode": "paper",
            "portfolio": portfolio,
            "bots": bots,
            "allocation": self._allocation_for_status(),
            "sniper_share_pct": round(float(sniper_pct), 1),
            "note": (
                "Win rate and profit count closed paper trades only. "
                "A trade that is still open is not a win or a loss yet. "
                f"The meme sniper is set to {float(sniper_pct):.1f}% of the account."
            ),
            "backtests": backtests.get("strategies", []),
            "backtest_note": backtests.get("method", ""),
            "leverage_comparison": backtests.get("leverage_comparison"),
            "shorts_comparison": backtests.get("shorts_comparison"),
            "calendar": calendar_pnl(combined, bots=[(row["key"], row["name"]) for row in rows]),
            "risk_guard": self.guard.status(),
            "reality_check": self.reality_check(),
        }

    def reality_check(self) -> dict:
        """Compare marked paper results with the backtest. This does not trade."""
        from backtest.reality import judge_drift

        points = []
        if self.store is not None and self.store.enabled:
            points = self.store.equity_history("ensemble_trend")
        if len(points) < 2:
            return judge_drift(None, None, len(points))
        start = float(points[0]["equity"])
        end = float(points[-1]["equity"])
        live = None if start == 0 else (end / start - 1.0) * 100.0
        # The saved backtest is the expectation until a same-window rerun is stored.
        expected = None
        blob = self.store.load_blob("reality_backtest_return_pct")
        if isinstance(blob, dict) and blob.get("return_pct") is not None:
            expected = float(blob["return_pct"])
        return judge_drift(live, expected, len(points))

    def _calendar(self) -> dict:
        bots = [(row["key"], row["name"]) for row in self.allocation_rows()]
        return calendar_pnl(self._closed_for_reports(), bots=bots)

    def _sniper_status(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "mode": "paper",
            "enabled": False,
            "capital": None,
            "daily_pnl": None,
            "tracked_wallets": [],
            "disabled_wallets": [],
            "last_error": None,
            "rpc": None,
            "helius": False,
            "rejections": [],
            "scanner": {"enabled": False, "candidates": [], "rejections": []},
            "copy_test": {"enabled": True, "live_copy": False, "wallets": [], "feed": {"mode": "starting", "connected": False}},
            "copying": [],
        }
        try:
            from meme_sniper.core.wallet_copy import TRACKED_WALLETS
            summary["tracked_wallets"] = [wallet.name for wallet in TRACKED_WALLETS if wallet.enabled]
            summary["disabled_wallets"] = [wallet.name for wallet in TRACKED_WALLETS if not wallet.enabled]
        except Exception as exc:
            summary["last_error"] = str(exc)
            return summary
        service = getattr(self, "meme_sniper", None)
        if service is not None:
            try:
                summary.update(service.status_summary())
            except Exception as exc:
                summary["last_error"] = str(exc)
        return summary

    async def _start_meme_sniper(self) -> None:
        from meme_sniper.core.service import MemeSniperService
        from meme_sniper.core.settings import load_sniper_config, meme_sniper_enabled

        section = self.cfg.meme_sniper or {}
        enabled = True
        config_file = "meme_sniper/config.yaml"
        if isinstance(section, dict):
            enabled = bool(section.get("enabled", True))
            config_file = section.get("config_file", config_file)
        if not meme_sniper_enabled(enabled):
            logger.info("meme_sniper_disabled")
            return
        config = load_sniper_config(config_file)
        allocated = self._allocation_map().get("meme_sniper", 0.0)
        _enabled, share = self._sniper_settings()
        config = scale_sniper_config(config, allocated, share)
        service = MemeSniperService(config)
        service.store = self.store
        saved_sniper = self.store.load_blob("meme_sniper")
        service.restore_state(saved_sniper if isinstance(saved_sniper, dict) else None)
        service.use_allocated_capital()
        self.meme_sniper = service
        self._migrate_meme_prices()
        service._persist()
        logger.info(
            "meme_sniper_allocation",
            usd=round(allocated, 2),
            max_position=config["capital"]["max_position_usd"],
            daily_loss=config["capital"]["daily_loss_limit_usd"],
            max_positions=config["capital"]["max_open_positions"],
        )
        adapter = _MemeSniperAdapter(service)
        self.bots["meme_sniper"] = adapter
        await adapter.start()
        logger.info("meme_sniper_started", mode="paper")

    def _open_store(self) -> StateStore:
        import os

        url = (os.getenv("DATABASE_URL") or "").strip()
        try:
            store = StateStore.from_env()
            logger.info("state_store_ready", mode=store.mode)
            return store
        except Exception as exc:
            logger.exception("state_store_failed", error=str(exc))
            # A configured Postgres database must not be replaced by empty memory.
            if url.startswith("postgres://") or url.startswith("postgresql://"):
                raise
            return StateStore.local()

    def touch_heartbeat(self) -> None:
        """Record that the web process answered. This does not place a trade."""
        self.store.touch_heartbeat()

    def database_ok(self) -> bool:
        """Cheap check used by /health. A dropped connection is reopened here."""
        store = self.store
        if store is None or not hasattr(store, "ping"):
            return True
        return bool(store.ping())

    def _sync_control_bot(self, bot_name: str, action: str) -> dict[str, Any]:
        """Called from the dashboard HTTP thread – schedule coroutine on the main loop."""
        if not self._loop:
            return {"ok": False, "error": "Event loop not ready"}

        future = asyncio.run_coroutine_threadsafe(
            self.control_bot(bot_name, action),
            self._loop,
        )
        try:
            return future.result(timeout=10)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def control_bot(self, bot_name: str, action: str) -> dict[str, Any]:
        """Start or stop one bot (or all)."""
        action = action.lower()
        if action not in ("start", "stop"):
            return {"ok": False, "error": f"Unknown action: {action}"}

        targets = []
        if bot_name == "all":
            targets = list(self.bots.values())
        elif bot_name in self.bots:
            targets = [self.bots[bot_name]]
        else:
            return {"ok": False, "error": f"Unknown bot: {bot_name}"}

        for bot in targets:
            if action == "start":
                if not bot.running:
                    await bot.start()
                    logger.info("bot_started_via_dashboard", bot=bot.name)
            else:
                if bot.running:
                    await bot.stop()
                    logger.info("bot_stopped_via_dashboard", bot=bot.name)

        return {"ok": True, "action": action, "bot": bot_name}

    async def _monitor_loop(self) -> None:
        while True:
            try:
                self._ensure_hyperliquid_task()
                if self.risk:
                    self.metrics.set_equity(self.risk.equity, scope="total")
                    self.metrics.set_drawdown(self.risk.current_drawdown_pct, scope="total")
                    self.metrics.set_open_positions(len(self.risk.positions), scope="total")
                    if self.risk.halted:
                        logger.critical("portfolio_halted", reason=self.risk.halt_reason)
                        await self.telegram.notify_status(
                            "PORTFOLIO HALTED",
                            self.risk.halt_reason or "Unknown reason",
                        )
                        for bot in self.bots.values():
                            await bot.stop()
                        break
            except Exception as exc:
                logger.exception("monitor_error", error=str(exc))
            logger.info("memory_rss_mb", rss_mb=rss_mb())
            await asyncio.sleep(30)
