---
name: intraday-alerts
description: 查询盘中高优先级信号日志（state/intraday_alerts.jsonl）。读取盯盘/T0监控/加减仓扫描/国家队监控落库的「资金流转向、峰谷折返、量价背离（拉升出货/打压吸筹）、加减仓、分时资金形态、宽基放量（国家队/大资金宽基ETF放量异动）」提醒，支持按标的、类别、日期、最近 N 天查询，解决滚动刷屏后提醒被冲掉、事后找不到的问题。当用户问「今天有哪些资金流转向/加减仓信号」「XX 今天出现过什么盘中提醒」「刚才那个转向提醒是什么」「把今天盘中的加减仓信号列出来」「今天大资金/国家队有没有进场、宽基ETF有没有放量」「复盘今天的资金流异动」时使用。
---

# 盘中信号日志查询（intraday-alerts）

盯盘的控制台每轮都在滚动，资金流转向、峰谷折返、加减仓这类提醒一闪就没了。本 skill 把这些信号**同时落到本地日志**，随时按标的/类别/日期回查，不必翻终端历史。

## 用法

```bash
# 今天全部盘中信号（默认时间倒序，最新在上）
py .claude/skills/intraday-alerts/query_intraday_alerts.py

# 某只标的今天的所有信号（代码或名称模糊匹配）
py .claude/skills/intraday-alerts/query_intraday_alerts.py 600519
py .claude/skills/intraday-alerts/query_intraday_alerts.py 茅台

# 按类别过滤
py .claude/skills/intraday-alerts/query_intraday_alerts.py --type 转向
py .claude/skills/intraday-alerts/query_intraday_alerts.py --type 加减仓
py .claude/skills/intraday-alerts/query_intraday_alerts.py --type 峰谷
py .claude/skills/intraday-alerts/query_intraday_alerts.py --type 背离
py .claude/skills/intraday-alerts/query_intraday_alerts.py --type 宽基     # 国家队/大资金宽基ETF放量

# 指定日期 / 最近 N 天 / 只看每个标的最新一条 / 时间正序
py .claude/skills/intraday-alerts/query_intraday_alerts.py --date 2026-12-08 --asc
py .claude/skills/intraday-alerts/query_intraday_alerts.py --days 5 --latest
```

## 记录哪些信号

| 类别 | 来源 | 说明 |
|---|---|---|
| 资金流转向 | 盯盘 `analyzer.analyze` | 主力净流入符号翻转（由流出转流入 / 由流入转流出），需占成交额 ≥ `资金流转向最小占比` |
| 峰谷折返 | 盯盘 `analyzer.analyze` | 累计仍为正/负，但自日内高点回落 / 低点回流达标（早于符号翻转的转向预警） |
| 量价背离 | 盯盘 `analyzer.analyze` | 拉升出货（价升主力流出）/ 打压吸筹（价跌主力流入） |
| 加减仓 | `T0MonitorThread` 持仓扫描、`scan_position.py` | 日K周期阶段的加仓/减仓信号 + 挂单区间 + 置信度（`reasons` 含分时资金路径软提示） |
| 分时资金形态 | 盯盘 `_run_once_new`、`T0MonitorThread`（`record_flow_path_alerts`） | 本地 1 分钟资金流路径形态：偏空=冲高派发（峰值回吐≥60% 且尾盘/近30分流出）、偏多=翻正回流、中性=尾盘回流未翻正；同标的同方向 1800 秒节流。`--type 形态/派发` 过滤 |
| 宽基放量 | `NationalTeamMonitorThread`（`app/national_team.py`） | 国家队/大资金常用宽基 ETF（510300/510050/510500/512100/159915/588000）5 分钟 K 线放量（量比≥4x）+ 跟踪指数同期未放量（量比<2x）的「ETF 独买」指纹；direction=bull（偏多大盘）；同一 ETF 30 分钟冷却；同时仍落 `state/national_team_events.jsonl` 供盘后份额对账。`--type 宽基/国家队/放量` 过滤。extra 含 bar_ts/vol_ratio/bar_ret/cum_ret/idx_code/idx_name/idx_vol_ratio/idx_bar_ret |

## 数据来源与时效

- 日志文件：`state/intraday_alerts.jsonl`，**append-only 按天累积**，每行一个事件。
- 写入模块：`app/alert_journal.py`；盯盘主循环、T0 监控线程、scan_position 批量扫描、国家队监控线程共用。
- **同类节流**：同一 `(代码, 类别, 方向)` 在 300 秒内（加减仓 1800 秒）只记一次，避免同一信号每轮扫描刷屏；因此日志是「信号首次出现」的时间线，不是逐轮快照。
- 字段：`event_ts` / `date` / `time` / `code` / `name` / `category` / `direction`（bull/bear/hold/defer_add/neutral；加减仓类 add→bull、reduce→bear、hold→hold 表示继续持有/暂缓卖出、defer_add→defer_add 表示暂缓加仓）/ `message` / `price` / `change_pct` / `main_net` / `main_pct` / `amount` / `extra`（加减仓含阶段、置信度、挂单区间、regime、key_level_state/key_level_label/key_level_level/key_level_stance/key_level_override；分时资金形态含 peak_giveback/trough_recovery/tail_delta/last30_delta/turns）。

## 注意事项

- **纯读本地 JSONL，零网络零 key**，不依赖 `MX_APIKEY` / `HITHINK_FINANCE_API_KEY`。
- 日志从**本次改动启用后**开始积累；此前只打印在控制台的提醒不会自动补录。
- 盯盘需处于运行状态才会产生资金流类记录；加减仓记录也可能来自手动跑 `scan_position.py`。
- 要做因子回测/长期统计，跑 `py .claude/skills/t0-query/backtest_t0_events.py --source alert`：本日志已纳入统一事件回测（bull→buy / bear→sell 方向性参考，按类别/方向/加减仓动作/阶段/置信度/regime/时段分桶统计前向 15/30/60 分钟胜率），收益标签持久化到 `state/t0_event_outcomes.jsonl`。
