# 盘中信号回测升级方案：全量候选面板 + 时间衰减加权 + 定期重估

> 状态：设计已定，数据层（候选面板）2026-12-24 已落地；**评估/调参部分待候选面板积累足够样本后实施**。
> 关联：`app/intraday_panel.py`、`tools/label_candidate_panel.py`、`.claude/skills/t0-query/backtest_t0_events.py`、`app/t0_monitor.py`。

## 0. 目标（一句话）

在候选面板攒够样本后，用「**时间衰减加权 + 时间序 walk-forward 样本外验证**」的小步调参流程更新盘中信号参数（做T / 日内顶底 / 后续盘中提醒），目标函数是**样本外、扣成本、相对匹配随机基线有稳定增量的期望收益下置信界**——**不是**「让样本内拟合收益最大」。

---

## 1. 背景：为什么必须做全量候选面板

当前事件日志（`state/t0_signal_events.jsonl` / `intraday_top_events.jsonl` / `intraday_bottom_events.jsonl` / `intraday_alerts.jsonl`）只记录**已触发**的信号，存在两个问题：

1. **选择偏差**：历史事件是「旧规则筛出来的」。一旦调的是决定「什么时候触发」的阈值（prob 门槛、共振要求、RR 门槛、等级定义），新规则下的候选分布已经变了，历史事件集不再代表新规则会遇到的样本，离线回测必然对自己有利。
2. **min5 15 天滚动**：5 分钟 K 线只保留 15 自然日，若不每日补标，历史样本永久丢失（事件回测已用 `state/t0_event_outcomes.jsonl` 规避，候选面板用 `candidate_outcomes` 表规避）。

**已落地（2026-12-24）**：

| 组件 | 作用 |
|---|---|
| `app/intraday_panel.py` | 写 `data/intraday_panel.duckdb`：`candidate_panel` 全量候选（含未触发）+ `candidate_outcomes` 前向收益标签 |
| `app/t0_monitor.py` | `T0MonitorThread._scan` 每轮 flush；`_evaluate_signal` 所有早退/成功路径落 t0 候选；`_scan_intraday_reversal` 落 top/bottom 候选；`state/*.jsonl` 事件日志保持不变 |
| `tools/label_candidate_panel.py` | 收盘后补标（默认先强制重拉今日面板标的 5 分钟 K 补 15:00 bar） |
| `tests/test_intraday_panel.py` | 7 个单测（取整/upsert/早退候选/顶底候选/前向收益/已标跳过/过期标记） |

**每日固定流程（收盘后 15:05+）**：

```bash
py .claude/skills/t0-query/backtest_t0_events.py --refresh   # 事件回测 + 事件标签
py tools/label_candidate_panel.py                            # 候选面板前向收益补标（min5 只留 15 天，必须当天跑）
```

---

## 2. 数据层

### 2.1 表结构（`data/intraday_panel.duckdb`）

**`candidate_panel`**：每 `(kind, code, bar_key)` 一行 upsert（同一 5 分钟 bar 内覆盖为最新一次扫描，避免 30s 轮询造成表面 n 虚高）。

