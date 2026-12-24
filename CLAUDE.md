# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A real-time A-share market monitoring and analysis system ("盯盘雷达"). Monitors ETFs, indices, and stocks via Sina Finance API, analyzes anomalies with technical indicators, generates AI-driven commentary via DeepSeek, and pushes alerts to WeChat via ServerChan.

## Commands

```bash
# Run the application (interactive menu)
python __main__.py

# Install dependencies
pip install -e ".[dev]"

# Format / lint / type-check
black .
isort .
ruff check .
mypy app/

# Run tests
pytest                                    # all tests with coverage
pytest tests/test_config.py -v            # single test file

# Query a symbol's daily fund flow (via Miaoxiang / 妙想)
py .claude/skills/fund-flow/query_fund_flow.py <代码> [名称]

# Backfill today's 1-min fund-flow series into local DuckDB (当日资金流分钟序列回补落库；默认扫 holdings.csv)
py tools/backfill_intraday_flow.py [代码...] [--sleep 2]

# Analyze a single stock (fundamental + K-line + fund flow + news data package)
py .claude/skills/stock-analysis/analyze_stock.py <代码> [名称] [天数]

# Analyze an ETF for grid trading (box range + volatility + grid params)
py .claude/skills/etf-grid/analyze_etf_grid.py <代码> [名称] [天数]

# Adaptive grid for a stock/ETF (非等距网格：支撑/压力/筹码峰落点 + 是否适合网格)
py .claude/skills/adaptive-grid/analyze_grid.py <代码> [名称] [天数]

# Query sector fund-flow ranking (行业/概念/地域板块资金流，今日/5日/10日)
py .claude/skills/sector-flow/query_sector_flow.py [周期] [板块类型]

# Intraday decision (盘中决策：仓位 + 做T挂单)
py .claude/skills/intraday-signal/analyze_intraday.py <代码> [名称] [天数]

# Batch scan holdings for T+0 candidates (做T批量扫描：扫 holdings.csv 列适合做T的 + 挂单价)
py .claude/skills/intraday-signal/scan_t0.py [数量]

# Batch scan holdings for add/reduce position signals (加减仓批量扫描：日K阶段→加/减仓 + 挂单价)
py .claude/skills/intraday-signal/scan_position.py [数量]

# Search financial news/announcements/reports (资讯/新闻/公告/研报搜索)
py .claude/skills/news-search/search_news.py <关键词> [小时]

# Real-time financial flash news (实时财经快讯流：全球快讯，可按关键词过滤)
py .claude/skills/akshare-news/flash_news.py [关键词] [条数] [--tag 栏目]

# Individual stock news (个股新闻：某只股票的东财+同花顺分时新闻)
py .claude/skills/akshare-news/stock_news.py <代码> [名称]

# Hot deep topics (热门深度专题：同花顺置顶/重要深度专题)
py .claude/skills/akshare-news/topic_news.py [数量] [--important] [--all]

# Natural-language financial data query (自然语言金融数据问答)
py .claude/skills/financial-query/query_finance.py <自然语言问题>

# Individual stock institutional rating (个股机构评级 + 一致目标价：买入/增持家数汇总 + 上涨空间)
py .claude/skills/financial-query/query_rating.py <代码> [名称]

# Macro data query (宏观数据查询：CPI/PPI 居民消费/工业生产者出厂价格指数)
py .claude/skills/macro-data/query_macro.py [cpi|ppi|all] [月份数]

# Lightweight natural-language stock screening (轻量智能选股)
py .claude/skills/stock-screen/screen_stock.py <自然语言条件> [数量]

# Mock portfolio management (模拟盘：持仓/资金/委托 + 买卖/撤单)
py .claude/skills/mock-portfolio/mock_portfolio.py [买入|卖出|撤单|持仓] [参数]

# Analyze an open-end mutual fund (主动基金诊基：净值绩效 + 基准 + 评级/持仓/经理/规模)
py .claude/skills/fund-analysis/analyze_fund.py <代码> [名称]

# IPO subscription analysis (打新申购：新股/新债破发概率 + 申购建议)
py .claude/skills/ipo-analysis/analyze_ipo.py <代码> [名称]

# Dragon-pullback detection (龙回头：单股龙头缩量回调二次启动判断)
py .claude/skills/dragon-pullback/analyze_dragon_pullback.py <代码> [名称] [天数]

# Dragon-pullback batch scan (龙回头批量扫描：从涨停池找候选)
py .claude/skills/dragon-pullback/scan_dragon_pullback.py [回溯天数] [输出数量]

# Golden-pit detection (黄金坑：单股白马/蓝筹深坑缩量企稳判断)
py .claude/skills/golden-pit/analyze_golden_pit.py <代码> [名称] [天数]

# Golden-pit batch scan (黄金坑批量扫描：默认指数成分池，或「全市场」B1纯技术全扫+基本面兜底)
py .claude/skills/golden-pit/scan_golden_pit.py [输出数量]
py .claude/skills/golden-pit/scan_golden_pit.py 全市场 [输出数量]

# Doubling-stock pre-launch screen (翻倍股启动前筛选：微盘<20亿+超跌>40%+上市2-5年+盈利加速/转正，本地 DuckDB)
py .claude/skills/doubling-stock/scan_doubling.py [输出数量] [--no-age] [--include-st]

# Golden-pit whole-market SQL pre-screen (全市场黄金坑技术初筛：回撤+站半年线+缩量，本地 DuckDB)
py tools/marketdb_local.py screen-golden-pit

# Bottoming whole-market SQL pre-screen (全市场磨底技术初筛：止跌+横盘+缩量，本地 DuckDB)
py tools/marketdb_local.py screen-bottoming

# Sync holdings ETF daily K-line to local DuckDB (marketdb dump 无 ETF，另建 etf_kline.duckdb)
py tools/sync_etf_kline.py full     # 全历史回填（分片覆盖 5 年窗口上限）
py tools/sync_etf_kline.py daily    # 收盘后增量（近 250 交易日 upsert 自愈缺口）
py tools/sync_etf_kline.py status   # 落盘状态

# Sync ETF share (official 盘后申赎口径份额) to local DuckDB (etf_share.duckdb)
py tools/sync_etf_share.py full [--days 250]     # 全历史回填最近 N 交易日（两市逐日，免费无 key）
py tools/sync_etf_share.py daily [--days 5]      # 收盘后增量（沪市逐日 + 深市日频，两市自愈最近 N 日）
py tools/sync_etf_share.py status [代码...]       # 落盘状态 + 最新净申赎

# Holdings ETF panorama (持仓ETF全景：折溢价+估值分位+五档资金流+净申赎+近N日趋势 单表)
py .claude/skills/etf-holdings/query_etf_holdings.py [趋势天数]
py tools/sync_etf_share.py net <代码> [--days N]  # 单只 ETF 近 N 日净申购/净赎回序列

# Bottoming scan (磨底：止跌横盘缩量打底阶段扫描)
py .claude/skills/bottoming/scan_bottoming.py <板块/行业|白马蓝筹|CSV路径|全市场> [输出数量]
py .claude/skills/bottoming/backtest_bottoming.py [回测日期数]

# Market-heat scan (市场热度雷达：涨幅榜/跌幅榜/龙虎榜 → 热点与避坑方向)
py .claude/skills/market-heat/scan_market_heat.py [涨幅榜数量] [跌幅榜数量]

# Left-side scan (左侧选股：板块/行业/白马蓝筹白名单/全市场 超跌埋伏候选扫描)
py .claude/skills/left-side/scan_left_side.py <板块/行业|白马蓝筹|CSV路径|全市场> [输出数量]

# Right-side scan (右侧选股：板块/行业/白马蓝筹白名单/全市场 放量突破候选扫描)
py .claude/skills/right-side/scan_right_side.py <板块/行业|白马蓝筹|CSV路径|全市场> [输出数量]

# Strong-support + box-extreme-low scan (强支撑+箱体极低位选股：单维度技术筛选)
py .claude/skills/support-box/scan_support_box.py <板块/行业> [输出数量]

# TD Sequential single-symbol analysis (序列九转单标的：低9/高9 + 倒计时13 + 参考位，ETF/个股通用)
py .claude/skills/td-sequential/analyze_td.py <代码> [名称] [天数]

# TD Sequential batch scan (序列九转批量扫描：默认低9见底/--sell高9见顶，持仓/板块/白名单/代码列表)
py .claude/skills/td-sequential/scan_td.py <板块/行业|持仓|白名单/CSV|代码列表> [输出数量] [--sell]

# ETF multi-dimension screen (全市场ETF筛选：规模流动性/动量趋势/估值分位/资金流份额四维打分)
py .claude/skills/etf-screen/screen_etf.py [类型|关键词] [输出数量]

# Market watch (大盘盯盘：8指数+广度+板块资金流+两融 → 大盘强弱/进攻防守)
py .claude/skills/market-watch/scan_market_watch.py

# Limit-up/down analysis (涨跌停分析：涨停梯队/炸板率/封单/题材/跌停 → 短线情绪周期)
py .claude/skills/limit-analysis/scan_limit.py [日期YYYYMMDD]

# Auction scan (早盘竞价雷达：个股竞价强弱 + 全市场短线风向标 → 竞价情绪)
py .claude/skills/auction/scan_auction.py [板块/行业|代码列表] [数量]

# Close-drift scan (尾盘资金方向：14:56连续竞价价 vs 15:00收盘竞价价 → 尾盘抢筹/砸盘)
py .claude/skills/close-drift/scan_close_drift.py [板块/行业|代码列表] [数量]

# Query current T+0 signal snapshot (做T信号快照查询：某标的最新买/卖挂单价 + 支撑压力)
py .claude/skills/t0-query/query_t0.py [代码]

# Unified intraday signal backtest (盘中信号统一回测：做T/日内顶底/盘中提醒四类事件一次跑，分区因子分桶胜率；标签持久化，建议每日 15:05 后带 --refresh 跑以补齐收盘最后一根 5 分钟 bar)
py .claude/skills/t0-query/backtest_t0_events.py [--source all|t0|top|bottom|alert] [--horizon 30] [--min-n 3] [--rebuild] [--refresh]

# Candidate panel forward-return labels (候选面板前向收益补算：给全量候选(含未触发)算15/30/60分钟收益，收盘后跟 backtest --refresh 一起跑，min5只留15天)
py tools/label_candidate_panel.py [--days 15] [--no-refresh]

# Candidate panel P1 descriptive evaluation (候选面板P1描述性评估：全候选/已触发分桶 + 衰减权重 vs 不加权 + Kish n_eff + 按日block bootstrap；样本≥20交易日后跑，只出假设不调参)
py tools/eval_candidate_panel.py [--kind all|t0|top|bottom] [--horizon 30] [--tau 40] [--cost 0.2] [--min-n 20] [--days 0] [--bootstrap 500]

# Query intraday alert journal (盘中信号日志：资金流转向/峰谷折返/量价背离/加减仓，支持按标的/类别/日期/最近N天)
py .claude/skills/intraday-alerts/query_intraday_alerts.py [代码/名称] [--type 转向|峰谷|背离|加减仓] [--date YYYY-MM-DD] [--days N] [--latest] [--asc]

# Intraday top/bottom radar (日内顶底雷达：一次输出 顶部L1-L3 + 底部B1-B3/向上空间 + 合并时间线；--top/--bottom 单看一侧)
py .claude/skills/intraday-top/scan_intraday_top.py [指数|持仓|代码列表] [--top|--bottom] [--backtest 20]
py .claude/skills/intraday-top/scan_intraday_top.py 持仓 --bottom

# Sector-beta scan (行业景气雷达：牛股密度+板块动量+主力资金流 三信号给行业打分排名，落库长期观测)
py .claude/skills/sector-beta/scan_sector_beta.py [数量] [--history]

# Scan holdings for bullish/bearish news (持仓个股消息面扫描：逐只扫新闻/公告/研报→利好/利空)
py .claude/skills/holdings-news/scan_holdings_news.py [小时]

# Blue-chip / white-horse screen (白马蓝筹全市场基本面筛选：本地 DuckDB 落库 + CSV)
py tools/marketdb_local.py screen-bluechip

# Threshold backtests (阈值历史收益回测：中证1000成分 + 日K线，验证各 skill 打分阈值)
py .claude/skills/dragon-pullback/backtest_dragon_pullback.py [回测日期数]
py .claude/skills/left-side/backtest_left_side.py [回测日期数]
py .claude/skills/right-side/backtest_right_side.py [回测日期数]
py .claude/skills/intraday-signal/backtest_intraday.py [回测日期数]

# Closing recap (收盘复盘：holdings.csv show_flow=1 标的 走势+资金流+技术阶段 → 短期操作结论+写 memory)
py .claude/skills/closing-recap/recap_holdings.py [--backfill]

# Midday recap (中午复盘：上午半日 + 下午操作挂单价，覆盖写 memory)
py .claude/skills/midday-recap/midday_holdings.py [--backfill]

# Local data unified query (本地数据统一查询：基本面/估值分位/日K/资金流/5分钟K 一条命令)
py tools/local_query.py <代码> [名称] [日K天数]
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
| ETF份额（官方盘后申赎口径：沪市逐日精确 + 深市快照T+1推断） | `data/etf_share.duckdb` | `app/etf_share_local.net_subscribe(code, days)`（净申赎=当日-上日份额） |
| ETF五档资金流 + 估值分位（盘后落库缓存） | `data/etf_metrics.duckdb` | `app/etf_metrics_cache`（盘后读缓存、盘中实时；主菜单E/etf-holdings skill 共用） |
| 行业景气落库 | `data/sector_beta.duckdb` | sector-beta skill |

一键查全部：`py tools/local_query.py <代码> [名称] [日K天数]`。三张报表同步到最新报告期、估值逐日同步到当日，故「净利同比 / PB分位」这类对比先跑本地，别去 WebSearch。

**美股/港股/海外行情（含盘前盘后价、隔夜走势）：本地 DuckDB 无此数据，直接走妙想 `query`（`py .claude/skills/financial-query/query_finance.py 英伟达 盘后 最新价 涨跌幅`）。美股代码带 `.O`/`.N` 后缀（NVDA.O/AMD.O/TSM.N），有「美股盘后价格/美股盘后涨跌幅」字段；美股指数如费半 `SOX.GI`。查美股/海外行情一律先妙想，勿 WebSearch。**

## Skills

- **`fund-flow`** — 查询单标的当日主力资金流入（主力/超大单/大单/中单/小单净流入，妙想 Miaoxiang）。用户问「某股票/ETF 今日资金流入」时使用，也可 `/fund-flow <代码>` 调用。需 `.env` 配置 `MX_APIKEY`。详见 `.claude/skills/fund-flow/SKILL.md`。
- **`stock-analysis`** — 个股诊股：用妙想拉取个股基本信息、近N日K线、近5日资金流、近7日资讯，算技术位（MA/高低点），再由 AI 生成走势预测与买卖参考。用户问「分析/诊断某只股票」「预测走势」「值不值得买」「给个买入价」时使用。详见 `.claude/skills/stock-analysis/SKILL.md`。
- **`etf-grid`** — ETF 网格交易分析：拉取 ETF 实时行情 + 日K线，诊断是否箱体震荡、是否适合自动网格，并给出网格区间/间距/格数/底仓/止损。用户问「某 ETF 值不值得买」「能不能网格」「网格怎么设」「是否箱体震荡」时使用。详见 `.claude/skills/etf-grid/SKILL.md`。
- **`adaptive-grid`** — 自适应交易网格（非等距）：对指定个股/ETF，按现价上下方最近的支撑/压力 + 筹码峰（本地 DuckDB 成交额时间衰减成本分布近似）生成网格线（买/卖档位 + 来源 + 强度），并判断是否适合做网格。用户问「XX 该怎么做网格」「按支撑压力/筹码给 XX 划网格」「XX 网格挂单价/买卖档位」「XX 适不适合网格」时使用。与 etf-grid（等距、只看 ETF）互补。核心不依赖 `MX_APIKEY`。详见 `.claude/skills/adaptive-grid/SKILL.md`。
- **`sector-flow`** — 查询 A 股行业/概念/地域板块资金流排名（今日/5日/10日主力净流入，东方财富数据中心直连）。push2 被 IP 封锁时自动降级：本地缓存快照 → 妙想逐板块（需 `MX_APIKEY`，仅行业、约 28 个主流行业子集）。用户问「各行业板块资金流向」「哪些板块主力流入最多」「板块资金排名」时使用。详见 `.claude/skills/sector-flow/SKILL.md`。
- **`intraday-signal`** — 盘中决策：输入单个标的（个股/ETF），拉实时快照 + 当日资金流 + 近N日K线趋势 + 近5日资金流 + 5分钟K线支撑压力，再由 AI 判断今天建仓/加仓/减仓/清仓/不动，以及是否适合做T、买卖挂单价。另有批量版 `scan_t0.py`（扫 holdings.csv 列适合做T的 + 挂单价）与 `scan_position.py`（扫持仓日K阶段→加/减仓 + 挂单价）。用户问「今天该买还是卖」「要不要加仓/减仓」「能不能做T」「做T挂多少钱」「持仓里哪些适合做T/该加/该减」时使用。核心功能不依赖 `MX_APIKEY`。详见 `.claude/skills/intraday-signal/SKILL.md`。
- **`news-search`** — 财经资讯/新闻/公告/研报搜索：输入自然语言关键词，按类型分组返回（研报/公告/新闻，含评级/机构/关联证券）。用户问「XX 有什么新闻」「搜一下 XX 的消息」「XX 板块有什么利好/利空」「XX 最新研报/公告/减持增持」时使用。详见 `.claude/skills/news-search/SKILL.md`。
- **`akshare-news`** — AKShare 实时快讯 + 个股新闻（免费、实时，东财/新浪源，无需 `MX_APIKEY`）。`flash_news.py` 拉全球实时快讯（可按关键词过滤），`stock_news.py` 查某只股票的东财新闻。用户问「今晚美股为什么跌」「最近有什么实时财经快讯」「XX 股票有什么新闻」且需要免费/盘中实时源时使用。与 `news-search`（妙想，含研报/评级/公告）互补。详见 `.claude/skills/akshare-news/SKILL.md`。
- **`financial-query`** — 自然语言金融数据问答：任意问句查行情/财务/资金流/筹码/估值分位/分红，返回结构化表格。用户问「查 XX 的市盈率/PE 历史分位」「XX 的 ROE/毛利率/负债率」「XX 的分红/股息率」「XX 近5日主力资金」时使用。另有 `query_rating.py` 查个股机构评级+一致目标价（用户问「XX 机构评级/目标价/券商怎么看」时用，比关键词搜研报更全）。详见 `.claude/skills/financial-query/SKILL.md`。
- **`macro-data`** — 宏观数据查询：拉取统计局月度 CPI（居民消费价格指数）/ PPI（工业生产者出厂价格指数），输出最新一期同比/环比/累计 + 最近 N 个月趋势。用户问「8 月 CPI/PPI 数据」「通胀/通缩」「物价涨跌」「宏观数据」时使用。数据源 akshare（`macro_china_cpi`/`macro_china_ppi`），妙想 `query` 接口取不到宏观数据。详见 `.claude/skills/macro-data/SKILL.md`。
- **`stock-screen`** — 轻量智能选股：一句式自然语言选股条件 → 结构化候选列表。用户问「帮我选股」「找满足 XX 条件的股票」「筛选连续主力净流入/低估值/放量突破」时使用。与 smart/strong 重管线不同，仅即时查询。详见 `.claude/skills/stock-screen/SKILL.md`。
- **`mock-portfolio`** — 妙想模拟盘管理：查模拟持仓/资金/委托，模拟买卖下单、撤单。用户问「查我的模拟盘/模拟组合」「模拟盘买入/卖出 XX」「模拟盘撤单」时使用。需先绑定妙想模拟账户。详见 `.claude/skills/mock-portfolio/SKILL.md`。
- **`fund-analysis`** — 主动基金诊基：输入场外开放式基金代码，算净值绩效（年化收益/夏普/最大回撤等）+ 业绩基准对比（Alpha/Beta），再用妙想查权威评级/持仓/经理/规模，AI 生成评价与买卖建议。用户问「分析/诊断某只基金」「这只基金怎么样/值不值得买」「基金评级/持仓/经理」时使用。ETF 走 `etf-grid`/`stock-analysis`。详见 `.claude/skills/fund-analysis/SKILL.md`。
- **`ipo-analysis`** — 打新申购分析：输入新股或新债代码，拉发行信息（新股：发行市盈率 vs 行业市盈率/板块；新债：转股价值/转股溢价率/信用评级/发行规模），规则引擎算破发概率区间 + 申购结论 + 综合评分（0~100），结合公司/正股质地与市场情绪给「建议/谨慎/放弃申购」结论。用户问「XX 能不能打新」「XX 值不值得申购」「XX 破发概率多大」「近期有什么可以打新」时使用。数据源 akshare（`stock_ipo_ths`/`bond_zh_cov`），需 `pip install akshare`。详见 `.claude/skills/ipo-analysis/SKILL.md`。
- **`dragon-pullback`** — 龙回头检测：输入单只股票，按「龙头确认→首波强度→缩量浅回调不破位→企稳→二次启动」六层逻辑，判断是否构成龙回头形态、能否参与、买点与止损；另有批量扫描版从涨停股池筛候选。用户问「XX 是不是龙回头」「能不能抓龙回头」「龙头回调到位没」「XX 缩量回调能买吗」「连板后回踩能不能上」「近期哪些票在龙回头」时使用。核心不依赖 `MX_APIKEY`（龙虎榜/涨停池同花顺主源 + akshare 兜底，无 key 需 `pip install akshare`）。详见 `.claude/skills/dragon-pullback/SKILL.md`。
- **`golden-pit`** — 黄金坑检测：输入单只白马/蓝筹股，按「白马成色→深坑→缩量→估值低位→企稳→未破长期趋势」六层逻辑，判断是否构成黄金坑、能否参与、买点与止损；另有批量扫描版（默认沪深300/上证50/中证红利成分池，按板块广度 regime 路由：牛市→浅回调上车、熊市/震荡→深坑抄底，微盘深坑排除）与**全市场版**（`全市场` 关键字：本地 duckdb 单条 SQL 初筛 5225 只→逐股技术打分→基本面门槛兜底拆「错杀 vs 暴雷」，含深度坑 >45% 的「深度错杀 vs 深度暴雷」）。用户问「XX 是不是黄金坑」「有没有被错杀的白马/蓝筹」「XX 跌到位了没、能不能抄底」「哪些白马股在挖坑」「全市场有哪些黄金坑票」时使用。全市场版核心走本地 duckdb、不依赖 `MX_APIKEY`。详见 `.claude/skills/golden-pit/SKILL.md`。
- **`doubling-stock`** — 翻倍股启动前筛选：按本地 DuckDB 全历史回测验证过的三层闸门（①技术闸门 微盘<20亿 + 距1年高点回撤>40% + 上市2-5年，抬翻倍率；②基本面闸门 净利为正且同比加速 或 净利转正，压暴雷不损翻倍；③合成甜点=①∩②），从全市场 A 股筛「未来一年翻倍概率显著高于基线」的启动前候选，默认剔除 ST。另加风险警示闸门（2026-12-17）：腾讯实时快照刷新简称 + 同花顺公告近365天/分时新闻标题关键词核验，硬风险（退市/立案/处罚/欺诈发行等）剔除并打 ⛔，软风险标 ⚠️，「转正」标「转正核扣非」；`--no-verify` 可跳过公告核验。核心读 `data/market.duckdb`，风险核验需联网（公告需 `HITHINK_FINANCE_API_KEY`，无 key 自动降级并警告）。用户问「找翻倍股/牛股候选」「启动前怎么抓」「哪些微盘超跌股有基本面支撑」「有没有可能翻倍的票」时使用。注意微盘甜点现实载体是北交所（920xxx，流动性薄+30%涨跌幅+50万开通门槛），且「净利≤0→亏损」须先于同比判断（负÷负=正会假增长）。详见 `.claude/skills/doubling-stock/SKILL.md`。
- **`bottoming`** — 磨底扫描：输入板块/行业（创业板/科创板/沪深300/中证500/中证1000/半导体/化工...）或本地白名单/CSV（白马蓝筹→data/bluechip_whitelist.csv，或 .csv 路径），解析成分股池，逐股按「止跌→横盘窄幅→缩量→磨底时长→企稳→未启动」六层检测打分，输出「已经止跌、正在底部横盘缩量打底」的候选（止跌确认后的左侧埋伏，比 left-side 稳、比 right-side 早）。另有 `backtest_bottoming.py` 回测阈值。用户问「XX 板块里有没有止跌磨底的票」「哪些票跌不动了、在底部横盘缩量」「XX 有没有筑底/打底迹象」时使用。纯技术维度，不依赖 `MX_APIKEY`。详见 `.claude/skills/bottoming/SKILL.md`。
- **`market-heat`** — 市场热度雷达：拉取最近交易日涨幅榜、跌幅榜、龙虎榜，聚合行业与概念板块资金流，分析当前热点方向（资金在买什么板块）和避坑方向（资金在撤离什么板块），并给出市场情绪周期判断。用户问「最近热点是什么」「哪些板块在涨/在跌」「龙虎榜资金动向」「现在该关注/回避什么方向」「市场情绪怎么样」时使用。全部不依赖 `MX_APIKEY`。详见 `.claude/skills/market-heat/SKILL.md`。
- **`left-side`** — 左侧选股扫描：输入板块/行业（创业板/科创板/沪深300/中证500/中证1000/半导体/芯片/化工...）或本地白名单/CSV（`白马蓝筹`→data/bluechip_whitelist.csv，或 .csv 路径），解析成分股池，逐股按「超跌→缩量→超卖→企稳→未破长期趋势」检测打分，输出左侧机会（底部左侧买入、赌反转/埋伏）候选，并对 top 候选做估值/基本面门槛（白名单输入直接复用单子自带 ROE/净利同比/PB分位 快照）。用户问「XX 板块/行业里有没有跌到位、可以埋伏/抄底/左侧买的票」「XX 有没有超跌机会」「白马蓝筹单子里哪些在左侧挖坑」时使用。成分池用 app.board_pool（指数成分 akshare + 东财 clist）；`全市场` 关键字则走本地 duckdb 单条 SQL 初筛全市场 5225 只（回撤≥12% + 距高点≥3日）再逐股细算。核心不依赖 `MX_APIKEY`。详见 `.claude/skills/left-side/SKILL.md`。
- **`right-side`** — 右侧选股扫描：输入板块/行业或本地白名单/CSV（`白马蓝筹`→data/bluechip_whitelist.csv，或 .csv 路径），解析成分股池，逐股按「均线多头→放量突破→MACD动量→涨幅强度」检测打分，输出右侧机会（底部右侧买入、突破确认后顺势追）候选，并对 top 候选做妙想主力资金确认；`全市场` 关键字则走本地 duckdb SQL 初筛（站上MA20 + 走强确认）再逐股细算。用户问「XX 板块/行业里有没有已启动、可以顺势/追涨/右侧买的票」「XX 有没有突破/放量机会」「全市场有哪些右侧突破票」时使用。核心不依赖 `MX_APIKEY`。详见 `.claude/skills/right-side/SKILL.md`。
- **`support-box`** — 强支撑+箱体极低位选股扫描：输入板块/行业，解析成分股池，逐股**只按「箱体极低位 + 到达强支撑」这一个维度**检测打分，输出已跌到近期箱体极低位、且紧贴下方强支撑位的候选。用户问「XX 板块里有没有跌到箱体底部、紧贴强支撑的票」「哪些票到了强支撑位 + 箱体下沿」时使用。纯技术维度筛选，不含基本面/缩量/超卖；需叠加左侧逻辑走 `left-side`。核心不依赖 `MX_APIKEY`。详见 `.claude/skills/support-box/SKILL.md`。
- **`td-sequential`** — 序列九转（汤姆·迪马克 TD Sequential）：对单标的或批量标的按「收盘价 vs 4 根前收盘价」连续计数到 9，判断「序列低9（潜在见底/左侧埋伏）」或「序列高9（潜在见顶/减仓回避）」，附倒计时13（简化）+ 支撑/均线参考。ETF 与个股通用（个股走 market.duckdb、ETF 走 etf_kline.duckdb）。用户问「XX 是不是序列低9/低九」「XX 九转到几了」「XX 有没有见底/见顶信号」「哪些票到低9/高9了」「用九转/迪马克序列扫一下」时使用。`scan_td.py` 支持持仓/板块/白名单/代码列表，`--sell` 扫高9。纯价格型逆势衰竭指标，非独立买卖信号，须叠加支撑/缩量/企稳/趋势确认。详见 `.claude/skills/td-sequential/SKILL.md`。
- **`etf-screen`** — 全市场 ETF 多维度筛选：按「规模+流动性（硬门槛）→ 动量+趋势 → 估值分位 → 资金流+份额」四维打分，输出候选排名，支持按类型（宽基/行业/主题/债券/跨境/商品/货币）或跟踪方向（半导体/医药/沪深300...）过滤。用户问「有哪些 ETF 值得买/关注」「帮我筛 ETF」「ETF 选哪只」「XX 方向哪个 ETF 好」「有没有低估/资金流入的 ETF」时使用。免费层（东财快照+新浪K线）不依赖 `MX_APIKEY`，估值分位/净申购额走妙想。详见 `.claude/skills/etf-screen/SKILL.md`。
- **`etf-holdings`** — 持仓 ETF 全景表：读 holdings.csv 里所有场内 ETF，汇总「折溢价（同花顺官方净值 vs 收盘价）+ 估值分位（跟踪指数3年PE分位，妙想）+ 五档资金流（主力/超大/大/中/小，妙想）+ 净申赎（交易所官方份额差，本地 etf_share.duckdb）+ 近N日趋势（N日主力合计 + 连续申购/赎回天数）」到一张表。用户问「我的持仓 ETF 现在什么情况」「持仓 ETF 今天资金流/申赎如何」「哪些持仓 ETF 在溢价/低估/主力流出」「持仓 ETF 全景/汇总表」「持仓ETF资金+申赎一起看」时使用。复用 `tools/etf_premium.py` 组件，与主菜单 E（持仓ETF全景）共用同一份逻辑。详见 `.claude/skills/etf-holdings/SKILL.md`。
- **`market-watch`** — 大盘盯盘：拉 8 大核心指数实时行情 + 近 60 日位置 + 全市场广度（涨跌家数/成交额/涨跌停）+ 行业/概念板块领涨领跌 + 两融余额（替代已停披露的北向资金），判断当前大盘强弱与进攻/防守。用户问「今天大盘怎么样」「大盘强不强」「现在该进攻还是防守」「指数什么位置」「市场广度/情绪如何」时使用。全部不依赖 `MX_APIKEY`。详见 `.claude/skills/market-watch/SKILL.md`。
- **`limit-analysis`** — 涨跌停深度分析：拉最近交易日涨停池/炸板池/跌停池，算涨停梯队（连板高度分层）、炸板率、封单额 TOP、题材归类、跌停池，判断短线情绪周期与主线题材。涨跌停用同花顺/东财精确口径（10%/20%/ST 5%），非 9.9% 近似。用户问「今天多少涨停/跌停」「涨停梯队/连板高度」「炸板率」「谁在涨停、什么题材」「短线情绪怎么样」「空间板是谁」时使用。同花顺主源 + akshare 兜底（无 key 需 `pip install akshare`）。详见 `.claude/skills/limit-analysis/SKILL.md`。
- **`auction`** — 早盘竞价雷达：拉全市场短线风向标竞价基准 + 自选/持仓/指定板块个股集合竞价快照，算竞价涨跌幅/量比/竞价换手/昨量比/未匹配量，输出「高开强势/低开弱势」分层。用户问「今天竞价怎么样」「早盘竞价强弱」「XX 竞价高开/低开」「竞价能不能追/要不要竞价卖」「竞价情绪怎么样」时使用。仅支持 A 股（自动过滤 ETF/基金），需 `HITHINK_FINANCE_API_KEY`，不依赖 `MX_APIKEY`。详见 `.claude/skills/auction/SKILL.md`。
- **`close-drift`** — 尾盘资金方向：用腾讯 1 分钟 K 线对比 14:56 连续竞价末价与 15:00 收盘竞价定盘价，算尾盘漂移 + 收盘竞价量，输出「尾盘抢筹拉升/砸盘出逃/平盘」排名，供收盘后复盘与次日开盘铺垫。用户问「尾盘有没有异动」「尾盘资金在抢还是逃」「XX 尾盘拉升/砸盘」「收盘竞价资金动向」「次日会不会高开低走」时使用。覆盖 A 股个股 + 场内 ETF，免费（腾讯分钟 K），不依赖 `MX_APIKEY` / `HITHINK_FINANCE_API_KEY`，需收盘后跑。详见 `.claude/skills/close-drift/SKILL.md`。
- **`intraday-top`** — 日内顶部/底部雷达：用 5 分钟 K 线识别「冲高后衰竭」的日内相对高点（**L1 预警** 创日内新高却收在区间下沿、**L2 确认** 连续 2 根跌破 VWAP、**L3 加速** 跌破早盘低点）与镜像的「探底回升」底部（**B1 预警** 创日内新低却收在区间上沿、**B2 确认** 连续 2 根站上 VWAP、**B3 启动** 突破早盘高点），底部额外给出**向上空间（到昨收/今开/早盘高点最近压力）/ 止损空间 / 盈亏比**，并区分 B2/B3 的「✅空间充足」与 B1 的「🟡潜在空间充足（待确认）」。**只对高β（创业板/中证1000/科创50、300/688/920、成长主题 ETF）有效；上证50/沪深300/红利/银行只作环境参照。** 已内置 `T0MonitorThread`：60 秒一轮、等级升级或冷却到期才提示，顶部红黄/底部绿色横幅 + `logs/watcher.log` WARNING + Server酱推送 + `state/intraday_top_events.jsonl`/`intraday_bottom_events.jsonl` 等落库；并把大盘/行业代理 ETF 的 L2/L3 作为**背景标签**传导给相关高β持仓（只标注、不单独报警）。用户问「今天的冲高下跌能不能提前发现」「日内高点/底部能不能监测」「XX 是不是冲高回落/探底回升」「现在是不是日内顶/底」「拉升初期向上空间大不大」「日内顶部/底部信号准不准」时使用。免费（新浪/腾讯 5min），不依赖 `MX_APIKEY`。详见 `.claude/skills/intraday-top/SKILL.md`。
- **`t0-query`** — 做T信号快照查询：读取做T监控线程写入的 `state/t0_signals.json`，输出某标的当前的买/卖挂单价、支撑位、压力位、盈亏比、条件满足度与多重共振维度数，或列出当前所有做T信号。另含信号事件落库（`state/t0_signal_events.jsonl`，新信号触发时追加）与**盘中信号统一回测** `backtest_t0_events.py`：一次跑完做T/日内顶底（L1-L3→sell、B1-B3→buy）/盘中提醒（bull→buy、bear→sell）四类事件，**分区**按因子分桶统计前向 15/30/60 分钟胜率（不混算）；收益标签持久化到 `state/t0_event_outcomes.jsonl`（带 `source` 字段，避免 min5 仅 15 天滚动导致样本丢失，建议每日收盘后跑），各类有独立的样本充分性门槛，验证因子有效性后再定权重。用户问「XX 现在做T该挂多少钱买/卖」「XX 的支撑压力在哪」「当前有哪些做T信号」「做T/顶底/盘中提醒信号胜率/因子回测」时使用。纯读 JSON、零依赖零网络，需先启动对应监控（快照由 `T0MonitorThread` 每轮扫描覆盖写）。详见 `.claude/skills/t0-query/SKILL.md`。
- **`intraday-alerts`** — 盘中信号日志查询：读取 `state/intraday_alerts.jsonl`（由盯盘主循环、`T0MonitorThread` 加减仓扫描、`scan_position.py` 共同写入），回查当天/最近N天的「资金流转向、峰谷折返、量价背离（拉升出货/打压吸筹）、加减仓」提醒，支持按标的、类别、日期过滤，解决控制台滚动刷屏后提醒被冲掉的问题。同类同向信号 300s（加减仓 1800s）节流，是信号首次出现的时间线。用户问「今天有哪些资金流转向/加减仓信号」「XX 今天出现过什么盘中提醒」「复盘今天的资金流异动」时使用。纯读本地 JSONL，零网络零 key。详见 `.claude/skills/intraday-alerts/SKILL.md`。
- **`sector-beta`** — 行业景气雷达：用「牛股密度（行业近 250 日翻倍股占比）+ 板块动量（10 日涨跌）+ 主力资金流（10 日净流入）」三信号给全市场行业打分排名，输出主线行业；每次结果落库 `data/sector_beta.duckdb`，`--history` 看持续性/轮动/新晋。用户问「现在主线行业是什么」「哪些行业有大机会/持续性」「行业轮动到哪了」「哪个行业牛股多」时使用。自上而下选行业（行业 beta 是牛股主因）。不依赖 `MX_APIKEY`，需本地 duckdb（miniconda python）。详见 `.claude/skills/sector-beta/SKILL.md`。
- **`holdings-news`** — 持仓个股消息面扫描（利好/利空）：读 holdings.csv 里的普通 A 股个股（排除 ETF/基金），逐只用妙想拉新闻/公告/研报，再由 DeepSeek 判定净方向（利好/利空/中性）+ 强度 + 关键事件，按「利空→利好→中性、强→弱」排序输出。用户问「我的持仓有没有消息/公告」「持仓哪些有利好/利空」「持仓股最近有什么大事」时使用。详见 `.claude/skills/holdings-news/SKILL.md`。
- **`closing-recap`** — 收盘复盘 + 短期操作（重点持仓）：读 holdings.csv 里 `show_flow=1` 的标的（个股+ETF），逐只做轻量复盘（今日收盘价/涨跌幅 + 技术阶段 + 主力资金方向），生成短期操作结论并更新进 memory 合并单文件 `holdings-closing-recap.md`。今日快照用 `state/close_drift_latest.json`（收盘竞价定盘价）、今日主力用 `data/fund_flow_intraday.duckdb`（落库到尾盘 ≥14:45 才用，否则回退妙想全天口径），近5日/连续天数/ETF净申购走妙想兜底。用户问「收盘复盘」「我的重点持仓今天怎么样」「短期怎么操作」「把今天复盘写进 memory」时使用。详见 `.claude/skills/closing-recap/SKILL.md`。

## Configuration

The app reads from three sources (priority order):

1. **`.env`** — API keys: `DEEPSEEK_API_KEY`, `SCT_SENDKEY` (ServerChan), `MX_APIKEY` / `MX_APIKEY_2` (East Money, optional), `LLM_BASE_URL` (custom LLM endpoint), `LLM_VERIFY_SSL`
2. **`watchlist_config.json`** — thresholds, scan interval, LLM/push toggles, report schedules, T+0 monitoring, dynamic threshold settings
3. **`watchlist.csv`** / **`holdings.csv`** — preferred over the JSON arrays for watch items and holdings; CSV takes priority when both exist

`Config.__init__` loads JSON then CSV and validates. Missing a required key produces a `ConfigValidationError`.

`watchlist_config.json` 的 `日内顶部雷达` 段控制日内顶部/底部雷达：`启用`、`推送微信`、`扫描间隔秒`（默认 60）、`额外标的`（额外纳入的代码列表）。

港股标的用 5 位代码（前导零保留，如 `00700`），`market` 留空即自动识别为 HK，`type` 填 `其他` 使告警正常触发。

## Architecture

Data flows through a **producer-consumer pattern** during monitor mode:

```
DataFetcherThread ──(writes)──▶ SharedDataPool ◀──(reads)──┬── _run_once_new() scan loop
                                                            └── T0MonitorThread (optional)
