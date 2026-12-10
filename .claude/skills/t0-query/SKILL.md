---
name: t0-query
description: 查询当前做T信号快照。读取做T监控线程（T0MonitorThread）每轮扫描后写入的 state/t0_signals.json，输出某标的当前的买/卖挂单价、支撑位、压力位、盈亏比与触发时间，或列出当前所有做T信号。另含盘中信号统一回测（backtest_t0_events.py：做T/日内顶底/盘中提醒四类事件一次跑完，输出因子分桶胜率与样本充分性）。当用户问「XX 现在做T该挂多少钱买/卖」「XX 的支撑压力在哪」「当前有哪些做T信号」「XX 刚触发的做T信号是什么」「回测做T/日内顶底/盘中提醒信号胜率」时使用。
---

# 做T信号查询（t0-query）

盘中随时查询做T监控线程（`T0MonitorThread`）生成的**最新信号快照**，解决滚动打印里找某只标的最新挂单价/支撑压力不方便的问题。

## 用法

```bash
py .claude/skills/t0-query/query_t0.py            # 列出当前所有做T信号
py .claude/skills/t0-query/query_t0.py 600519     # 查单个标的详情
py .claude/skills/t0-query/query_t0.py 茅台       # 支持名称/代码模糊匹配

# 统一事件回测（做T + 日内顶底 + 盘中提醒，一次全跑）
py .claude/skills/t0-query/backtest_t0_events.py --horizon 30
py .claude/skills/t0-query/backtest_t0_events.py --source top   # 只跑某一类
```

脚本输出该标的的：方向（买/卖）、现价、**建议买入挂单价 / 卖出挂单价**、**支撑位 / 压力位**、**布林带（上轨 / 中轨 / 下轨 + 带宽 + 位置 + 挤压）**、盈亏比 RR、触发条件、**分时量价背离（放量滞涨 / 放量止跌 根数）**、信号年龄（秒）。列表视图额外加「上/下轨」（布林带上轨/下轨数值，如 `0.884/0.865`）、「布林」位置标签（上轨/下轨/偏强/偏弱/中）、「满足」（条件满足度 %）与「共振」（独立维度确认数/7）与「量价背离」（`滞N`/`止N`，无则 `—`）。

### 「满足」和「共振」是什么（不是胜率）

- **满足**：`满足条件数 / 总条件数` 的百分比。它只说明「当前触发了多少条规则」，**不等于上涨/下跌概率**。
- **共振**：把条件归到 7 个相对独立的维度（关键位 / 动能 / 趋势 / 量价 / 盘口资金 / 布林 / 日内结构），统计确认了几个维度。同一维度内高度相关，所以「接近支撑 + 筹码峰支撑」合计仍只算 1 维。`n/7` 越大代表多重信号共振越强。
- **确定性评分暂未上线**：做T依赖 5 分钟数据、无法用日K回测，且 `min5.duckdb` 仅保留 15 天。先用 `state/t0_signal_events.jsonl` 积累「信号 → 前向收益」样本，由 `backtest_t0_events.py` 验证各因子（含共振数）的有效性，再据此定权重，避免拍脑袋给一个假精确的分数。

## 数据来源与时效

- 快照文件 `state/t0_signals.json` 由做T监控线程 `app/t0_monitor.py` 的 `_write_snapshot()` 每轮扫描后**覆盖写**。
- 快照反映的是 `_last_signals`（每个标的**最新**一条信号，去重缓存），信号超过 10 分钟未更新会被 `_prune_stale_signals` 清理。
- 因此 `age_sec` 越大代表信号越旧；超过 600 秒的信号理论上已被清理，查不到属正常（说明近期无新信号）。
- 快照字段：`signal_type`（buy/sell）、`price`、`buy_price`、`sell_price`、`support`、`resistance`、`risk_reward`、`reason`、`bb_upper`/`bb_middle`/`bb_lower`（布林三轨，基于 5 分钟 K 线 period=20）、`bb_width`（带宽%）、`bb_signal`（触及上轨/下轨/偏强/偏弱/中性）、`bb_squeeze`+`bb_squeeze_note`（挤压状态与带宽/分位）、`vol_stagflation_count`（今日分时放量滞涨 bar 数）、`vol_absorption_count`（今日分时放量止跌 bar 数）、`prob`（条件满足度%）、`resonance_count`/`resonance_axes`（共振维度数/明细）、`trend_direction`、`ma_align`、`sup_confluence`/`res_confluence`、`conflict`、`time`、`age_sec`。

