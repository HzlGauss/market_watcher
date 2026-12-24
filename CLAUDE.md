# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A real-time A-share market monitoring and analysis system ("盯盘雷达"). Monitors ETFs, indices, and stocks via Sina Finance API, analyzes anomalies with technical indicators, generates AI-driven commentary via DeepSeek, and pushes alerts to WeChat via ServerChan.

## Commands

**运行环境**：示例沿用 `py` —— `py` 是 Windows 的 Python launcher，macOS/Linux 上没有，改称 `python3`（系统 python 未装 duckdb/pandas）。**依赖本地 DuckDB/marketdb 的脚本**（凡 import `app/kline_local` / `marketdb` 的：left-side / right-side / golden-pit / bottoming / td-sequential / doubling-stock / sector-beta / 本地库同步等）要用装了 duckdb/marketdb 的解释器：优先 `.env` 的 `MARKETDB_PYTHON`；未配时 `app/kline_local.py` 按平台自动探测 conda（Windows `%USERPROFILE%\miniconda3\python.exe`，macOS/Linux `~/miniconda3/bin/python3`）。本机 macOS 当前为 `/Users/hanzhanli/miniconda3/bin/python3.13`。`app/kline_local.ensure_marketdb_interpreter()` 会尝试自动切，目前仅 sector-beta、scan_position 接入。用错解释器时本地库会静默回退新浪并触发 456 限流。

### 运行与开发

```bash
python __main__.py                 # 交互菜单（入口为仓库根 __main__.py，不是包；见「已知问题」）
pip install -e ".[dev]"            # 安装依赖（akshare 是硬依赖）
black . && isort . && ruff check . && mypy app/
pytest                             # 全部测试 + 覆盖率（当前 18 个测试文件）
pytest tests/test_config.py -v
```

### 本地库同步与维护（离线层，用装了 duckdb/marketdb 的解释器）

```bash
py tools/marketdb_local.py bootstrap                  # 安装 + 建库 + 全量同步
py tools/marketdb_local.py sync                       # 增量同步（自动 skip/incremental/full）
py tools/marketdb_local.py sync-financials            # 三张报表落库
py tools/marketdb_local.py sync-valuation             # 估值快照逐日累积
py tools/marketdb_local.py sync-valuation-history     # 估值历史回填（自上市起）
py tools/marketdb_local.py status | symbols | daily | panel | streaks
py tools/marketdb_local.py screen-bluechip            # 全市场白马蓝筹基本面筛选
py tools/marketdb_local.py screen-golden-pit          # 全市场黄金坑技术初筛
py tools/marketdb_local.py screen-bottoming           # 全市场磨底技术初筛

py tools/sync_etf_kline.py full|daily|status          # 持仓ETF日K（etf_kline.duckdb）
py tools/sync_etf_share.py full|daily|status|net <代码> [--days N]   # ETF份额/净申赎（etf_share.duckdb）
py tools/etf_premium.py [选项]                        # 全市场ETF折溢价 + 持仓ETF全景（etf_premium.duckdb）
py tools/backfill_intraday_flow.py [代码...] [--sleep 2]   # 当日1分钟资金流回补落库
py tools/label_candidate_panel.py [--days 15] [--no-refresh]   # 候选面板前向收益补标（收盘后）
py tools/eval_candidate_panel.py [--kind all|t0|top|bottom] [--horizon 30] [--tau 40] [--cost 0.2] [--min-n 20] [--days 0] [--bootstrap 500]   # 候选面板P1描述性评估
```

### 本地数据查询

```bash
py tools/local_query.py <代码> [名称] [日K天数]       # 基本面/估值分位/日K/资金流/5分钟K 一条命令
```

### 数据 / 资讯 / 财务查询

```bash
py .claude/skills/fund-flow/query_fund_flow.py <代码> [名称] [天数]
py .claude/skills/financial-query/query_finance.py <自然语言问题>
py .claude/skills/financial-query/query_rating.py <代码> [名称]
py .claude/skills/macro-data/query_macro.py [cpi|ppi|all] [月份数]
py .claude/skills/news-search/search_news.py <关键词> [小时]
py .claude/skills/akshare-news/flash_news.py [关键词] [条数] [--tag 栏目]
py .claude/skills/akshare-news/stock_news.py <代码> [名称]
py .claude/skills/akshare-news/topic_news.py [数量] [--important] [--all]
py .claude/skills/stock-analysis/analyze_stock.py <代码> [名称] [天数]
py .claude/skills/fund-analysis/analyze_fund.py <代码> [名称]
py .claude/skills/ipo-analysis/analyze_ipo.py <代码> [名称]
py .claude/skills/mock-portfolio/mock_portfolio.py [买入|卖出|撤单|持仓] [参数]
```

