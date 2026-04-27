from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Side(str, Enum):
    UP = "UP"
    DOWN = "DOWN"


class Action(str, Enum):
    NO_TRADE = "NO_TRADE"
    BUY_UP = "BUY_UP"
    BUY_DOWN = "BUY_DOWN"
    EXIT = "EXIT"
    PARTIAL_TAKE_PROFIT = "PARTIAL_TAKE_PROFIT"
    HOLD_TO_SETTLE = "HOLD_TO_SETTLE"


@dataclass(frozen=True)
class StrategyConfig:
    # Time filters
    min_seconds_remaining: int = 45
    max_seconds_remaining: int = 210
    avoid_opening_seconds: int = 90

    # Price movement filters
    min_distance_pct: float = 0.0004  # 0.04%
    directional_trigger_pct: float = 0.0005  # 0.05%

    # Execution quality filters
    max_spread: float = 0.03
    max_slippage: float = 0.02

    # Edge filters
    min_mispricing_edge: float = 0.04

    # Exit rules
    partial_tp_low: float = 0.78
    partial_tp_high: float = 0.85
    hold_to_settle_seconds: int = 20


@dataclass(frozen=True)
class RiskConfig:
    max_risk_per_trade_pct: float = 0.01
    max_daily_loss_pct: float = 0.05
    max_consecutive_losses: int = 3
    cooldown_minutes_after_losing_streak: int = 30


@dataclass(frozen=True)
class MarketSnapshot:
    window_seconds_total: int
    seconds_elapsed: int
    seconds_remaining: int

    open_price: float
    current_price: float

    momentum_30s_pct: float

    up_price: float
    down_price: float
    spread: float
    est_slippage: float

    est_up_win_prob: float
    est_down_win_prob: float

    high_noise_event: bool = False


@dataclass(frozen=True)
class Position:
    side: Side
    entry_price: float
    size: float


@dataclass(frozen=True)
class AccountState:
    equity: float
    daily_pnl_pct: float
    consecutive_losses: int
    cooldown_minutes_remaining: int


@dataclass(frozen=True)
class PositionSizeResult:
    risk_budget_usd: float
    max_loss_per_share: float
    shares: float
    gross_cost_usd: float


def payout_ev(win_prob: float, contract_cost: float) -> float:
    """Expected value per $1 notional share for binary settlement at $1/$0."""
    return win_prob * (1 - contract_cost) - (1 - win_prob) * contract_cost


def recommend_position_size(
    equity: float,
    risk_pct: float,
    entry_price: float,
    stop_price: float | None = None,
) -> PositionSizeResult:
    """
    Position sizing for $1/$0 binary contracts.

    If stop_price is None, assumes worst-case hold-to-settlement loss (to $0),
    so max_loss_per_share = entry_price.
    If stop_price is provided (< entry_price), risk/share = entry_price - stop_price.
    """
    if equity <= 0:
        raise ValueError("equity must be positive")
    if not (0 < risk_pct <= 1):
        raise ValueError("risk_pct must be in (0, 1]")
    if not (0 < entry_price < 1):
        raise ValueError("entry_price must be in (0, 1)")
    if stop_price is not None and not (0 <= stop_price < entry_price):
        raise ValueError("stop_price must be >= 0 and < entry_price")

    risk_budget = equity * risk_pct
    max_loss_per_share = entry_price if stop_price is None else entry_price - stop_price
    shares = risk_budget / max_loss_per_share
    gross_cost = shares * entry_price
    return PositionSizeResult(
        risk_budget_usd=risk_budget,
        max_loss_per_share=max_loss_per_share,
        shares=shares,
        gross_cost_usd=gross_cost,
    )


def _is_directional_setup(snapshot: MarketSnapshot, cfg: StrategyConfig) -> Side | None:
    dist_pct = (snapshot.current_price - snapshot.open_price) / snapshot.open_price

    if (
        dist_pct >= cfg.directional_trigger_pct
        and snapshot.momentum_30s_pct > 0
    ):
        return Side.UP

    if (
        dist_pct <= -cfg.directional_trigger_pct
        and snapshot.momentum_30s_pct < 0
    ):
        return Side.DOWN

    return None