## 盘中信号统一回测（四类事件）

`backtest_t0_events.py` 一次运行回测四类事件，**分区出结论、不混算**（语义不同，混池会互相污染）：

| source | 事件日志 | 方向映射 | 因子维度 |
|---|---|---|---|
| `t0` | `state/t0_signal_events.jsonl` | `buy/sell` 原样 | 共振 / 满足度 / RR / 趋势 / 分歧 / 布林 / 7 轴 |
| `top` | `state/intraday_top_events.jsonl` | L1/L2/L3 → **sell**（看跌为胜） | 等级 / 适用性 / 缺口 / 高点回撤 / 缩量 |
| `bottom` | `state/intraday_bottom_events.jsonl` | B1/B2/B3 → **buy**（看涨为胜） | 等级 / 反弹幅度 / 空间充足 / RR / 缩量 |
| `alert` | `state/intraday_alerts.jsonl` | `bull→buy` / `bear→sell` | 类别 / 方向 / 加减仓动作 / 阶段 / 置信度 / regime |

- 所有来源共用同一口径：触发价入场，前向 **15/30/60 分钟**（不跨交易日），方向收益、MFE/MAE、胜率门槛 `--cost`（默认 0.2%）；另加「触发时段」分桶（早盘/盘中/午后/尾盘）。
- 注意：顶底与提醒的 buy/sell 是**方向性参考**，不是交易指令（尤其提醒只是观察信号）。
- `--source all|t0|top|bottom|alert` 可只跑一类；末尾给一张四类汇总表（事件数/样本/交易日/胜率/是否够样本）。
- 事件落库需**重启对应监控**后才开始生效；旧版本监控不会写这些文件。
- 5 分钟数据来自 `min5.duckdb`（仅保留近 15 自然日）；指数代码（如 399006/000688）无本地 min5，会被计入「无K线」并最终标过期。

### 收益标签持久化（解决 15 天滚动丢失）

- 每条事件的 **15/30/60 分钟**前向收益标签追加到 `state/t0_event_outcomes.jsonl`，之后优先读缓存、只补算新事件/新窗口；因子字段一并存进标签，事件日志将来被清理也能分组。
- 标签带 `source` 字段；`t0` 沿用老键格式以兼容历史缓存，其余来源键加 `source|...|tag` 前缀防撞。
- 因此**建议每个交易日收盘后（15:10 之后）跑一次**：不是每天看结论，而是把当天可算的标签落下来；尾盘事件的 60 分钟窗口会在次日自动补齐。
- 已超出 min5 保留窗口且无法补算的事件会被标记 `status=expired`，不再重复重试。

### 样本充分性（别用小样本调权重）

- 每次回测输出 `[样本覆盖]`（按交易日拆样本，暴露 regime 依赖）与 `[样本充分性]`，并给每个桶的胜率带 **Wilson 95% 置信区间（±pp）**；n<50 的桶标 ⚠，结论不可靠。
- 通用门槛：**≥20 个交易日**（跨 ≥2 种行情）。事件数/关键子组门槛按来源配置（脚本 `SOURCES`）：
  - `t0`：事件 ≥2000，关键子组「共振 4+」「满足度 70+」各 ≥150；
  - `top`/`bottom`：事件 ≥300，关键子组 L2/L3、B2/B3 各 ≥100；
  - `alert`：事件 ≥200，关键子组「加减仓」「资金流转向」各 ≥100。
- 任一不满足，`[样本充分性]` 会明确提示「勿据此调权重」。
- `--rebuild` 忽略缓存重算（结果仍写回）；`--no-persist` 只回测不写缓存。

## 注意事项

- **纯读 JSON，零依赖、零网络**：不依赖 `MX_APIKEY` / `HITHINK_FINANCE_API_KEY`，也不打任何行情接口。
- **必须先启动做T监控**：快照由监控线程写入，若 `state/t0_signals.json` 不存在，说明监控未运行或尚未触发信号。
- **非交易时段**：监控线程收盘后停止扫描，快照保留最后一次交易时段状态。
- **快照只查最新**：`state/t0_signals.json` 不含历史；要复盘触发历史/做因子回测，读 `state/t0_signal_events.jsonl`（事件流）。