### 盘中 / 盯盘

```bash
py .claude/skills/intraday-signal/analyze_intraday.py <代码> [名称] [天数]
py .claude/skills/intraday-signal/scan_t0.py [数量]
py .claude/skills/intraday-signal/scan_position.py [数量]
py .claude/skills/t0-query/query_t0.py [代码]
py .claude/skills/intraday-alerts/query_intraday_alerts.py [代码/名称] [--type 转向|峰谷|背离|加减仓] [--date YYYY-MM-DD] [--days N] [--latest] [--asc]
py .claude/skills/intraday-top/scan_intraday_top.py [指数|持仓|代码列表] [--top|--bottom] [--backtest 20]
py .claude/skills/auction/scan_auction.py [板块/行业|代码列表] [数量]
py .claude/skills/close-drift/scan_close_drift.py [板块/行业|代码列表] [数量]
```

### 复盘

```bash
py .claude/skills/closing-recap/recap_holdings.py [--backfill]
py .claude/skills/midday-recap/midday_holdings.py [--backfill]
py .claude/skills/market-watch/scan_market_watch.py
```

### 选股扫描

```bash
py .claude/skills/left-side/scan_left_side.py <板块/行业|白马蓝筹|CSV路径|全市场> [输出数量]
py .claude/skills/right-side/scan_right_side.py <板块/行业|白马蓝筹|CSV路径|全市场> [输出数量]
py .claude/skills/bottoming/scan_bottoming.py <板块/行业|白马蓝筹|CSV路径|全市场> [输出数量]
py .claude/skills/golden-pit/analyze_golden_pit.py <代码> [名称] [天数]
py .claude/skills/golden-pit/scan_golden_pit.py [输出数量]           # 默认指数成分池
py .claude/skills/golden-pit/scan_golden_pit.py 全市场 [输出数量]
py .claude/skills/dragon-pullback/analyze_dragon_pullback.py <代码> [名称] [天数]
py .claude/skills/dragon-pullback/scan_dragon_pullback.py [回溯天数] [输出数量]
py .claude/skills/support-box/scan_support_box.py <板块/行业> [输出数量]
py .claude/skills/td-sequential/analyze_td.py <代码> [名称] [天数]
py .claude/skills/td-sequential/scan_td.py <板块/行业|持仓|白名单/CSV|代码列表> [输出数量] [--sell]
py .claude/skills/doubling-stock/scan_doubling.py [输出数量] [--no-age] [--include-st]
py .claude/skills/etf-screen/screen_etf.py [类型|关键词] [输出数量]
py .claude/skills/sector-beta/scan_sector_beta.py [数量] [--history]
py .claude/skills/stock-screen/screen_stock.py <自然语言条件> [数量]
py .claude/skills/etf-holdings/query_etf_holdings.py [趋势天数]
py .claude/skills/etf-grid/analyze_etf_grid.py <代码> [名称] [天数]
py .claude/skills/adaptive-grid/analyze_grid.py <代码> [名称] [天数]
```

### 板块 / 情绪

```bash
py .claude/skills/market-heat/scan_market_heat.py [涨幅榜数量] [跌幅榜数量]
py .claude/skills/limit-analysis/scan_limit.py [日期YYYYMMDD]
py .claude/skills/sector-flow/query_sector_flow.py [周期] [板块类型]
py .claude/skills/holdings-news/scan_holdings_news.py [小时]
```

### 回测

```bash
py .claude/skills/t0-query/backtest_t0_events.py [--source all|t0|top|bottom|alert] [--horizon 30] [--min-n 3] [--rebuild] [--refresh]
py .claude/skills/dragon-pullback/backtest_dragon_pullback.py [回测日期数]
py .claude/skills/left-side/backtest_left_side.py [回测日期数]
py .claude/skills/right-side/backtest_right_side.py [回测日期数]
py .claude/skills/intraday-signal/backtest_intraday.py [回测日期数]
py .claude/skills/bottoming/backtest_bottoming.py [回测日期数]
```