```

### Key Modules

| Module | Role |
|---|---|
| `app/config.py` | `Config` class — loads JSON+CSV+.env, type-safe property access, auto-validates |
| `app/models.py` | All dataclasses: `Quote`, `Alert`, `Holding`, `WatchItem`, `SentimentResult`, `AnalysisStats`, `TechnicalSummary`, `ScanRecord`, `DragonTigerRecord`, etc. |
| `app/data_fetcher.py` | Fetches real-time quotes from Sina Finance API, parses raw response strings into `Quote` objects. Also handles North-bound flow (东方财富) and background rich data cache. |
| `app/data_pool.py` | `SharedDataPool` — thread-safe dict for quotes + K-lines, with RLock |
| `app/data_fetcher_thread.py` | `DataFetcherThread` — daemon thread that polls quotes every N seconds, refreshes K-lines every 10th cycle |
| `app/analyzer.py` | Market sentiment scoring (0-100), dynamic threshold adjustment based on sentiment, anomaly detection (price change, volume, turnover, sector deviation, reversal) |
| `app/technical.py` | Pure-Python technical indicators: RSI, MACD, KDJ, Bollinger Bands, OBV, support/resistance (swing + pivot), ATR. Also `fetch_historical_kline()` via Sina with AKShare fallback. |
| `app/flow_shape.py` | 当日 1 分钟资金流序列 → 路径特征（上午/下午分段、峰值回吐、低点回补、尾盘/近30分钟、翻向次数、超大单vs大单、价流同步），供 closing/midday recap、intraday-signal、fund-flow、etf-holdings、local_query 共用；`read_series / compute_shape / classify_shape_signal / format_shape` |
| `app/strategy.py` | Combination strategy engine — multi-indicator resonance signals (trend start, top escape, swing arbitrage, volume-price patterns). ~800 lines of signal logic. |
| `app/ai_analyzer.py` | Builds structured prompts for DeepSeek, calls `LLMClient`. Analyzes market status, volume validation, strategy signal interpretation, key technical levels. |
| `app/llm_client.py` | `LLMClient` — unified LLM wrapper with session reuse. Supports custom `LLM_BASE_URL` (Ollama, LM Studio, etc.) and SSL toggle. Contains `SYSTEM_PROMPTS` dict with 5 analyst personas. |
| `app/reporter.py` | Morning/midday/evening report generation via LLM, with dragon-tiger board analysis and holdings P&L. Outputs Markdown reports. |
| `app/presenter.py` | ANSI-colored console output, Markdown briefs to `monitoring_briefs/`, key level tables |
| `app/notifier.py` | ServerChan WeChat push + native desktop notifications (Win32 `Shell_NotifyIconW` / macOS `osascript`) |
| `app/t0_monitor.py` | `T0MonitorThread` — monitors support/resistance for T+0 (intraday swing) signal generation. 另含日K加减仓信号 `evaluate_position_signal`（阶段 `detect_stage` + 关键位状态机修正：`hold`/`defer_add` 暂缓类动作） |
| `app/key_level_state.py` | 关键位状态机：`evaluate_key_level_state()` 把「冲过/没冲过压力、稳住/没稳住支撑、测试中/区间震荡」判成状态；`apply_key_level_to_stage()` 叠加到阶段动作（冲过→继续持有、压力受阻→减仓、支撑稳住→加仓/暂缓卖出、跌破支撑→卖出/暂缓加仓）。阈值用 ATR 缓冲 + 最近 3 根 K 线新鲜度，排除成交密集区 |
| `app/dragon_tiger.py` | Dragon-tiger board analysis via AKShare: institutional flow, hot money tracking, sector flow |
| `app/fund_analyzer.py` | Active fund analysis: ratings, style drift detection, manager review (via East Money Miaoxiang API) |
| `app/broker_api.py` | Auto-update holdings from broker account (东方财富) |
| `app/http_client.py` | `HttpClient` — requests.Session wrapper with connection pooling, retry, and SSL toggle. Pre-configured singletons: `sina_client`, `eastmoney_client`, `serverchan_client`, `llm_client`. |
| `app/helpers.py` | Business-logic helpers: market auto-detection by code prefix, CSV validation, time-range checks, trading-time detection |
| `app/utils.py` | Generic utilities: logging, `.env` loading, directory creation, number formatting |

### Entry Point (`__main__.py`)

Interactive menu (options 1-7 + 0):
- **1-3**: Generate and push investment reports (morning/midday/evening) via `reporter.py`
- **4**: Monitor mode — spawns `DataFetcherThread` + optional `T0MonitorThread`, runs scan loop calling `_run_once_new()` which reads from `SharedDataPool`
- **5**: Fund analysis
- **6**: Auto-update holdings from broker
- **7**: Query period returns for a specific stock/fund

Monitor mode scans every N minutes (configurable, default 15). LLM is called every other scan (even scan numbers) to limit API costs. Trading-time detection via `helpers.is_trading_time()` with configurable sessions.

### State Persistence

- **`state/market_state.json`** — per-code volume snapshots for cross-scan volume comparison
- **`state/scan_history.json`** — `ScanRecord` list with full `FundScanStatus` and `TechnicalSummary` snapshots, used for technical signal change detection

## Key Design Decisions

- **No numpy/pandas** — all technical indicators are pure Python to keep dependencies minimal
- **CSV-first** for watchlist and holdings — `Config` prefers CSV over JSON arrays; CSV is easier to edit manually
- **Data source**: Sina Finance (quotes) + East Money (north flow, stock flow, dragon-tiger) with Tencent fallback for turnover/volume ratio
- **港股支持**（最小可用）：报价 + 日/分钟 K 线（腾讯 `fqkline` + akshare `stock_hk_hist*`）。港股资金流/量比/换手率/两融无数据源、保持空（`data_fetcher._is_hk` 短路跳过）
- **AKShare** is an optional dependency (`pip install akshare`) used for dragon-tiger board and K-line fallback
- **LLM_BASE_URL** env var allows swapping DeepSeek for any OpenAI-compatible endpoint (local models, proxies)
- **`_run_once_new()`** (shared pool) is the single scan loop used by monitor mode — reads quotes/K-lines from `SharedDataPool` (daily K via `fetch_daily_hybrid`), builds `tech_summaries` on daily K
