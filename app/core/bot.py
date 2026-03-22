"""TradingBot — background loop, start/stop, status, SL/TP enforcement."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.config import Settings
from app.core.exchange import HyperliquidClient
from app.core.risk import RiskManager
from app.strategies.base import BaseStrategy, SignalType

logger = logging.getLogger(__name__)


class TradingBot:
    """Background trading loop with SL/TP enforcement and daily PnL reset."""

    def __init__(
        self,
        exchange: HyperliquidClient,
        strategy: BaseStrategy,
        settings: Optional[Settings] = None,
    ) -> None:
        self.exchange = exchange
        self.strategy = strategy
        self.settings = settings or Settings()
        self._running = False
        self._task: Optional[asyncio.Task[None]] = None
        self._last_heartbeat: Optional[datetime] = None
        self._last_error: Optional[str] = None
        self._started_at: Optional[datetime] = None
        self._risk = RiskManager(self.settings)

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def last_heartbeat(self) -> Optional[datetime]:
        return self._last_heartbeat

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    @property
    def uptime_seconds(self) -> Optional[float]:
        if self._started_at is None:
            return None
        return (datetime.now(timezone.utc) - self._started_at).total_seconds()

    async def start(self, interval: int = 60) -> None:
        """Start the background trading loop."""
        if self._running:
            return
        self._running = True
        self._started_at = datetime.now(timezone.utc)
        self._last_heartbeat = datetime.now(timezone.utc)
        self._last_error = None
        self._task = asyncio.create_task(self._loop(interval))

    # ── SL/TP helpers ──────────────────────────────────────────────────────────

    async def _store_sltp(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        stop_loss: Optional[float],
        take_profit: Optional[float],
        opened_at: str,
    ) -> None:
        """Persist SL/TP levels for an open position to bot_state."""
        from app.database import set_bot_state

        data: dict[str, Any] = {
            "side": side,
            "entry_price": entry_price,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "opened_at": opened_at,
        }
        await set_bot_state(f"sltp:{symbol}", json.dumps(data))

    async def _clear_sltp(self, symbol: str) -> None:
        from app.database import set_bot_state
        await set_bot_state(f"sltp:{symbol}", "")

    async def _check_exits(self, positions: list[dict], price: float) -> None:
        """
        For each open position that has stored SL/TP levels, fire an exit order
        if the current price has crossed either level.
        Called at the top of every tick, before generating new entry signals.
        """
        from app.database import get_bot_state, insert_trade

        for pos in positions:
            symbol = pos["symbol"]
            raw = await get_bot_state(f"sltp:{symbol}")
            if not raw:
                continue

            try:
                sltp = json.loads(raw)
            except json.JSONDecodeError:
                continue

            stop_loss: Optional[float] = sltp.get("stop_loss")
            take_profit: Optional[float] = sltp.get("take_profit")
            side: str = sltp.get("side", "buy")
            entry_price: float = float(sltp.get("entry_price") or price)

            exit_reason: Optional[str] = None
            if side == "buy":
                if stop_loss and price <= stop_loss:
                    exit_reason = "stop_loss"
                elif take_profit and price >= take_profit:
                    exit_reason = "take_profit"
            elif side == "sell":
                if stop_loss and price >= stop_loss:
                    exit_reason = "stop_loss"
                elif take_profit and price <= take_profit:
                    exit_reason = "take_profit"

            if not exit_reason:
                continue

            exit_side = "sell" if side == "buy" else "buy"
            size = pos["size"]
            logger.info(
                f"{exit_reason.upper()} triggered for {symbol} "
                f"(entry={entry_price:.4f} current={price:.4f} side={side})"
            )

            try:
                await asyncio.to_thread(
                    self.exchange.create_order,
                    symbol,
                    exit_side,
                    size,
                    price=price,
                    dry_run=self.settings.dry_run,
                )

                # PnL: long = (exit - entry) * size, short = (entry - exit) * size
                pnl = (price - entry_price) * size if side == "buy" else (entry_price - price) * size
                now = datetime.now(timezone.utc).isoformat()

                await insert_trade(
                    symbol=symbol,
                    side=exit_side,
                    size=size,
                    strategy=self.strategy.name,
                    opened_at=sltp.get("opened_at", now),
                    entry_price=entry_price,
                    exit_price=price,
                    pnl=round(pnl, 6),
                    exit_reason=exit_reason,
                    is_dry_run=self.settings.dry_run,
                    closed_at=now,
                )

                await self._clear_sltp(symbol)
                logger.info(f"Exit recorded: {exit_reason} {symbol} pnl={pnl:.4f}")

            except Exception as e:
                logger.error(f"Failed to execute {exit_reason} exit for {symbol}: {e}")

    # ── Daily PnL reset ────────────────────────────────────────────────────────

    async def _maybe_reset_daily_pnl(self) -> float:
        """
        Reset daily_pnl to 0 at UTC midnight. Returns the current daily_pnl value
        (post-reset if applicable).
        """
        from app.database import get_bot_state, set_bot_state

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        last_reset = await get_bot_state("daily_pnl_date")

        if last_reset != today:
            await set_bot_state("daily_pnl", "0.0")
            await set_bot_state("daily_pnl_date", today)
            logger.info(f"Daily PnL reset for {today}")
            return 0.0

        raw = await get_bot_state("daily_pnl")
        return float(raw) if raw else 0.0

    # ── Core tick ──────────────────────────────────────────────────────────────

    async def _tick(self) -> None:
        """One loop iteration: exits first, then new entry signal, then risk gate."""
        from app.database import (
            get_bot_state,
            insert_signal,
            insert_trade,
            set_bot_state,
        )

        symbol = self.settings.symbol
        try:
            # 1. Fetch candles
            required = self.strategy.required_candles
            since = (
                int(datetime.now(timezone.utc).timestamp() * 1000)
                - (required + 10) * 60 * 1000
            )
            candles = await asyncio.to_thread(
                self.exchange.fetch_ohlcv,
                symbol,
                "1m",
                required + 5,
                since,
            )
            if len(candles) < required:
                return

            price = candles[-1]["close"] if candles else 0.0

            # 2. Check SL/TP exits for any open positions (before new signals)
            positions = await asyncio.to_thread(self.exchange.get_positions)
            await self._check_exits(positions, price)

            # 3. Reset daily PnL at midnight and fetch current value
            daily_pnl = await self._maybe_reset_daily_pnl()

            # 4. Generate entry signal
            signal = self.strategy.generate_signal(candles)
            balance = await asyncio.to_thread(self.exchange.get_balance)

            equity_peak_str = await get_bot_state("peak_equity")
            equity_peak = float(equity_peak_str) if equity_peak_str else balance

            notional = min(
                balance * self.settings.risk_per_trade,
                self.settings.max_position_size_usd,
            )

            # 5. Risk gate
            approved, risk_reason = self._risk.approve_trade(
                signal,
                balance,
                positions,
                equity_peak=equity_peak,
                daily_pnl=daily_pnl,
                estimated_notional=notional,
            )

            await insert_signal(
                symbol=signal.symbol,
                signal_type=signal.type.value,
                strength=signal.strength,
                reason=signal.reason,
                strategy=self.strategy.name,
                was_executed=(
                    approved
                    and signal.type != SignalType.HOLD
                    and not self.settings.dry_run
                ),
                risk_approved=approved,
                risk_reason=risk_reason if not approved else None,
            )

            # 6. Execute entry if approved
            if signal.type != SignalType.HOLD and approved and not self.settings.dry_run:
                size = notional / price if price else 0
                if size > 0:
                    await asyncio.to_thread(
                        self.exchange.create_order,
                        signal.symbol,
                        "buy" if signal.type == SignalType.BUY else "sell",
                        size,
                        price=price,
                        dry_run=False,
                    )
                    opened_at = datetime.now(timezone.utc).isoformat()
                    entry_side = "buy" if signal.type == SignalType.BUY else "sell"

                    await insert_trade(
                        symbol=signal.symbol,
                        side=entry_side,
                        size=size,
                        strategy=self.strategy.name,
                        opened_at=opened_at,
                        entry_price=price,
                        signal_strength=signal.strength,
                        is_dry_run=False,
                    )

                    # Persist SL/TP so _check_exits can act on them next tick
                    if signal.stop_loss or signal.take_profit:
                        await self._store_sltp(
                            symbol=signal.symbol,
                            side=entry_side,
                            entry_price=price,
                            stop_loss=signal.stop_loss,
                            take_profit=signal.take_profit,
                            opened_at=opened_at,
                        )

            # 7. Update bot state
            now_iso = datetime.now(timezone.utc).isoformat()
            peak = max(balance, equity_peak)
            await set_bot_state("last_heartbeat", now_iso)
            await set_bot_state("active_strategy", self.strategy.name)
            await set_bot_state("is_running", "true")
            await set_bot_state("equity", str(balance))
            await set_bot_state("peak_equity", str(peak))

        except Exception as e:
            self._last_error = str(e)
            await set_bot_state("last_error", str(e))
            logger.error(f"Tick error: {e}")

    async def _loop(self, interval: int) -> None:
        """Run tick, then sleep."""
        while self._running:
            try:
                await self._tick()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._last_error = str(e)
            self._last_heartbeat = datetime.now(timezone.utc)
            if self._running:
                await asyncio.sleep(interval)

    async def stop(self) -> None:
        """Stop the trading loop gracefully."""
        self._running = False
        from app.database import set_bot_state
        await set_bot_state("is_running", "false")
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