## 本地数据优先（先查本地，勿外网搜）

**查个股/ETF 的基本面（ROE/毛利率/净利同比）、估值历史分位（PE/PB）、历史日K、当日资金流、5分钟K 时，一律先查本地 DuckDB，本地没有再走远端（妙想/同花顺/新浪/WebSearch）。** 本地数据源速查：

| 数据 | 位置 | 读法 |
|---|---|---|
| 基本面（ROE/毛利率/负债率/营收/净利同比/经营现金流） | `data/market.duckdb`（fin_income/balance/cashflow） | `app/fundamental_local.financial_snapshot(code)` |
| 估值历史分位（PB/PE 3年/5年/上市以来） | `data/market.duckdb`（valuation_daily，历史回填到 2018 起） | `app/fundamental_local.valuation_percentile_multi(code)` |
| 历史日K（前复权，A股） | `data/market.duckdb`（raw_kline_daily + 复权因子） | `app/kline_local.fetch_daily_local_first(code, market)` |
| 历史日K（前复权，持仓ETF） | `data/etf_kline.duckdb`（marketdb dump 无 ETF，另建） | `app/etf_kline_local.read_daily(code, market)`（`fetch_daily_local_first` 对 ETF 号段自动走此库） |
| 当日资金流（五档净流入时序） | `data/fund_flow_intraday.duckdb`（东财可用时 1 分钟全量回补，封禁时单点快照） | `app/intraday_store.latest_snapshot(code)`；完整分钟序列 `app.data_fetcher.fetch_fund_flow_intraday_series(code, market)`（东财 `fflow/kline/get?klt=1&lmt=0`），落库用 `app/intraday_store.write_series` |
| 5分钟K（保留15自然日） | `data/min5.duckdb` | `app/min5_local.read_history(code, market)` |
| 盘中候选面板（做T/顶底每轮全量候选因子 + 前向收益，长期保留） | `data/intraday_panel.duckdb`（candidate_panel / candidate_outcomes） | `app/intraday_panel`（T0MonitorThread 每轮扫描 upsert；`tools/label_candidate_panel.py` 收盘后补标；设计与实施规范见仓库根 `INTRADAY_PANEL_REWEIGHTING_PLAN.md`） |
| 分层广度 regime（离线预计算，盘中读取） | `state/regime.json` | `app/regime.py`（`get_regime()`） |
| ETF份额（官方盘后申赎口径：沪市逐日精确 + 深市快照T+1推断） | `data/etf_share.duckdb` | `app/etf_share_local.net_subscribe(code, days)`（净申赎=当日-上日份额） |
| ETF五档资金流 + 估值分位（盘后落库缓存） | `data/etf_metrics.duckdb` | `app/etf_metrics_cache`（盘后读缓存、盘中实时；主菜单E/etf-holdings skill 共用） |
| ETF 全市场折溢价 + 持仓ETF全景 | `data/etf_premium.duckdb`（`ETF_PREMIUM_DB_PATH` 可覆盖） | `tools/etf_premium.py`（主菜单 E / etf-holdings 共用） |
| 行业景气落库 | `data/sector_beta.duckdb` | sector-beta skill |

一键查全部：`py tools/local_query.py <代码> [名称] [日K天数]`。三张报表同步到最新报告期、估值逐日同步到当日，故「净利同比 / PB分位」这类对比先跑本地，别去 WebSearch。

**美股/港股/海外行情（含盘前盘后价、隔夜走势）：本地 DuckDB 无此数据，直接走妙想 `query`（`py .claude/skills/financial-query/query_finance.py 英伟达 盘后 最新价 涨跌幅`）。美股代码带 `.O`/`.N` 后缀（NVDA.O/AMD.O/TSM.N），有「美股盘后价格/美股盘后涨跌幅」字段；美股指数如费半 `SOX.GI`。查美股/海外行情一律先妙想，勿 WebSearch。**

## Skills

每个 skill 的完整用法、数据源与阈值见 `.claude/skills/<name>/SKILL.md`（其 `description` 已声明触发词，此处仅索引 + 消歧）。共 36 个：