| 列 | 说明 |
|---|---|
| `kind` | `t0`（做T）/ `top`（日内顶部）/ `bottom`（日内底部）；后续可扩展 `alert` |
| `code` / `name` | 标的 |
| `bar_key` | 5 分钟 bar 键 `YYYY-MM-DD HH:MM`（t0 按扫描时刻向上取整；顶底用 K 线 bar 时间） |
| `date` / `time` / `ts` | 交易日、记录时刻、epoch 秒 |
| `price` | 候选时刻价格（t0=实时价；顶底=最新 5min 收盘） |
| `signal` | 触发信号：t0 `buy`/`sell`；top `L1/L2/L3`；bottom `B1/B2/B3`；未触发 `none` |
| `label` | 未触发原因（`no_price`/`no_sr`/`narrow_range`/`no_amplitude`/`low_amplitude`/`rr_filter_buy`/`rr_filter_sell`/`cooldown`/`no_signal`）或等级名 |
| `applicable` | 顶底是否高β可发信号（环境参照标的为 false） |
| `features` | JSON：全部因子（t0: price/support/resistance/atr/risk_reward/sell_risk_reward/range_width_pct/buy_count/sell_count/buy_prob/sell_prob/vol_stagflation_count/vol_absorption_count/sup_confluence/res_confluence/min_rr_buy/min_rr_sell/ma_align/trend_direction/bb_signal/bb_width/bb_squeeze/upside_pct/downside_pct/change_pct/amount/reject_reason，触发时另含 resonance_count/resonance_axes/space_pct/conflict；top/bottom: `State.to_dict()` 全字段） |
| `factor_version` | 生成该行时的因子版本（t0=1、top=1、bottom=1）；**改因子/特征定义必须 +1** |

**`candidate_outcomes`**：前向收益标签（**原始方向，不打方向符号**，离线规则自己决定方向）。

| 列 | 说明 |
|---|---|
| `kind` / `code` / `bar_key` / `date` | 业务键（与 candidate_panel 对应） |
| `status` | `ok` 已算出 / `unavailable` 当日走完但尾盘窗口跨日算不出 / `expired` 超 min5 保留期仍无数据 |
| `fwd_ret_15/30/60` | 相对候选 `price` 的原始收益 %（=3/6/12 根 5 分钟 bar，不跨交易日） |
| `mfe_30` / `mae_30` | 30 分钟窗口内最高/最低价相对入场价的偏移 %（原始方向；窗口从 `idx+1` 起，排除含信号的那根 bar 以避免前视） |
| `fwd_close_30` | 30 分钟窗口末收盘价 |
| `computed_at` | 计算时间 |

口径与 `backtest_t0_events.py` 一致：入场价=候选记录的 `price`；前向收益从「第一根 `dt >= ts` 的 bar」到 `idx+horizon_bars`；不跨交易日。MFE/MAE 窗口从 `idx+1` 起（`bars[idx]` 以结束时间标注、high/low 含信号前价格，纳入即前视偏差）。盘中/缺收盘 bar 时**不落库**，下次重试（避免半截标签被永久冻结）。

### 2.2 数据质量检查（周度，后续可脚本化）

- 每日 `t0` ≈ 盯盘标的数 × 48 bars/日；`top`/`bottom` ≈ 雷达池标的数 × 48；某日缺量 → 查 `T0MonitorThread` 是否在跑 / 是否非交易日。
- 标签覆盖率：`ok / (ok + unavailable + expired)`；`expired` 应为 0（若出现说明某天漏跑补标）。
- `factor_version` 单一性：同一评估窗口内若混了多个版本，先分段再比。
- 标的池（watchlist/holdings/行业代理 ETF）会变：离线分析按行取特征，不假设标的集合固定；跨日比较时注明 universe 变化。

### 2.3 待补数据/字段（后续迭代）

- [ ] **盘中提醒候选面板**（资金流转向 / 峰谷折返 / 量价背离 / 加减仓 / 分时形态）：勾子在 `app/analyzer.py`、`app/alert_journal.py` 和主循环 `_run_once_new`；量大，需要先评估每轮全量落库的成本，可能只落「候选打分表」。
- [ ] **可成交价/滑点模型**：当前入场价=信号价（与事件回测一致，偏乐观，限价单未必成交）。补标时额外记录 `next_bar_open`（下一根 5min 开盘价）或中间价，离线可做保守口径对照。
- [ ] **每日 regime 落库**：权重/分层需要按日期对齐的市场 regime。`state/regime.json` 只有最新值；后续在收盘流程存 `(date, regime)`（或离线用指数日K重算 `board_regime_at`）。
- [ ] **每日市场环境快照**（可选）：上证/深成/创业板/中证1000 当日涨跌幅、成交额、广度，供分层/归因。

