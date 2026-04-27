# Polymarket BTC 5m Up/Down 策略模板

这是一个基于你给出的规则实现的**可执行策略骨架**，目标是把“中段动量 + 错价 + 风控”落到代码层。

## 包含内容

- `strategy.py`
  - EV 计算：`payout_ev(p, c)`
  - 入场决策：`entry_decision(...)`
  - 出场决策：`exit_decision(...)`
  - 可调参数：`StrategyConfig`、`RiskConfig`
- `test_strategy.py`
  - 覆盖 EV、入场、过滤条件、止盈逻辑的基础单测

## 对应到策略规则

- 开盘前 90 秒默认不做（`avoid_opening_seconds=90`）
- 仅在剩余 `45~210` 秒间评估入场
- 距离开盘价至少 `0.04%`，方向触发阈值 `0.05%`
- 30 秒动量同向才允许开仓
- 只有当“模型概率 - 市场价格”≥ `4%` 才交易
- 盘口 `spread <= 0.03`，估计滑点 `<= 0.02`
- 风控：连亏次数、日内回撤、冷静期控制
- 出场：`0.78~0.85` 分批止盈；优势消失止损；最后 20 秒可持有结算

## 运行

```bash
python -m pytest -q
python strategy.py
python live_bot.py --mode sim --source sample_feed.jsonl
```

> 注意：当前版本已包含事件驱动交易框架和 WebSocket 接入位，但仍需要你提供 Polymarket 实际鉴权与协议映射（不同账户/市场配置不同）。

## 事件驱动实盘框架（新增）

已新增 `live_bot.py`，包含你要求的事件驱动主流程：

- WebSocket 行情订阅（`WebSocketFeed`，输入为标准化 JSON）
- 订单簿驱动的限价成交模拟（`PaperBroker`）
- 入场/出场策略调用（复用 `strategy.py`）
- 风控状态机（`RiskStateMachine`：连亏、冷静期、日内回撤）
- 异步事件循环（`EventDrivenTrader`）

### 1) 先本地回放跑通（推荐）

```bash
python live_bot.py --mode sim --source sample_feed.jsonl --equity 10000 --risk-pct 0.005
```

如果你像现在这样只用 `$30` 小资金启动，可以直接不传 `--risk-pct`，程序会自动用更激进默认值：

- `<= $50`：单笔风险 `12%`
- `<= $100`：单笔风险 `8%`
- `> $100`：单笔风险 `0.5%`

例如你可以直接运行：

```bash
python live_bot.py --mode sim --source sample_feed.jsonl --equity 30
```

### 2) 接 WebSocket 实盘源

```bash
python live_bot.py --mode ws --source wss://your-normalized-feed
```

`ws` 模式要求上游推送如下标准格式（每条消息一个 JSON）：

```json
{
  "ts": "2026-04-27T12:00:00+00:00",
  "snapshot": {
    "window_seconds_total": 300,
    "seconds_elapsed": 120,
    "seconds_remaining": 180,
    "open_price": 100000,
    "current_price": 100070,
    "momentum_30s_pct": 0.0003,
    "up_price": 0.58,
    "down_price": 0.42,
    "spread": 0.02,
    "est_slippage": 0.01,
    "est_up_win_prob": 0.64,
    "est_down_win_prob": 0.36,
    "high_noise_event": false
  }
}
```

> 说明：我这版先把“事件驱动 + 风控状态机 + 限价下单流程”做成可运行框架。你只需要把 Polymarket 实际行情/订单簿映射成上述标准结构即可直接挂到策略上。

## 每次投入多少钱（仓位）

建议先用保守风险：

- 单笔风险 = 账户权益的 `0.25% ~ 1%`
- 例如账户 `$10,000`，按 `0.5%` 风险，则单笔风险预算是 `$50`

二元合约买入价为 `c` 时：

- 如果按“最坏持有到结算”估算，单份最大亏损是 `c`
- 为了把风险控制在 `$50`，可买份数 `shares = 50 / c`
- 实际投入金额 `gross_cost = shares * c = 50`

如果你设了中途止损价 `s`（`s < c`），那么单份风险是 `c - s`，可买份数会变为 `shares = risk_budget / (c - s)`，对应投入金额通常会高于风险预算。

代码里新增了 `recommend_position_size(...)` 来直接计算这些值。