| skill | 定位 | 消歧 / 注意 |
|---|---|---|
| `fund-flow` | 单标的近 N 日主力资金流（妙想五档） | 需 `MX_APIKEY` |
| `financial-query` | 自然语言查行情/财务/资金流/筹码/估值/分红；`query_rating.py` 查评级+目标价 | 先查本地，本地无再走此 |
| `macro-data` | CPI / PPI 月度数据（akshare） | 妙想取不到宏观 |
| `news-search` | 关键词搜资讯/公告/研报（妙想） | 单次搜索；批量持仓消息走 `holdings-news` |
| `akshare-news` | 免费实时快讯 / 个股新闻 / 深度专题 | 与 `news-search` 互补：免费实时，无研报评级 |
| `stock-analysis` | 个股诊股（基本面+K线+资金流+资讯+估值分位+筹码+研报） | ETF 自动切维度 |
| `fund-analysis` | 场外主动基金诊基 | 场内 ETF 走 `etf-grid`/`stock-analysis` |
| `ipo-analysis` | 打新申购（新股/新债破发概率+评分） | 需 akshare |
| `mock-portfolio` | 妙想模拟盘持仓/买卖/撤单 | 需先绑定模拟账户 |
| `intraday-signal` | 盘中决策：单标的仓位+做T挂单；批量 `scan_t0` / `scan_position` | 主动拉一次；读监控快照走 `t0-query` |
| `t0-query` | 读 `state/t0_signals.json` 做T信号快照；含 `backtest_t0_events` 统一回测 | 纯读 JSON；需先跑监控 |
| `intraday-alerts` | 回查 `state/intraday_alerts.jsonl` 盘中提醒（转向/峰谷/背离/加减仓） | 纯读 JSONL |
| `intraday-top` | 日内顶底雷达 L1-L3 / B1-B3 + 向上空间/盈亏比 + 内置监控线程 | **仅高β有效**；上证50/沪深300/红利只作参照 |
| `auction` | 早盘竞价强弱分层 | 仅 A 股；需 `HITHINK_FINANCE_API_KEY` |
| `close-drift` | 尾盘 14:56 vs 15:00 漂移（抢筹/砸盘） | 需收盘后跑 |
| `market-watch` | 大盘 8 指数+广度+板块+两融 → 进攻/防守 | 免费无 key |
| `closing-recap` | 收盘复盘：holdings `show_flow=1` 走势+资金流+阶段 → 短期操作；写 memory | 与 `midday-recap` 同源 |
| `midday-recap` | 中午复盘（上午半日口径 + 下午操作挂单价），覆盖写同一 memory 文件 | 午间 11:30-13:00 跑；收盘复盘会覆盖它 |
| `left-side` | 左侧选股：超跌→缩量→超卖→企稳→未破长期趋势 | 板块/白名单/全市场 |
| `right-side` | 右侧选股：均线多头→放量突破→MACD→涨幅强度 | 与 `left-side` 镜像 |
| `bottoming` | 磨底：止跌→横盘→缩量→时长→企稳→未启动 | 比 left-side 稳、比 right-side 早 |
| `support-box` | 单一维度：箱体极低位 + 强支撑 | 不含基本面/缩量/超卖，要叠加左侧走 `left-side` |
| `golden-pit` | 黄金坑：白马深坑缩量企稳；`全市场` 版 SQL 初筛→技术→基本面拆错杀/暴雷 | 牛市浅回调、熊市深坑；微盘深坑排除 |
| `dragon-pullback` | 龙回头：龙头缩量浅回调二次启动 | 批量版从涨停池筛 |
| `td-sequential` | 序列九转（低9/高9 + 倒计时13） | **非独立信号**，须叠加支撑/缩量/企稳 |
| `doubling-stock` | 翻倍股启动前：微盘<20亿+回撤>40%+上市2-5年+盈利加速/转正 | 净利≤0→亏损须先于同比；微盘载体多为北交所 920xxx |
| `etf-screen` | 全市场 ETF 四维打分（规模流动/动量趋势/估值分位/资金流份额） | 免费层无 key；估值/申赎走妙想 |
| `etf-holdings` | 持仓 ETF 全景：折溢价+估值分位+五档资金流+净申赎+近N日趋势 | 与主菜单 E 共用逻辑 |
| `etf-grid` | ETF 等距网格（箱体/间距/格数/底仓/止损） | 只 ETF；非等距走 `adaptive-grid` |
| `adaptive-grid` | 非等距网格：按支撑压力+筹码峰划档位 | 个股+ETF 通用 |
| `sector-beta` | 行业景气三信号排名（牛股密度/动量/资金流），落库观测 | 自上而下选行业 |
| `sector-flow` | 行业/概念/地域板块资金流排名 | push2 被禁时降级缓存→妙想 |
| `stock-screen` | 轻量自然语言选股（妙想 stock_screen） | 即时查询；重管线走 `smart_screener`/`strong_screener`（主菜单 S/G） |
| `market-heat` | 涨幅/跌幅/龙虎榜 → 热点与避坑方向 | 免费无 key |
| `limit-analysis` | 涨停梯队/炸板率/封单/题材/跌停 → 短线情绪 | 同花顺主源 + akshare 兜底 |
| `holdings-news` | 持仓个股消息面扫描 → 利好/利空排序 | 批量版；单次搜索走 `news-search` |