---

## 3. 评估方法学（样本够之后的实施规范）

### 3.1 样本与标签

- 统一用 `candidate_panel JOIN candidate_outcomes`（`status='ok'`，并按需过滤 `fwd_ret_30 IS NOT NULL`）；15/30/60 分钟窗口分开报，不混算。
- 规则方向：`dir_ret = +raw`（看多）或 `-raw`（看空）；胜 = `dir_ret ≥ cost`（默认 cost=0.2%，敏感性 0.1/0.2/0.3 各跑一遍）。
- 样本单位 = 一行 `(kind, code, bar_key)`；相邻 bar 前向窗口重叠 + 同标的同大盘高度相关 → **不能按独立事件算二项 CI**，必须按日 block bootstrap（见 3.4）。
- 只比较「同一规则族、同一 horizon、同一 universe」口径下的结果。

### 3.2 时间衰减权重

- `w_i = exp(-Δt_i / τ)`，`Δt_i` 按**交易日**（用行 `date` 在交易日历中的序号差，不用自然日，避免周末/长假扭曲）。
- 起始候选 `τ ∈ {20, 40}` 交易日（半衰期 `h = τ·ln2 ≈ 14 / 28` 交易日）；`τ` 自身也是待验证超参，不在同一轮里和规则参数一起搜。
- 有效样本量（Kish）：`n_eff = (Σw_i)² / Σw_i²`；**样本门槛按 n_eff 算，不按原始 n**。
- **加权与不加权结果都要报，方向一致才采信**；不一致 = 结论依赖 recent 窗口或样本太少，不调参。
- 分层：按 regime（熊/震荡/牛）、时段（早盘/盘中/午后）、kind/等级分别看，要求不出现「整体为正但某 regime 反转」的隐蔽失效。

### 3.3 时间序 walk-forward

- 严禁随机切分（前向窗口重叠泄漏）。按交易日切：训练窗口 = 截至 T 日全部数据（+衰减权重）；测试 = T+1..T+K（建议 K=5 或 10 交易日）；滚动前进。
- Purge/embargo：按日切分时自然满足（前向窗口不跨日）；若将来做分钟级切分，训练与测试间至少留 ≥ 前向 horizon 的空隙。
- 参数/阈值**只能**在训练窗内选；测试窗只用于打分。选参时看训练窗内各滚动折的稳定性，而不是挑单折最优。
- 样本要求：至少 20 个测试交易日（跨 ≥2 种 regime），最好 60 交易日面板之后开始做完整 walk-forward。

### 3.4 置信区间与基线对照

- **按日 block bootstrap**：对交易日有放回重采样（保留日内的全部行/相关性），1000 次；报加权胜率/期望收益的 95% CI 与下界。
- **随机基线**：同一标的、同一交易日随机取时点（或对候选行随机赋方向）算同期胜率/均值，作为增量对照；规则必须**显著高于**随机基线，而不只是「显著高于 50%」。
- 同时报「当前配置」在同一测试窗的基线 performance（增量 = 新配置 − 当前配置）。

### 3.5 指标集（每次评估固定输出）

`n`、`n_eff`、交易日数、胜率（±CI）、平均/中位 `dir_ret`、扣成本期望收益、`mfe_30/mae_30` 均值、盈亏比、信号频率（次/日/标的，防止只靠极少数信号支撑）、按日胜率极差、分 regime/时段表现。

### 3.6 目标函数与约束（替代「拟合收益最大」）

**选择规则**：在满足全部约束的候选参数中，取**测试窗（滚动平均）扣成本期望收益的下置信界**最高者。

