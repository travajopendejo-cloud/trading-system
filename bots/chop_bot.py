"""Paper-only chop bot. It is off because the backtest failed. No leverage."""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


class ChopBot:
    def __init__(self, config, allocated_equity: float, trading_mode: str = "paper") -> None:
        self.config = config
        self.name = config.name
        self.allocated_equity = float(allocated_equity)
        self.equity = float(allocated_equity)
        self.trading_mode = "paper"
        self.max_gross = 1.0
        if str(trading_mode).lower() != "paper":
            logger.warning("Chop bot refused live mode (%s). Staying on paper.", trading_mode)
        self.running = False
        self.status_note = "Off. The chop backtest lost the holdout year and its long-window Sharpe was 0.09."
        self._task: asyncio.Task | None = None

    @classmethod
    def from_config(cls, config, exchange, risk_manager, metrics, telegram, allocated_equity, trading_mode="paper"):
        del exchange, risk_manager, metrics, telegram
        return cls(config, allocated_equity, trading_mode)

    async def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(60 * 60)
            except asyncio.CancelledError:
                raise