## Configuration

The app reads from three sources (priority order):

1. **`.env`** — keys: `DEEPSEEK_API_KEY`、`SCT_SENDKEY`(ServerChan)、`MX_APIKEY` / `MX_APIKEY_2`(East Money, optional)、`HITHINK_FINANCE_API_KEY`(同花顺，auction/limit-analysis/doubling-stock 公告核验)、`HITHINK_FLASH_TAG_ID`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_VERIFY_SSL`；本地库路径：`MARKETDB_PYTHON`(本机必需，指向装了 duckdb/marketdb 的解释器)、`MARKETDB_DB_PATH`、`MARKETDB_SRC`、`ETF_KLINE_DB_PATH`、`ETF_SHARE_DB_PATH`、`ETF_METRICS_DB_PATH`、`ETF_PREMIUM_DB_PATH`、`MIN5_DB_PATH`、`INTRADAY_PANEL_DB_PATH`
2. **`watchlist_config.json`** — 16 段：`盯盘设置`、`大模型分析`、`龙虎榜AI分析`、`推送通知`、`提醒阈值`、`北向资金`、`做T监控`、`妙想锚点采样`、`日内顶部雷达`、`加减仓监控`、`国家队监控`、`智能选股`、`强势选股`、`投资报告`、`持仓`、`标的列表`
3. **`watchlist.csv`** / **`holdings.csv`** — preferred over the JSON arrays for watch items and holdings; CSV takes priority when both exist

`Config.__init__` loads JSON then CSV and validates. Missing a required key produces a `ConfigValidationError`.

`watchlist_config.json` 的 `日内顶部雷达` 段：`启用`、`推送微信`、`扫描间隔秒`（默认 60）、`额外标的`（额外纳入的代码列表）。`做T监控` / `国家队监控` / `加减仓监控` 各自有 `启用`、`推送微信`、`扫描间隔秒`。`盯盘设置.扫描间隔分钟` 默认 15（`Config.DEFAULT_SCAN_INTERVAL`），当前配置为 5。

港股标的用 5 位代码（前导零保留，如 `00700`），`market` 留空即自动识别为 HK，`type` 填 `其他` 使告警正常触发。

## Architecture

Monitor mode uses a **producer-consumer** pattern:

```
DataFetcherThread ──(writes quotes/K-lines)──▶ SharedDataPool ◀──(reads)──┬── _run_once_new() scan loop
BackgroundDataCache (fund flow / vol ratio / turnover, 60s) ──────────────┤
                                                                            ├── T0MonitorThread (做T / 加减仓 / 日内顶底，三合一)
                                                                            └── NationalTeamMonitorThread (国家队宽基ETF放量异动，可选)