硬约束（任一不满足即淘汰）：
- 关键子组 `n_eff ≥ 150`，测试覆盖 ≥ 20 交易日、≥ 2 种 regime；
- 加权与不加权结果方向一致；前半/后半测试窗不反转；
- 对随机基线的增量 95% CI 下界 > 0；
- 参数改动 ≤ 2 个 knob、粗网格（每 knob ≤ 5 档）、单调方向符合逻辑；
- 小桶用 **Beta-Binomial 收缩**（以基线/父组为先验）后再比较，不直接取极值桶。

### 3.7 多重比较控制

- 先写「预注册假设」（来自描述性阶段 + 业务逻辑），再验证；不在同一轮里扫几十个桶挑最高。
- 同时检验的桶/假设数 ≥ 10 时做 Benjamini-Hochberg FDR 校正（或对胜率 CI 做 Bonferroni）；只接受校正后仍显著的。
- 单日/单桶 n<50 一律当噪声忽略（沿用 `backtest_t0_events.py` 的 ⚠ 约定）。
- 新规则必须在**独立时间段**（最后一段完全没参与过选参的 holdout，或之后 2~4 周的 shadow 期）复现。

---

## 4. 可调对象与不可调对象

**可以调（作用于已落库特征的后置打分/门控）**：
- t0：条件满足度 `prob` 使用方式/权重、共振轴权重或门槛、`min_rr_buy/min_rr_sell` 及动态调整、cooldown、`sell` 侧与 `buy` 侧是否分开权重；
- top/bottom：等级触发条件里的阈值、空间/盈亏比门槛、适用性筛选；
- 任何规则都从 `candidate_panel.features` 的已有字段计算，可离线重放。

**不可直接调（会改变候选生成/样本分布）**：
- 改变 `features` 的计算定义（如改 BB 挤压判定、改 RR 公式）→ 必须先 `factor_version += 1`，旧面板数据与新版本得分口径不可比；若必须改，需新版并行积累 ≥ 20 交易日再评估；
- 改监控标的池/扫描频率 → 同样记录变更日期，跨版本评估要分段或仅用共同 universe。

**每次参数变更必须记录**：日期、参数 diff、依据的测试窗与指标、`factor_version` 递增、回滚条件。

---

## 5. 实施阶段与门槛（Roadmap）

| 阶段 | 时间/门槛 | 动作 | 产出 |
|---|---|---|---|
| **P0 数据积累（当前）** | 2026-12-24 起 ≥ 3 个月（~60 交易日），跨 ≥2 regime | 每日两条命令；周度质量检查；不改任何参数 | 完整 `candidate_panel` + `candidate_outcomes`；数据质量报告 |
| **P1 描述性评估（不调参）** | 面板 ≥ 20 交易日（约 2027-01 下旬起可先跑） | 写评估脚本：带衰减权重/不加权的分桶表（概率桶、共振、RR、时段、regime、level...）；计算 n_eff；按日 block bootstrap | 「假设清单」+ 每假设样本量/CI，标出不满足 n_eff 的 |
| **P2 离线重放 + 候选参数** | 面板 ≥ 60 交易日，假设清单里至少 1 个过门槛 | 在 `candidate_panel` 上重放规则（离线合成信号），walk-forward 训练窗内粗网格搜 1-2 个 knob；Beta-Binomial 收缩 | 候选参数集（每个 ≤2 knob）+ 训练窗报告 |
| **P3 样本外验证 + shadow** | P2 产出 | 用未参与选参的 holdout 时段评估；通过后新参数以 shadow 模式并行 2-4 周（只记录不推送/不指导操作） | 样本外报告 + shadow 期对比报告 |
| **P4 小步上线 + 监控** | P3 全部达标 | 按 1-2 knob 小步切换；`factor_version` +1；盯滚动 10 日胜率/期望是否低于基线 −2σ | 变更记录 + 回滚预案（低于阈值即回滚） |

