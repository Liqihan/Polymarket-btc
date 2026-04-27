from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import AsyncIterator, Protocol

from strategy import (
    AccountState,
    Action,
    MarketSnapshot,
    Position,
    RiskConfig,
    Side,
    StrategyConfig,
    entry_decision,
    exit_decision,
    recommend_position_size,
)

try:
    import websockets
except Exception:  # pragma: no cover - optional runtime dependency
    websockets = None


class OrderStatus(str, Enum):
    NEW = "NEW"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


@dataclass(frozen=True)
class MarketEvent:
    ts: datetime
    snapshot: MarketSnapshot


@dataclass
class Order:
    side: Side
    price: float
    shares: float
    status: OrderStatus = OrderStatus.NEW


@dataclass
class Fill:
    side: Side
    price: float
    shares: float
    ts: datetime


class MarketDataFeed(Protocol):
    async def stream(self) -> AsyncIterator[MarketEvent]:
        ...


class Broker(Protocol):
    async def place_limit_buy(self, side: Side, price: float, shares: float) -> Fill | None:
        ...

    async def place_limit_sell(self, side: Side, price: float, shares: float) -> Fill | None:
        ...


@dataclass
class RiskStateMachine:
    risk_cfg: RiskConfig
    consecutive_losses: int = 0
    daily_pnl_pct: float = 0.0
    cooldown_until: datetime | None = None

    def account_state(self, equity: float, now: datetime) -> AccountState:
        cooldown = 0
        if self.cooldown_until and now < self.cooldown_until:
            cooldown = int((self.cooldown_until - now).total_seconds() // 60)
        return AccountState(
            equity=equity,
            daily_pnl_pct=self.daily_pnl_pct,
            consecutive_losses=self.consecutive_losses,
            cooldown_minutes_remaining=max(cooldown, 0),
        )

    def on_trade_closed(self, pnl_pct_of_equity: float, now: datetime) -> None:
        self.daily_pnl_pct += pnl_pct_of_equity
        if pnl_pct_of_equity < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

        if self.consecutive_losses >= self.risk_cfg.max_consecutive_losses:
            self.cooldown_until = now + timedelta(minutes=self.risk_cfg.cooldown_minutes_after_losing_streak)


class PaperBroker:
    """Simple paper broker: fills limit order if it crosses top-of-book quote."""

    def __init__(self) -> None:
        self.best_up_bid = 0.0
        self.best_up_ask = 1.0
        self.best_down_bid = 0.0
        self.best_down_ask = 1.0

    def update_book(self, snapshot: MarketSnapshot) -> None:
        # Approximation with symmetric spread around quoted contract price.
        half_spread = snapshot.spread / 2
        self.best_up_bid = max(0.0, snapshot.up_price - half_spread)
        self.best_up_ask = min(1.0, snapshot.up_price + half_spread)
        self.best_down_bid = max(0.0, snapshot.down_price - half_spread)
        self.best_down_ask = min(1.0, snapshot.down_price + half_spread)

    async def place_limit_buy(self, side: Side, price: float, shares: float) -> Fill | None:
        ask = self.best_up_ask if side == Side.UP else self.best_down_ask
        if price >= ask:
            return Fill(side=side, price=ask, shares=shares, ts=datetime.now(timezone.utc))
        return None

    async def place_limit_sell(self, side: Side, price: float, shares: float) -> Fill | None:
        bid = self.best_up_bid if side == Side.UP else self.best_down_bid
        if price <= bid:
            return Fill(side=side, price=bid, shares=shares, ts=datetime.now(timezone.utc))
        return None


class SimulatedFeed:
    """Reads normalized events from a JSONL file for replay/paper trading."""

    def __init__(self, path: str, delay_ms: int = 0) -> None:
        self.path = path
        self.delay_ms = delay_ms

    async def stream(self) -> AsyncIterator[MarketEvent]:
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                payload = json.loads(line)
                event = MarketEvent(
                    ts=datetime.fromisoformat(payload["ts"]),
                    snapshot=MarketSnapshot(**payload["snapshot"]),
                )
                yield event
                if self.delay_ms > 0:
                    await asyncio.sleep(self.delay_ms / 1000)


class WebSocketFeed:
    """
    WebSocket feed expecting normalized JSON payload:
    {
      "ts": "2026-04-27T12:00:00+00:00",
      "snapshot": { ... MarketSnapshot fields ... }
    }
    """

    def __init__(self, url: str) -> None:
        self.url = url

    async def stream(self) -> AsyncIterator[MarketEvent]:
        if websockets is None:
            raise RuntimeError("websockets package is required for WebSocketFeed")

        async with websockets.connect(self.url, ping_interval=20, ping_timeout=20) as ws:
            async for raw in ws:
                payload = json.loads(raw)
                yield MarketEvent(
                    ts=datetime.fromisoformat(payload["ts"]),
                    snapshot=MarketSnapshot(**payload["snapshot"]),
                )


def suggested_risk_pct(equity: float) -> float:
    """
    Dynamic default risk for small accounts.
    - <= $50: 12%
    - <= $100: 8%
    - >  $100: 0.5%
    """
    if equity <= 50:
        return 0.12
    if equity <= 100:
        return 0.08
    return 0.005


class EventDrivenTrader:
    def __init__(
        self,
        feed: MarketDataFeed,
        broker: PaperBroker,
        strategy_cfg: StrategyConfig,
        risk_cfg: RiskConfig,
        equity: float,
        risk_pct_per_trade: float = 0.005,
    ) -> None:
        self.feed = feed
        self.broker = broker
        self.strategy_cfg = strategy_cfg
        self.risk_cfg = risk_cfg
        self.equity = equity
        self.risk_pct_per_trade = risk_pct_per_trade

        self.risk_sm = RiskStateMachine(risk_cfg)
        self.position: Position | None = None

    async def run(self) -> None:
        async for event in self.feed.stream():
            snapshot = event.snapshot
            self.broker.update_book(snapshot)

            now = event.ts
            account = self.risk_sm.account_state(self.equity, now)

            if self.position is None:
                await self._try_open(snapshot, account)
            else:
                await self._try_manage(snapshot, now)

    async def _try_open(self, snapshot: MarketSnapshot, account: AccountState) -> None:
        action = entry_decision(snapshot, account, self.strategy_cfg, self.risk_cfg)
        if action not in (Action.BUY_UP, Action.BUY_DOWN):
            return

        side = Side.UP if action == Action.BUY_UP else Side.DOWN
        entry_price = snapshot.up_price if side == Side.UP else snapshot.down_price
        limit_price = min(1.0, entry_price + snapshot.spread / 2)

        size = recommend_position_size(
            equity=self.equity,
            risk_pct=self.risk_pct_per_trade,
            entry_price=entry_price,
        )

        fill = await self.broker.place_limit_buy(side=side, price=limit_price, shares=size.shares)
        if not fill:
            logging.info("Entry not filled: side=%s limit=%.3f", side.value, limit_price)
            return

        self.position = Position(side=side, entry_price=fill.price, size=fill.shares)
        logging.info(
            "OPEN %s shares=%.4f price=%.3f risk_budget=%.2f gross=%.2f",
            side.value,
            fill.shares,
            fill.price,
            size.risk_budget_usd,
            size.gross_cost_usd,
        )

    async def _try_manage(self, snapshot: MarketSnapshot, now: datetime) -> None:
        assert self.position is not None

        action = exit_decision(snapshot, self.position, self.strategy_cfg)
        if action == Action.NO_TRADE:
            return

        if action == Action.HOLD_TO_SETTLE:
            return

        if action == Action.PARTIAL_TAKE_PROFIT:
            shares_to_close = self.position.size / 2
        else:
            shares_to_close = self.position.size

        side = self.position.side
        half_spread = snapshot.spread / 2
        if side == Side.UP:
            limit_price = max(0.0, snapshot.up_price - half_spread)
        else:
            limit_price = max(0.0, snapshot.down_price - half_spread)
        fill = await self.broker.place_limit_sell(side=side, price=limit_price, shares=shares_to_close)
        if not fill:
            logging.info("Exit not filled: side=%s limit=%.3f", side.value, limit_price)
            return

        pnl = (fill.price - self.position.entry_price) * shares_to_close
        pnl_pct = pnl / self.equity
        self.risk_sm.on_trade_closed(pnl_pct_of_equity=pnl_pct, now=now)
        self.equity += pnl

        logging.info(
            "CLOSE %s shares=%.4f price=%.3f pnl=%.2f equity=%.2f action=%s",
            side.value,
            shares_to_close,
            fill.price,
            pnl,
            self.equity,
            action.value,
        )

        if action == Action.PARTIAL_TAKE_PROFIT:
            self.position = Position(
                side=self.position.side,
                entry_price=self.position.entry_price,
                size=self.position.size - shares_to_close,
            )
        else:
            self.position = None


async def main(
    mode: str,
    source: str,
    equity: float = 10_000,
    risk_pct_per_trade: float | None = None,
) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if mode == "sim":
        feed = SimulatedFeed(source)
    elif mode == "ws":
        feed = WebSocketFeed(source)
    else:
        raise ValueError("mode must be one of: sim, ws")

    if risk_pct_per_trade is None:
        risk_pct_per_trade = suggested_risk_pct(equity)

    trader = EventDrivenTrader(
        feed=feed,
        broker=PaperBroker(),
        strategy_cfg=StrategyConfig(),
        risk_cfg=RiskConfig(),
        equity=equity,
        risk_pct_per_trade=risk_pct_per_trade,
    )
    await trader.run()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Polymarket BTC 5m event-driven trader")
    parser.add_argument("--mode", choices=["sim", "ws"], required=True)
    parser.add_argument("--source", required=True, help="JSONL path for sim mode, WebSocket URL for ws mode")
    parser.add_argument("--equity", type=float, default=10_000)
    parser.add_argument(
        "--risk-pct",
        type=float,
        default=None,
        help="单笔风险比例(0~1)。不传则按资金规模自动: <=$50:12%, <=$100:8%, 其他:0.5%",
    )
    args = parser.parse_args()

    asyncio.run(main(args.mode, args.source, equity=args.equity, risk_pct_per_trade=args.risk_pct))