def _time_filter(snapshot: MarketSnapshot, cfg: StrategyConfig) -> bool:
    if snapshot.seconds_elapsed < cfg.avoid_opening_seconds:
        return False
    if not (cfg.min_seconds_remaining <= snapshot.seconds_remaining <= cfg.max_seconds_remaining):
        return False
    return True


def _execution_filter(snapshot: MarketSnapshot, cfg: StrategyConfig) -> bool:
    return snapshot.spread <= cfg.max_spread and snapshot.est_slippage <= cfg.max_slippage


def _risk_filter(account: AccountState, risk: RiskConfig) -> bool:
    if account.daily_pnl_pct <= -risk.max_daily_loss_pct:
        return False
    if account.consecutive_losses >= risk.max_consecutive_losses:
        return False
    if account.cooldown_minutes_remaining > 0:
        return False
    return True


def entry_decision(
    snapshot: MarketSnapshot,
    account: AccountState,
    cfg: StrategyConfig = StrategyConfig(),
    risk: RiskConfig = RiskConfig(),
) -> Action:
    if snapshot.high_noise_event:
        return Action.NO_TRADE

    if not _risk_filter(account, risk):
        return Action.NO_TRADE

    if not _time_filter(snapshot, cfg):
        return Action.NO_TRADE

    dist_pct = abs((snapshot.current_price - snapshot.open_price) / snapshot.open_price)
    if dist_pct < cfg.min_distance_pct:
        return Action.NO_TRADE

    if not _execution_filter(snapshot, cfg):
        return Action.NO_TRADE

    side = _is_directional_setup(snapshot, cfg)
    if side is None:
        return Action.NO_TRADE

    if side == Side.UP:
        implied_cost = snapshot.up_price
        edge = snapshot.est_up_win_prob - implied_cost
        ev = payout_ev(snapshot.est_up_win_prob, implied_cost)
        if edge >= cfg.min_mispricing_edge and implied_cost <= 0.60 and ev > 0:
            return Action.BUY_UP

    if side == Side.DOWN:
        implied_cost = snapshot.down_price
        edge = snapshot.est_down_win_prob - implied_cost
        ev = payout_ev(snapshot.est_down_win_prob, implied_cost)
        if edge >= cfg.min_mispricing_edge and implied_cost <= 0.60 and ev > 0:
            return Action.BUY_DOWN

    return Action.NO_TRADE


def exit_decision(
    snapshot: MarketSnapshot,
    position: Position,
    cfg: StrategyConfig = StrategyConfig(),
) -> Action:
    dist_pct = (snapshot.current_price - snapshot.open_price) / snapshot.open_price

    if position.side == Side.UP:
        market_price = snapshot.up_price
        direction_lost = dist_pct <= 0.0001
    else:
        market_price = snapshot.down_price
        direction_lost = dist_pct >= -0.0001

    if cfg.partial_tp_low <= market_price <= cfg.partial_tp_high:
        return Action.PARTIAL_TAKE_PROFIT

    if direction_lost:
        return Action.EXIT

    if snapshot.seconds_remaining <= cfg.hold_to_settle_seconds:
        return Action.HOLD_TO_SETTLE

    return Action.NO_TRADE


if __name__ == "__main__":
    sample = MarketSnapshot(
        window_seconds_total=300,
        seconds_elapsed=140,
        seconds_remaining=160,
        open_price=95000,
        current_price=95065,
        momentum_30s_pct=0.0002,
        up_price=0.58,
        down_price=0.44,
        spread=0.02,
        est_slippage=0.01,
        est_up_win_prob=0.64,
        est_down_win_prob=0.36,
        high_noise_event=False,
    )
    account = AccountState(
        equity=10000,
        daily_pnl_pct=-0.002,
        consecutive_losses=0,
        cooldown_minutes_remaining=0,
    )

    action = entry_decision(sample, account)
    print(f"entry action={action.value}")