**P0 期间仍可做的准备工作（不依赖样本量）**：
- [x] 评估脚本 `tools/eval_candidate_panel.py` 骨架（2026-12-24 已完成）：读 DuckDB → 全候选 raw / 已触发方向分桶（按 kind 的 t0/top/bottom 因子组）→ 衰减加权 vs 不加权 + Kish `n_eff`（并报 τ=20 参考）→ 按日 block bootstrap CI → 全候选同方向基线 → 表格 + JSON（`state/panel_eval_result.json`）。测试：`tests/test_eval_candidate_panel.py`；
- [ ] `alert` 候选面板（提醒类）与 `next_bar_open` 可成交价字段；
- [ ] 每日 regime 落库；
- [ ] `JSON` 规则描述格式（如 `{kind, signal, filters, score_weights, threshold}`）与 `t0_monitor.py` 评分代码的映射表，确保「离线重放」与「实时实现」共用同一函数。

---

## 6. 计算示例（后续脚本按此实现）

DuckDB 读取 + 加权分桶（示意，`τ` 按交易日序号差）：

```sql
WITH base AS (
  SELECT p.kind, p.code, p.bar_key, p.date, p.signal, p.label,
         p.factor_version, p.features,
         o.fwd_ret_15, o.fwd_ret_30, o.fwd_ret_60, o.mfe_30, o.mae_30
  FROM candidate_panel p
  JOIN candidate_outcomes o USING (kind, code, bar_key)
  WHERE o.status = 'ok' AND o.fwd_ret_30 IS NOT NULL
),
ranked AS (
  SELECT *, ROW_NUMBER() OVER (ORDER BY date) AS d_rank,
         MAX(date) OVER () AS max_date
  FROM base
),
last_rank AS (SELECT MAX(d_rank) AS r FROM ranked)
SELECT *,
       EXP(- (last.r - ranked.d_rank) / 40.0) AS w   -- τ=40 交易日
FROM ranked, last_rank last;
```

加权胜率 / n_eff（伪代码）：

```
w_i = exp(-(d_max - d_i)/τ)
win_i = 1 if dir_ret_i >= cost else 0
wr_weighted   = Σ w_i·win_i / Σ w_i
n_eff         = (Σ w_i)^2 / Σ w_i^2
```

按日 block bootstrap（伪代码）：

```
days = unique(dates)
for b in 1..1000:
    sample days with replacement (same size)
    compute weighted WR / mean dir_ret over resampled rows
CI = percentile([2.5, 97.5])
```

---

## 7. 明确不做（红线）

1. 不用「样本内拟合/训练窗收益最大」当选参目标。
2. 不在样本不足（<20 交易日 / 子组 n_eff<150 / 未跨 2 regime）时调任何权重或阈值。
3. 不做随机切分 / 按事件算独立 CI。
4. 不从几十个桶里挑最高胜率桶当结论（必须预注册 + FDR 校正）。
5. 不用单日、单标的结果推翻/确立规则（单日方差 8%~70% 是常态）。
6. 改了特征定义却不升 `factor_version`、混版本比较。
7. 用信号价当成交价做最终结论（保守口径需 `next_bar_open` 对照，扣成本+滑点）。
8. 一次性大改（>2 knob）或频繁重调（<20 交易日一次）。

---

## 8. TODO 清单（对应文件）

- [x] `tools/eval_candidate_panel.py` **P1 描述性分桶骨架**（已完成 2026-12-24：加权/不加权 + n_eff + 按日 block bootstrap + 全候选基线；**P2 部分待补**：离线规则重放、walk-forward 滚动切分、随机方向/随机时点基线、FDR 校正）。
- [ ] `app/intraday_panel.py` 扩展：`next_bar_open` 可成交价；提醒类 `alert` 候选（等 analyzer 侧候选口子明确）。
- [ ] 每日收盘流程（或 `tools/label_candidate_panel.py`）追加：`(date, regime)` 落库。
- [ ] 规则描述与实时评分共用函数的映射（避免离线/在线两套逻辑漂移）。
- [ ] P2/P3 的 shadow 模式开关（`watchlist_config.json` 增加参数版本字段，仅记录不提示）。
