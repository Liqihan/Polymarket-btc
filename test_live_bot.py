import asyncio

from live_bot import EventDrivenTrader, PaperBroker, RiskStateMachine, SimulatedFeed, suggested_risk_pct
from strategy import RiskConfig, StrategyConfig


def test_risk_state_machine_cooldown_trigger():
    from datetime import datetime, timezone

    sm = RiskStateMachine(RiskConfig(max_consecutive_losses=3, cooldown_minutes_after_losing_streak=30))
    now = datetime(2026, 4, 27, 12, 0, tzinfo=timezone.utc)

    sm.on_trade_closed(-0.001, now)
    sm.on_trade_closed(-0.001, now)
    sm.on_trade_closed(-0.001, now)

    account = sm.account_state(10_000, now)
    assert account.cooldown_minutes_remaining == 30


def test_event_driven_trader_simulated_run():
    async def _run():
        trader = EventDrivenTrader(
            feed=SimulatedFeed("sample_feed.jsonl"),
            broker=PaperBroker(),
            strategy_cfg=StrategyConfig(),
            risk_cfg=RiskConfig(),
            equity=10_000,
            risk_pct_per_trade=0.005,
        )
        await trader.run()
        assert trader.equity > 10_000

    asyncio.run(_run())


def test_suggested_risk_pct_small_equity():
    assert suggested_risk_pct(30) == 0.12
    assert suggested_risk_pct(80) == 0.08
    assert suggested_risk_pct(1000) == 0.005