```

### Key Modules

基础 / 入口

| Module | Role |
|---|---|
| `app/config.py` | `Config` 类 — 加载 JSON+CSV+.env，类型安全属性访问，自动校验 |
| `app/models.py` | 全部 dataclass：`Quote`、`Alert`、`Holding`、`WatchItem`、`SentimentResult`、`AnalysisStats`、`TechnicalSummary`、`ScanRecord`、`DragonTigerRecord` 等 |
| `app/helpers.py` | 业务 helper：按代码前缀识别市场、CSV 校验、时段判断、交易时段检测 |
| `app/utils.py` | 通用工具：日志、`.env` 加载、目录创建、数字格式化 |
| `app/http_client.py` | `HttpClient` — requests.Session 封装（连接池/重试/SSL 开关）；单例：`sina_client`、`eastmoney_client`、`serverchan_client`、`llm_client` |
| `app/data_pool.py` | `SharedDataPool` — quotes + K-lines 线程安全 dict（RLock） |

数据源

| Module | Role |
|---|---|
| `app/data_fetcher.py` | 新浪实时行情解析、北向资金、两融余额、资金流分钟序列（`fetch_fund_flow_intraday_series`）、`BackgroundDataCache`、`NorthFlowFetcher` |
| `app/data_fetcher_thread.py` | `DataFetcherThread` — 守护线程，每 N 秒拉报价，每 10 轮刷 K 线 |
| `app/miaoxiang.py` | 妙想 MiAoxiang API 客户端（`MXClient`）：新闻/数据问答/选股/评级/资金流/模拟盘等 |
| `app/hithink.py` | 同花顺官方金融数据客户端（需 `HITHINK_FINANCE_API_KEY`）：快照/板块/公告/竞价等 |
| `app/tencent_tick_flow.py` | 腾讯分笔（3 秒快照）重算当日 1 分钟五档资金流 — 东财 `fflow` 被封时的降级源 |
| `app/flow_source_router.py` | 当日资金流主源路由 — 粘性主源 + 滞回降级（`FlowSourceRouter`） |
| `app/broker_api.py` | 从券商（东方财富）自动更新持仓 |

本地 DuckDB 层（可选依赖，import 失败时静默降级）

| Module | Role |
|---|---|
| `app/kline_local.py` | A 股前复权日K适配层：`fetch_daily_local_first` / `fetch_daily_hybrid`；`ensure_marketdb_interpreter()` 自动切解释器 |
| `app/etf_kline_local.py` | 持仓 ETF 日K（`etf_kline.duckdb`）：`read_daily` |
| `app/fundamental_local.py` | 基本面快照 `financial_snapshot` + 多窗口估值分位 `valuation_percentile_multi` |
| `app/intraday_store.py` | 当日资金流分钟序列落库/读取：`latest_snapshot`、`write_series`、`pick_day_source`（含新鲜度闸门） |
| `app/min5_local.py` | 5 分钟 K 缓存（`min5.duckdb`，保留 15 自然日）：`read_history` |
| `app/intraday_panel.py` | 盘中候选面板（`intraday_panel.duckdb`）：candidate_panel / candidate_outcomes |
| `app/etf_share_local.py` | ETF 份额（`etf_share.duckdb`）：`net_subscribe` |
| `app/etf_metrics_cache.py` | ETF 五档资金流 + 估值分位盘后缓存（`etf_metrics.duckdb`） |
| `app/regime.py` | 分层广度 regime：`update_regime()` 离线预计算 + `get_regime()` 盘中读取（惰性 import duckdb/pandas） |

分析引擎

| Module | Role |
|---|---|
| `app/technical.py` | 纯 Python 技术指标：RSI、MACD、KDJ、BOLL、OBV、支撑压力（swing+pivot）、ATR；`fetch_historical_kline()`（新浪+AKShare 兜底） |
| `app/analyzer.py` | 市场情绪打分（0-100）、动态阈值调整、异动检测（涨跌幅/量/换手/板块偏离/反转） |
| `app/strategy.py` | 组合策略引擎 — 多指标共振信号（趋势启动、顶部逃顶、波段套利、量价形态） |
| `app/ai_analyzer.py` | 构造 DeepSeek 提示词、调用 `LLMClient`；市场状态、量能验证、策略解读、关键位 |
| `app/llm_client.py` | `LLMClient` — 统一 LLM 封装（session 复用），支持 `LLM_BASE_URL`/`LLM_MODEL`/SSL 开关，`SYSTEM_PROMPTS` 5 个人设 |
| `app/llm_agent.py` | 轻量 tool-calling agent 封装（`LLMAgent` / `AgentTool`） |
| `app/flow_shape.py` | 当日 1 分钟资金流序列 → 路径特征（上午/下午分段、峰值回吐、低点回补、尾盘/近30分钟、翻向次数、超大单vs大单、价流同步）；`read_series / compute_shape / classify_shape_signal / format_shape` |
| `app/t0_factors.py` | 做T因子提取：`classify_axes` / `resonance_count` / `axes_label`（信号落库 + 回测用） |
| `app/key_level_state.py` | 关键位状态机：`evaluate_key_level_state()` + `apply_key_level_to_stage()`（冲过→持有、受阻→减仓、稳住→加仓/暂缓卖、跌破→卖出/暂缓加仓） |
| `app/position_signal.py` | 持仓加减仓量化触发引擎（P2-3） |
| `app/backtest.py` | 回测引擎：对 skill 打分函数做严格历史收益回测 |
| `app/backtest_panel.py` | 全市场日K回测共享层：duckdb 面板加载 + 指标 + regime + 分层报告（离线，顶层用 pandas/numpy） |

筛选

| Module | Role |
|---|---|
| `app/board_pool.py` | 板块/行业 → 成分股池解析（左右侧选股共用；指数成分 akshare + 东财 clist） |
| `app/sector_proxy.py` | 持仓 → 行业代理 ETF 映射（供日内顶底做行业级传导） |
| `app/etf_screener.py` | ETF 底部反转筛选（主菜单 8） |
| `app/smart_screener.py` | 智能选股·热点板块低位吸筹（主菜单 S） |
| `app/stock_screener.py` | A 股底部反转筛选（主菜单 9） |
| `app/strong_screener.py` | 资金强势选股（主菜单 G） |
| `app/ipo_analyzer.py` | 打新申购规则引擎 |

监控 / 落库

| Module | Role |
|---|---|
| `app/t0_monitor.py` | `T0MonitorThread` — 做T/加减仓/日内顶底三合一监控；`evaluate_t0_measure`、`evaluate_position_signal`（`detect_stage` + 关键位状态机修正） |
| `app/intraday_top.py` | 日内顶部雷达核心：L1-L3 顶 / B1-B3 底识别、向上空间/盈亏比、背景标签传导 |
| `app/national_team.py` | `NationalTeamMonitorThread` — 国家队宽基 ETF 放量异动监控（`detect_surge`） |
| `app/alert_journal.py` | 盘中信号日志：`record` / `load_day` / `record_alerts`（写 `state/intraday_alerts.jsonl`） |
| `app/mock_trader.py` | 妙想模拟组合落地桥接（P2-4） |

输出 / 分析报告

| Module | Role |
|---|---|
| `app/presenter.py` | ANSI 彩色控制台输出、Markdown 简报（`monitoring_briefs/`）、关键位表 |
| `app/notifier.py` | ServerChan 微信推送 + 原生桌面通知（Win32 / macOS osascript） |
| `app/reporter.py` | 早/中/晚报生成（LLM），含龙虎榜分析与持仓盈亏，输出 Markdown |
| `app/dragon_tiger.py` | 龙虎榜分析（AKShare）：机构资金、游资追踪、板块资金 |
| `app/dragon_seat.py` | 龙虎榜席位级分析：`SeatType`/`SeatDetail`/`SeatAnalysis`、`classify_seat`、量化席位识别 |
| `app/fund_analyzer.py` | 主动基金分析：评级、风格漂移、经理评价（妙想） |

### Entry Point (`__main__.py`)

交互菜单（`_show_menu()`，18 项）：

- **1-3**：生成并推送投资报告（早/中/晚）via `reporter.py`
- **4**：盯盘模式 — 起 `DataFetcherThread` + 可选 `T0MonitorThread` + `NationalTeamMonitorThread` + `BackgroundDataCache`，循环调 `_run_once_new()` 读 `SharedDataPool`
- **5**：基金分析　**6**：券商同步持仓　**7**：区间收益查询
- **8**：ETF 底部反转　**9**：A股底部反转
- **S**：智能选股（热点板块低位吸筹）　**G**：资金强势选股　**D**：龙虎榜深度分析
- **W**：周报（持仓+自选）　**M**：妙想 AI　**U**：数据同步（日K+估值+持仓ETF日K）
- **E**：ETF 同步（申赎份额+全市场折溢价+持仓ETF全景）　**F**：三张报表落库（财报季后）
- **B**：白马蓝筹筛选（本地库）　**0**：退出

盯盘扫描间隔由 `盯盘设置.扫描间隔分钟` 控制（默认 15，当前配置 5）。LLM 每 10 轮调用一次（`call_llm = (scan_count % 10 == 0)`，`__main__.py:985`），并有 `LLM_COOLDOWN = 1800`（30 分钟冷却，`__main__.py:15,726`）与 `大模型分析.触发方式=仅异动时` 开关。交易时段判断用 `helpers.is_trading_time()`（可配置时段）。

### State Persistence

`state/` 下的运行时落盘（写入方 / 用途）：

| 文件 | 用途 |
|---|---|
| `market_state.json` | 每代码量能快照，跨轮量能对比 |
| `scan_history.json` | `ScanRecord` 列表（`FundScanStatus`/`TechnicalSummary`），信号变化检测 |
| `intraday_alerts.jsonl` | 盘中信号日志（资金流转向/峰谷/背离/加减仓），`alert_journal.py` 写 |
| `t0_signals.json` | 做T信号快照（`t0_monitor` 每轮覆盖写） |
| `t0_signal_events.jsonl` / `t0_event_outcomes.jsonl` | 做T信号事件 + 前向收益标签（`source` 字段区分四类事件） |
| `intraday_top_signals.json` / `intraday_bottom_signals.json` | 日内顶/底当前信号快照 |
| `intraday_top_events.jsonl` / `intraday_bottom_events.jsonl` | 日内顶/底事件历史（等级升级或冷却到期才写） |
| `national_team_events.jsonl` | 国家队宽基 ETF 放量异动事件 |
| `close_drift_latest.json` | 收盘竞价定盘价快照（closing-recap 用） |
| `flow_primary_source.json` | 资金流主源路由状态（`flow_source_router`） |
| `intraday_series.json` | 盘中分时序列缓存 |
| `regime.json` | 分层广度 regime 快照（`regime.py`） |
| `industry_alias.json` / `industry_cache.json` | 行业名归一/缓存 |
| `panel_eval_result.json` | 候选面板 P1 评估结果 |
| `listing_cache.json` / `market_news_cache.json` / `dragon_tiger_history.json` / `sector_flow_cache.json` / `sector_history.json` / `size_tier_map.json` / `morning_cache.json` | 各类缓存 |

## Key Design Decisions

- **pandas/numpy 分层**：离线/批量扫描/回测/落库清洗层（`regime.py`、`backtest_panel.py`、`scan_*`、`backtest_*`）可引 pandas/numpy；**热路径**（`technical.py` 指标、monitor 循环、`data_fetcher_thread`）保持纯 Python。旧的「no numpy/pandas」全局禁令已退役。
- **本地 DuckDB 优先** + 解释器自动切换（`kline_local.ensure_marketdb_interpreter()`）；用错解释器会静默回退新浪并触发 456 限流。
- **CSV-first**：`Config` 优先 CSV（`watchlist.csv` / `holdings.csv`）而非 JSON 数组，便于手工编辑。
- **数据源**：新浪（行情）+ 东财（资金流、龙虎榜）+ 腾讯兜底（量比/换手/分笔资金流）+ 妙想（资讯/选股/评级/模拟盘）+ 同花顺（快照/板块/公告/竞价）。
- **港股支持**（最小可用）：报价 + 日/分钟 K 线（腾讯 `fqkline` + akshare `stock_hk_hist*`）；资金流/量比/换手/两融无数据源保持空（`data_fetcher._is_hk` 短路）。
- **AKShare** 是硬依赖（`pip install -e .` 已装），用于龙虎榜、K 线兜底、ETF 列表、宏观数据等。
- **LLM_BASE_URL / LLM_MODEL** 让 DeepSeek 可替换为任意 OpenAI 兼容端点（本地模型、代理）。
- **`_run_once_new()`** 是盯盘唯一扫描入口 — 读 `SharedDataPool` 的 quotes/K-lines（日K走 `fetch_daily_hybrid`），基于日K构建 `tech_summaries`。

### 已知问题

- `pyproject.toml` 的 `[project.scripts]` 写的是 `market-watcher = "market_watcher.__main__:main"`，但仓库根目录并没有 `market_watcher` 包（入口是根下的 `__main__.py`）。`pip install -e .` 后 `.venv/bin/market-watcher` 会报 `ModuleNotFoundError: No module named 'market_watcher'` —— **启动一律用 `python __main__.py`**。
- `.env.example` 只列了 6 个 key，缺 `HITHINK_FINANCE_API_KEY`、`MARKETDB_PYTHON` 等（以上文 `.env` 清单为准）。
