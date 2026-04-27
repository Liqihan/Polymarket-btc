from strategy import (
    AccountState,
    Action,
    MarketSnapshot,
    Position,
    PositionSizeResult,
    Side,
    entry_decision,
    exit_decision,
    payout_ev,
    recommend_position_size,
)


def test_payout_ev_positive_edge():
    ev = payout_ev(win_prob=0.62, contract_cost=0.55)
    assert round(ev, 3) == 0.07


def test_entry_decision_buy_up():
    snapshot = MarketSnapshot(
        window_seconds_total=300,
        seconds_elapsed=120,
        seconds_remaining=180,
        open_price=100000,
        current_price=100070,
        momentum_30s_pct=0.0003,
        up_price=0.58,
        down_price=0.43,
        spread=0.02,
        est_slippage=0.01,
        est_up_win_prob=0.64,
        est_down_win_prob=0.36,
    )
    account = AccountState(10000, 0, 0, 0)
    assert entry_decision(snapshot, account) == Action.BUY_UP


def test_entry_decision_no_trade_high_spread():
    snapshot = MarketSnapshot(
        window_seconds_total=300,
        seconds_elapsed=120,
        seconds_remaining=180,
        open_price=100000,
        current_price=100070,
        momentum_30s_pct=0.0003,
        up_price=0.58,
        down_price=0.43,
        spread=0.05,
        est_slippage=0.01,
        est_up_win_prob=0.64,
        est_down_win_prob=0.36,
    )
    account = AccountState(10000, 0, 0, 0)
    assert entry_decision(snapshot, account) == Action.NO_TRADE


def test_exit_decision_partial_take_profit():
    snapshot = MarketSnapshot(
        window_seconds_total=300,
        seconds_elapsed=250,
        seconds_remaining=50,
        open_price=100000,
        current_price=100080,
        momentum_30s_pct=0.0,
        up_price=0.80,
        down_price=0.20,
        spread=0.02,
        est_slippage=0.01,
        est_up_win_prob=0.8,
        est_down_win_prob=0.2,
    )
    position = Position(side=Side.UP, entry_price=0.58, size=10)
    assert exit_decision(snapshot, position) == Action.PARTIAL_TAKE_PROFIT


def test_recommend_position_size_hold_to_settle_risk():
    result = recommend_position_size(
        equity=10_000,
        risk_pct=0.005,
        entry_price=0.58,
    )
    assert isinstance(result, PositionSizeResult)
    assert round(result.risk_budget_usd, 2) == 50.00
    assert round(result.max_loss_per_share, 2) == 0.58
    assert round(result.shares, 4) == round(50 / 0.58, 4)
    assert round(result.gross_cost_usd, 2) == 50.00
