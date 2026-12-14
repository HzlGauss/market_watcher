#!/usr/bin/env python3
"""盘中决策数据包：拉取单个标的（个股/ETF）的实时快照、当日资金流、
近 N 日 K 线 + 技术位、近 5 日资金流趋势、5 分钟 K 线支撑压力与做 T 挂单价。

本脚本只负责「取数 + 算指标」，输出一份结构化数据包；「建仓/加仓/减仓/清仓」
的仓位决策与「是否适合做 T + 挂单价」由 AI 依据 SKILL.md 的分析框架在数据包之上生成。

用法:
    py .claude/skills/intraday-signal/analyze_intraday.py <代码> [名称] [天数]

参数:
    代码   6 位 A 股 / 场内 ETF 代码（必填）
    名称   标的名称（可选，提升妙想查询精度）
    天数   拉取的日 K 线根数（可选，默认 60，上限 120；≥60 才能算 MA60 与 MACD）

数据源（按优先级）:
    - 实时快照: 新浪财经（价格/高低开收/均价VWAP/成交额）+ 腾讯（量比/换手率/内外盘/委比）
    - 当日资金流: 东方财富 1 分钟序列 fflow（klt=1&lmt=0，一次拿回开盘至今每分钟 5 档累计；
      同时给出日内首→末/翻向时点/峰谷/近30分钟方向），序列失败再退回单点/日线/妙想
    - 日 K 线: 本地 duckdb（marketdb，前复权，混合补当日）优先，新浪/AKShare 兜底
    - 5 分钟 K 线: 新浪（AKShare 兜底）
    - 近 5 日资金流趋势: 妙想 Miaoxiang（可选，需 MX_APIKEY；无 key 时跳过）

输出: 分 5 段——实时快照 / 当日资金流 / 近N日K线+趋势 / 近5日资金流趋势 / 做T测算。
"""
import re
import sys
from datetime import date
from pathlib import Path

# 强制 UTF-8 输出，避免 Windows 控制台中文乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

# 定位项目根目录（skills/intraday-signal 上三级：intraday-signal -> skills -> .claude -> 项目根）
_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

from app.config import Config
from app.utils import load_env
from app.models import WatchItem, Quote, FundFlowDetail, KlineData
from app.helpers import _detect_market
from app.data_fetcher import (
    fetch_quotes,
    fetch_fund_flow_detail,
    fetch_fund_flow_intraday_series,
    fund_flow_detail_from_series,
    fetch_major_indices,
    fetch_market_news_cached,
    fetch_stock_industry_map,
    _fetch_em_clist,
)
from app.hithink import fetch_all_market_snapshot
from app.technical import (
    fetch_historical_kline,
    calc_rsi,
    calc_support_resistance,
    get_technical_summary,
    detect_market_regime,
    analyze_volume_price,
    is_low_volume,
    is_stagflation,
)
from app.t0_monitor import evaluate_t0_measure, analyze_intraday_volume

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")

# 大盘环境层常量（【0 环境层】，只做环境过滤，非买卖信号）
_FS_ALL_A = "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23"   # 东财 clist 全 A 股
_EM_BREADTH_FIELDS = "f12,f14,f3,f6"               # f3=涨跌幅 f6=成交额
_ENV_INDICES = ("上证指数", "深证成指", "创业板指", "沪深300")


# ---------------------------------------------------------------- 解析工具

def _num(value) -> float | None:
    """从带后缀的字符串（"89.66元"/"-3.716%"/"608万股"）中提取首个数字。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"-?\d+\.?\d*", str(value))
    return float(m.group()) if m else None


def _parse_amount(value) -> float | None:
    """金额字符串 -> 元（健壮处理「万元」「亿元」「万」「亿」及纯数字）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "").replace("%", "").replace("+", "")
    if not s or s in ("-", "--", "None", "null", "nan"):
        return None
    mult = 1.0
    if "亿" in s:
        mult, s = 1e8, s.replace("亿", "")
    elif "万" in s:
        mult, s = 1e4, s.replace("万", "")
    s = s.replace("元", "")
    try:
        return float(s) * mult
    except ValueError:
        return None


def _norm_date(s) -> str:
    """日期归一化："2026-08-21(日)" / "2026-08-24 13:07" -> "2026-08-21" """
    m = _DATE_RE.search(str(s or ""))
    return m.group(1) if m else ""


def _fmt_amount(v) -> str:
    """元 -> 亿元字符串（保留符号，2 位小数）。"""
    if v is None:
        return "   N/A"
    return f"{v / 1e8:+.2f}"


def _f(x, nd=2) -> str:
    """浮点 -> 定宽字符串（None 显示 --）。"""
    return f"{x:.{nd}f}" if x is not None else "  --"


def _ma(closes: list[float], n: int) -> float | None:
    """简单移动平均（收盘价序列按日期升序）。"""
    if len(closes) < n:
        return None
    return round(sum(closes[-n:]) / n, 2)


# ---------------------------------------------------------------- 取数与计算

def _parse_args(argv):
    code = argv[1].strip()
    name, days = "", 60
    for a in argv[2:]:
        a = a.strip()
        if a.isdigit():
            days = max(5, min(int(a), 120))
        elif a:
            name = a
    return code, name, days


def _fetch_realtime(code: str, name: str) -> Quote | None:
    """实时快照（新浪主源 + 腾讯量比/换手率/内外盘/委比）。"""
    market = _detect_market(code)
    is_etf = code.startswith(("51", "56", "58", "15", "16", "18"))
    item = WatchItem(name=name, code=code, market=market, type="ETF" if is_etf else "个股")
    quotes = fetch_quotes([item])
    return quotes[0] if quotes else None


def _fetch_daily_klines(code: str, market: str, days: int) -> list[KlineData]:
    """近 N 日日 K 线（按日期升序）：本地 duckdb 优先（前复权 + 混合补当日），不可用远端兜底。

    本地 marketdb 有全市场 10 年日K，盘中缺当日 bar 由远端补；库不存在/未装 marketdb/
    查询失败时自动回退新浪（避免 456 限流时无数据可用）。
    """
    try:
        from app import kline_local
        out = kline_local.fetch_daily_hybrid(code, market, days=days)
        if out:
            return out
    except Exception:
        pass
    return fetch_historical_kline(code, market, days=days, scale=240)


def _fetch_min_klines(code: str, market: str) -> list[KlineData]:
    """5 分钟 K 线（约 2 个交易日，覆盖 1.7 天）。"""
    return fetch_historical_kline(code, market, days=2, scale=5)


def _orderflow_bias(q: Quote) -> str:
    """盘中订单流倾向：内外盘 + 委比 + 委差 综合判断主动买卖方向。

    只做提示，不直接下买卖结论；三者口径与 t0_monitor 一致（委比 >25 看多 / <-25 看空，
    外盘/内盘 >1 主动买占优）。
    """
    bs = q.bid_volume / q.ask_volume if (q.bid_volume and q.ask_volume and q.ask_volume > 0) else None
    buy, sell = [], []
    if bs is not None:
        if bs >= 1.2:
            buy.append(f"外盘/内盘 {bs:.2f}（主动买占优）")
        elif bs <= 0.8:
            sell.append(f"外盘/内盘 {bs:.2f}（主动卖占优）")
    if q.bid_ask_ratio is not None:
        if q.bid_ask_ratio > 25:
            buy.append(f"委比 +{q.bid_ask_ratio:.0f}%（挂单看多）")
        elif q.bid_ask_ratio < -25:
            sell.append(f"委比 {q.bid_ask_ratio:.0f}%（挂单看空）")
    if q.bid_ask_diff is not None:
        if q.bid_ask_diff > 0:
            buy.append(f"委差 +{q.bid_ask_diff:.0f}手（委买挂单多）")
        elif q.bid_ask_diff < 0:
            sell.append(f"委差 {q.bid_ask_diff:.0f}手（委卖挂单多）")
    if buy and sell:
        return f"分歧：{'；'.join(buy)}  vs  {'；'.join(sell)}"
    if buy:
        return f"偏多：{'；'.join(buy)}"
    if sell:
        return f"偏空：{'；'.join(sell)}"
    return "中性（内外盘/委比/委差均无明显方向）"


def _print_realtime(q: Quote):
    print("=" * 72)
    print(f"【1. 实时快照】{q.code} {q.name}")
    print("=" * 72)
    print(f"  现价 {_f(q.price, 3)}  涨跌幅 {_f(q.change_pct, 2)}%  振幅 {_f(q.amplitude, 2)}%")
    print(f"  开盘 {_f(q.open, 3)}  最高 {_f(q.high, 3)}  最低 {_f(q.low, 3)}  昨收 {_f(q.pre_close, 3)}")
    print(f"  均价(VWAP) {_f(q.avg_price, 3)}  量比 {_f(q.volume_ratio, 2)}  换手率 {_f(q.turnover_rate, 2)}%")
    amt = q.amount / 1e8 if q.amount else None
    vol = q.volume / 1e6 if q.volume else None  # 股 -> 万手
    print(f"  成交额 {_f(amt, 2)}亿  成交量 {_f(vol, 2)}万手")
    bs = None
    if q.bid_volume and q.ask_volume and q.ask_volume > 0:
        bs = q.bid_volume / q.ask_volume
    print(f"  外盘/内盘 {_f(bs, 2)}（>1 主动买占优）  委比 {_f(q.bid_ask_ratio, 1)}%  委差 {_f(q.bid_ask_diff, 0)}手")
    print(f"  订单流: {_orderflow_bias(q)}")
    if q.high and q.low and q.price and q.high > q.low:
        pos = (q.price - q.low) / (q.high - q.low) * 100
        print(f"  日内位置 {_f(pos, 0)}%（现价在今日高低区间的位置，0=最低 100=最高）")


def _print_fund_flow(code: str, market: str, ff: FundFlowDetail | None,
                     series: list[dict] | None = None):
    print()
    print("=" * 72)
    print("【2. 当日资金流（亿元，+净流入 / -净流出）】")
    print("=" * 72)
    if ff is None or not ff.is_valid:
        print("  ⚠️ 未查到当日资金流（非交易时段 / 无数据 / 该标的不支持拆单口径）")
        return
    print(f"  主力 {_fmt_amount(ff.main_net)}  超大单 {_fmt_amount(ff.super_large_net)}  "
          f"大单 {_fmt_amount(ff.large_net)}  中单 {_fmt_amount(ff.medium_net)}  小单 {_fmt_amount(ff.small_net)}")
    print(f"  资金结构: {ff.flow_structure}")
    pcts = []
    for label, p in (("主力", ff.main_pct), ("超大单", ff.super_large_pct),
                     ("大单", ff.large_pct), ("中单", ff.medium_pct), ("小单", ff.small_pct)):
        if p is not None:
            pcts.append(f"{label}{p:+.1f}%")
    if pcts:
        print(f"  净占比: {'  '.join(pcts)}")
    _print_flow_turning(series)


def _print_flow_turning(series: list[dict] | None) -> None:
    """日内资金流转折（东财 1 分钟序列）：首→末、翻向时点、峰谷、近30分钟方向。

    单点快照只能看到「现在是多少」，看不到「今天钱是怎么走进来的」——翻向时点
    （由流入转流出/反之）与从峰值回落的幅度，才是判断「加仓/减仓」的确认项。
    """
    pts = [(r.get("ts"), r.get("main")) for r in (series or [])
           if r.get("ts") is not None and r.get("main") is not None]
    if len(pts) < 3:
        return
    t0, v0 = pts[0]
    t1, v1 = pts[-1]

    def _wan(v: float) -> str:
        return f"{v / 1e4:+.0f}万"

    print(f"  日内时序: {len(pts)} 分钟  {t0:%H:%M} {_wan(v0)} → {t1:%H:%M} {_wan(v1)}"
          f"（今日净变化 {_wan(v1 - v0)}）")

    # 翻向：第一次符号翻转（由流入转流出 / 由流出转流入）
    turn = None
    for (pt, pv), (ct, cv) in zip(pts, pts[1:]):
        if (pv > 0 > cv) or (pv < 0 < cv):
            turn = (ct, pv, cv)
            break
    if turn:
        ct, pv, cv = turn
        arrow = "流入→流出（转空）" if pv > 0 else "流出→流入（转多）"
        print(f"  日内转向: {ct:%H:%M} {arrow}  {_wan(pv)} → {_wan(cv)}")

    # 峰谷：主力累计的最高/最低点，以及现值相对峰值的回落/相对谷值的反弹
    peak_t, peak_v = max(pts, key=lambda x: x[1])
    trough_t, trough_v = min(pts, key=lambda x: x[1])
    print(f"  日内峰谷: 峰 {_wan(peak_v)}@{peak_t:%H:%M} / 谷 {_wan(trough_v)}@{trough_t:%H:%M}"
          f"  |  现值较峰 {_wan(v1 - peak_v)}")

    # 近 30 分钟方向
    base = None
    for pt, pv in reversed(pts):
        if (t1 - pt).total_seconds() >= 1800:
            base = (pt, pv)
            break
    if base is not None:
        bt, bv = base
        d30 = v1 - bv
        tag = "走强" if d30 > 0 else ("走弱" if d30 < 0 else "走平")
        print(f"  近30分钟: {_wan(d30)}（{bt:%H:%M}→{t1:%H:%M} {tag}）")


def _print_daily_trend(code: str, market: str, days: int, q: Quote) -> list[KlineData] | None:
    print()
    print("=" * 72)
    print(f"【3. 近 {days} 日 K 线 + 趋势】")
    print("=" * 72)
    klines = _fetch_daily_klines(code, market, days)
    if not klines:
        print("  ⚠️ 未查到日 K 线数据")
        return None
    closes = [k.close for k in klines if k.close is not None]
    tech = get_technical_summary(q, klines)
    if closes:
        ma5, ma10, ma20, ma60 = _ma(closes, 5), _ma(closes, 10), _ma(closes, 20), _ma(closes, 60)
        print(f"  收盘 {_f(closes[-1])}  |  MA5 {_f(ma5)}  MA10 {_f(ma10)}  MA20 {_f(ma20)}  MA60 {_f(ma60)}")
        w = min(30, len(closes))
        seg = closes[-w:]
        rng = (seg[-1] - seg[0]) / seg[0] * 100 if seg and seg[0] else None
        print(f"  均线排列: {tech.ma_alignment or '数据不足'}")
        print(f"  RSI {_f(tech.rsi, 0)}  |  MACD DIF {_f(tech.macd_dif, 3)} DEA {_f(tech.macd_dea, 3)} 柱 {_f(tech.macd_histogram, 3)}"
              f"  |  KDJ K {_f(tech.kdj_k, 0)} D {_f(tech.kdj_d, 0)} J {_f(tech.kdj_j, 0)}")
        print(f"  近{w}日: 高 {_f(max(seg))} / 低 {_f(min(seg))}  区间涨跌幅 {_f(rng, 2)}%")
        if tech.bb_upper is not None:
            print(f"  布林带: 上 {_f(tech.bb_upper)} 中 {_f(tech.bb_middle)} 下 {_f(tech.bb_lower)}  带宽 {_f(tech.bb_width, 1)}%")
        if tech.has_gap:
            print(f"  跳空: {tech.gap_type} {tech.gap_detail}")
        sr = calc_support_resistance(klines, lookback=20)
        print(f"  关键位: 支撑 {_f(sr.support)} / 压力 {_f(sr.resistance)}")
        regime = detect_market_regime(tech, closes[-1], sr.atr)
        print(f"  市场状态: {regime.regime}（置信度 {regime.confidence}）→ {regime.suggestion}")

        # ---- 量能分析（量价关系 + OBV 能量潮 + 地量/滞涨）----
        print(f"  量价关系: {analyze_volume_price(q, klines)}")
        print(f"  OBV能量潮: {tech.obv_signal or '中性'}")
        if is_low_volume(klines):
            print("  ⚠️ 地量: 成交量创近20日新低（交投清淡，变盘前兆）")
        if is_stagflation(q, klines):
            print("  ⚠️ 滞涨: 涨幅小但明显放量（上方抛压/主力出货嫌疑）")
    print(f"  日期        开      高      低      收      涨跌幅")
    tail = klines[-min(10, len(klines)):]
    start_idx = len(klines) - len(tail)
    for i, k in enumerate(tail):
        prev = klines[start_idx + i - 1].close if (start_idx + i) > 0 else None
        pct = (k.close - prev) / prev * 100 if (prev and k.close is not None) else None
        print(f"    {k.date}  {_f(k.open)} {_f(k.high)} {_f(k.low)} {_f(k.close)} "
              f"{_f(pct, 2)}%")
    return klines


def _print_flow_trend(code: str, name: str, mx):
    print()
    print("=" * 72)
    print("【4. 近 5 日资金流趋势（亿元，+净流入 / -净流出）】")
    print("=" * 72)
    if mx is None or not mx.available:
        print("  ⚠️ 未配置 MX_APIKEY，跳过近 5 日资金流趋势（当日资金流见【2】）")
        return None
    window = max(5, int(5 * 1.5) + 3)
    q = (f"{code} {name} 近{window}日 资金流向 "
         f"主力净流入 超大单净流入 大单净流入 中单净流入 小单净流入").strip()
    rows, seen = [], set()
    try:
        for t in mx.query_structured(q):
            for r in t.get("rows") or []:
                d = _norm_date(r.get("日期"))
                main = _parse_amount(r.get("主力净流入资金"))
                if not d or main is None or d in seen:
                    continue
                seen.add(d)
                rows.append((d, r))
    except Exception:
        rows = []
    if not rows:
        print("  ⚠️ 未查到近 5 日资金流数据")
        return None
    rows.sort(key=lambda x: x[0], reverse=True)
    print("  日期          主力     超大单   大单     中单     小单")
    for d, r in rows[:5]:
        cells = [_fmt_amount(_parse_amount(r.get(k))) for k in
                 ("主力净流入资金", "超大单净流入资金", "大单净流入资金", "中单净流入资金", "小单净流入资金")]
        print(f"  {d}  " + "  ".join(cells))
    tot = sum((_parse_amount(r.get("主力净流入资金")) or 0) for _, r in rows[:5])
    print(f"  → 5 日主力累计净流入: {tot / 1e8:+.2f} 亿")
    return tot


def _print_t0_measure(code: str, market: str, q: Quote):
    print()
    print("=" * 72)
    print("【5. 做 T 测算（5 分钟 K 线）】")
    print("=" * 72)
    klines = _fetch_min_klines(code, market)
    if not klines:
        print("  ⚠️ 未查到 5 分钟 K 线数据，无法做 T 测算")
        return
    if (q.price or q.pre_close or 0) <= 0:
        print("  ⚠️ 无有效现价")
        return

    m = evaluate_t0_measure(q, klines)
    is_etf = q.type and "ETF" in q.type
    print(f"  支撑 {_f(m['support'])}  压力 {_f(m['resistance'])}  ATR {_f(m['atr'], 3)}")
    print(f"  日内振幅 {_f(m['amp'], 2)}%  |  日内位置 {_f(m['pos'], 0)}%  |  振幅门槛 {m['min_amp']}%（{'ETF' if is_etf else '个股'}）")

    # 5 分钟均线排列 → 单边 vs 震荡；做 T 只适合震荡（不接单边趋势）。
    # 注意：单边/震荡判定在 evaluate_t0_measure 内直接用 tech.ma_alignment，不能用
    # detect_market_regime（其 bb_width<5% 阈值按日K校准，喂 5 分钟K线几乎恒判「窄幅震荡」）。
    is_trend = m["ma_align"] in ("多头排列", "空头排列")
    print(f"  市场状态(5min): {m['ma_align']}（{'单边' if is_trend else '震荡'}）")

    # ---- 做 T 可行性硬门槛（稳健优先：默认不建议，全部满足才建议操作）----
    if not m["suitable"]:
        print(f"  ❌ 今日不适合 T+0 操作：{'；'.join(m['reasons'])}")
        print(f"  参考挂单价（仅技术位参考，不建议下单）: 买入 {_f(m['buy_price'], 3)}   卖出 {_f(m['sell_price'], 3)}")
    else:
        print(f"  ✅ 适合做 T（震荡 + 振幅/区间充足）")
        print(f"  做 T 建议买单: {_f(m['buy_price'], 3)}   卖单: {_f(m['sell_price'], 3)}")
    return klines


def _print_intraday_volume(code: str, market: str, min_klines=None):
    """【6 盘中量能走势】分时量能五维度：量能趋势 / 量价配合 / 尾盘异动 / 放量滞涨 / 放量止跌。

    数据源 = 5 分钟 K 线（复用做T测算同一份），核心回答「价涨量能有没有持续跟上」——
    上涨缩量、下跌放量 = 追高无力，大概率回落；上涨放量、下跌缩量 = 健康；
    放量滞涨 = 单根 bar 放量却涨不动（冲高回落长上影，抛压主导），派发/上方抛压重；
    放量止跌 = 单根 bar 放量却跌不动（下探回升长下影，承接主导），底部承接。
    """
    print()
    print("=" * 72)
    print("【6. 盘中量能走势（5 分钟 K 线）】")
    print("=" * 72)
    if min_klines is None:
        min_klines = _fetch_min_klines(code, market)
    info = analyze_intraday_volume(min_klines)
    if not info["ok"]:
        print(f"  ⚠️ {info['note']}")
        return
    print(f"  今日 bar 数 {info['n_bars']}")
    print(f"  量能趋势: {info['trend']}"
          + (f"（午后/早盘量比 {info['trend_ratio']}）" if info["trend_ratio"] is not None else ""))
    print(f"  量价配合: {info['vol_price']}"
          + (f"（上涨/下跌量比 {info['up_vol_ratio']}）" if info["up_vol_ratio"] is not None else ""))
    print(f"  尾盘异动: {info['tail']}"
          + (f"（尾盘/全天量比 {info['tail_ratio']}）" if info["tail_ratio"] is not None else ""))
    if info.get("stagflation_count"):
        print(f"  放量滞涨: {info['stagflation']}（共 {info['stagflation_count']} 根）")
    else:
        print(f"  放量滞涨: {info['stagflation']}")
    if info.get("absorption_count"):
        print(f"  放量止跌: {info['absorption']}（共 {info['absorption_count']} 根）")
    else:
        print(f"  放量止跌: {info['absorption']}")


# ---------------------------------------------------------------- 抄底信号

def _ema(values: list[float], n: int) -> list[float]:
    """指数移动平均（首值用序列首值初始化），返回与输入等长的序列。"""
    if not values:
        return []
    k = 2.0 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _macd_hist_series(closes: list[float]) -> list[float]:
    """MACD 柱状图序列（(DIF - DEA) * 2），与 closes 对齐；数据不足返回 []。"""
    if len(closes) < 26 + 9:
        return []
    dif = [a - b for a, b in zip(_ema(closes, 12), _ema(closes, 26))]
    dea = _ema(dif, 9)
    return [2.0 * (d - e) for d, e in zip(dif, dea)]


def _detect_bottom_divergence(closes: list[float]) -> tuple[bool, str]:
    """MACD 底背离：最近一段价格创出新低，但 MACD 柱底部抬升。

    分段对比：后段最近 5 根 vs 前段（约前 25~5 根）。
    """
    if len(closes) < 30:
        return False, "数据不足"
    hist = _macd_hist_series(closes)
    if len(hist) < 30:
        return False, "数据不足"
    price_new_low = min(closes[-5:]) < min(closes[-25:-5])
    hist_risen = min(hist[-5:]) > min(hist[-25:-5])
    if price_new_low and hist_risen:
        return True, "价创新低但 MACD 柱未创新低（底背离）"
    return False, "无底背离"


def _detect_reversal_pattern(klines: list[KlineData]) -> tuple[bool, str]:
    """止跌 K 线形态：长下影/锤子线，或看涨吞没。"""
    if len(klines) < 2:
        return False, "数据不足"
    last, prev = klines[-1], klines[-2]
    if None in (last.open, last.high, last.low, last.close):
        return False, "数据不足"
    o, h, l, c = last.open, last.high, last.low, last.close
    rng = h - l
    if rng <= 0:
        return False, "无"
    body = abs(c - o)
    lower_shadow = min(o, c) - l
    upper_shadow = h - max(o, c)
    if lower_shadow >= 2 * body and lower_shadow >= 0.4 * rng and upper_shadow <= 0.3 * rng:
        return True, f"长下影/锤子线（下影占区间 {lower_shadow / rng * 100:.0f}%）"
    if None not in (prev.open, prev.close):
        if (prev.close < prev.open and c > o
                and o <= min(prev.open, prev.close) and c >= max(prev.open, prev.close)):
            return True, "看涨吞没（阳线吞没前日阴线）"
    return False, "无"


def _print_bottom_signal(code: str, market: str, days: int, q: Quote,
                         ff: FundFlowDetail | None, flow_sum: float | None,
                         klines: list[KlineData] | None):
    print()
    print("=" * 72)
    print("【7. 抄底信号测算（深度回撤 + 止跌确认）】")
    print("=" * 72)
    if not klines:
        print("  ⚠️ 无日 K 线数据，无法测算抄底信号")
        return
    closes = [k.close for k in klines if k.close is not None]
    if len(closes) < 20:
        print("  ⚠️ 日 K 线不足 20 根，无法测算抄底信号")
        return

    tech = get_technical_summary(q, klines)
    is_etf = code.startswith(("51", "56", "58", "15", "16", "18"))
    deep_drop_threshold = -10.0 if is_etf else -15.0      # 深度回撤门槛

    pct20 = (closes[-1] - closes[-20]) / closes[-20] * 100
    pct5 = (closes[-1] - closes[-6]) / closes[-6] * 100 if len(closes) >= 6 else None

    # ---- 核心门槛：深度回撤（近20日跌幅，唯一被回测证实的均值回归 base）----
    # 回测结论（中证1000 × 12 日，7692 样本）：深跌 20日 +1.2%（基准 +0.5%），
    # 但「更深≠更好」——跌超 -20% 的票 20日 收益 0%、胜率 50%，无额外 edge，故不设高确信档。
    oversold = (tech.rsi is not None and tech.rsi < 30) or (tech.kdj_j is not None and tech.kdj_j < 0)
    deep_drop = pct20 <= deep_drop_threshold

    # ---- 正向确认：止跌 K 线形态（唯一被回测证实能显著增益的确认）----
    # 回测结论：深跌 + 止跌形态 → 20日 +10.2%、86.7% 胜率（vs 深跌单独 +1.2%），
    # 与 left-side 独立回测「止跌形态是最强单信号 fut20 +4.8%/66%」交叉印证。
    pattern, pattern_detail = _detect_reversal_pattern(klines)

    # ---- 仅参考项（回测显示叠加在深跌上无增量，不改变结论）----
    # 底背离：深跌+底背离 20日 +0.7%（中性）；技术超卖：深跌+超卖 +0.1%（无增量）。
    div, div_detail = _detect_bottom_divergence(closes)
    intraday_flow_div = (q.change_pct is not None and q.change_pct < 0
                         and ff is not None and ff.is_valid
                         and ff.main_net is not None and ff.main_net > 0)
    # 5日主力累计净流入需达到一定量级才算「吸筹」，避免 +0.0x 亿的噪声误判
    flow_div = intraday_flow_div or (pct5 is not None and pct5 < 0
                                     and flow_sum is not None and flow_sum > 5e7)
    # 靠近强支撑不作加分（回测：深跌+靠近支撑 20日 -2.2%，小盘股「支撑」更像会被跌穿的磁铁）
    near_support = False
    if tech.support and q.price:
        if tech.atr and tech.atr > 0:
            near_support = (q.price - tech.support) / tech.atr <= 1.5
        else:
            near_support = (q.price - tech.support) / tech.support <= 0.03

    def _chk(v: bool) -> str:
        return "✅" if v else "❌"

    print(f"  近20日跌幅 {_f(pct20, 2)}%  近5日跌幅 {_f(pct5, 2)}%  现价 {_f(q.price, 3)}")
    print(f"  深度回撤(≤{deep_drop_threshold:.0f}%{'ETF' if is_etf else '个股'}): {_chk(deep_drop)}")
    print(f"  止跌K线形态(正向确认): {_chk(pattern)}  {pattern_detail}")
    print(f"  底背离(MACD, 仅参考): {_chk(div)}  {div_detail}")
    print(f"  技术超卖(RSI<30/KDJ J<0, 仅参考): {_chk(oversold)}  RSI {_f(tech.rsi, 0)}  KDJ J {_f(tech.kdj_j, 0)}")
    flow_txt = f"近5日主力 {flow_sum / 1e8:+.2f} 亿" if flow_sum is not None else "无数据"
    print(f"  资金背离吸筹(价跌主力流入, 仅参考): {_chk(flow_div)}  {flow_txt}")
    print(f"  靠近强支撑(支撑 {_f(tech.support, 3)}, 不作加分): {_chk(near_support)}")

    # ---- 聚合判定（回测校准：深度回撤为核心，止跌形态为正向确认）----
    if not deep_drop:
        verdict = "❌ 无抄底信号（近20日未深度回撤，仍在半山腰），不接飞刀"
    elif pattern:
        verdict = (f"✅ 深度回撤 {pct20:.1f}% + 止跌形态确认，可尝试左侧抄底"
                   f"（回测20日 +10.2%/86.7% 胜率，设好止损）")
    else:
        verdict = (f"⚠️ 深度回撤 {pct20:.1f}% 但未见止跌形态，可轻仓埋伏，"
                   f"等止跌K线出现再加（设好止损）")
    print(f"  → 判定: {verdict}")


# ---------------------------------------------------------------- 环境层

def _market_stance(idx_chgs: list[float], up_ratio: float | None) -> str:
    """由核心指数平均涨跌 + 上涨占比，给一个环境强弱标签（供 AI 过滤仓位，非硬信号）。"""
    if not idx_chgs and up_ratio is None:
        return "数据不足"
    avg = sum(idx_chgs) / len(idx_chgs) if idx_chgs else None
    parts = []
    if avg is not None:
        if avg >= 0.5:
            parts.append("指数偏强")
        elif avg <= -0.5:
            parts.append("指数偏弱")
        else:
            parts.append("指数平盘")
    if up_ratio is not None:
        if up_ratio >= 60:
            parts.append("普涨")
        elif up_ratio <= 35:
            parts.append("普跌")
        else:
            parts.append("分化")
    return " / ".join(parts) if parts else "数据不足"


def _print_market_env():
    """【0 环境层】轻量大环境：核心指数涨跌 + 市场广度（涨跌家数/成交额）。

    环境过滤层，非买卖信号：大盘趋势下跌 → 买入类动作(建/加/抄底)降级、卖出类(减/清)升级；
    大盘普涨 → 反之。拉取失败静默降级，不阻塞个股数据。
    """
    print()
    print("=" * 72)
    print("【0. 大盘环境（环境过滤层，非买卖信号）】")
    print("=" * 72)

    idx_chgs: list[float] = []
    idx_parts: list[str] = []
    try:
        for q in fetch_major_indices():
            if q.name in _ENV_INDICES:
                idx_parts.append(f"{q.name} {_f(q.change_pct, 2)}%")
                if q.change_pct is not None:
                    idx_chgs.append(q.change_pct)
    except Exception:
        idx_parts = []

    up = down = flat = 0
    total_amount = 0.0
    breadth_ok = False
    # 广度优先同花顺全市场快照（稳定、约 6 页拉满、不受 push2 反爬影响）；失败回退东财 clist
    try:
        snap = fetch_all_market_snapshot()
        if len(snap) >= 4500:
            for it in snap:
                chg = _num(it.get("price_change_ratio_pct"))
                if chg is None:
                    continue
                if chg > 0:
                    up += 1
                elif chg < 0:
                    down += 1
                else:
                    flat += 1
                total_amount += _num(it.get("turnover")) or 0.0
            breadth_ok = True
    except Exception:
        pass
    if not breadth_ok:
        up = down = flat = 0
        total_amount = 0.0
        try:
            raw = _fetch_em_clist(_FS_ALL_A, _EM_BREADTH_FIELDS, fid="f3")
            for it in raw:
                chg = _num(it.get("f3"))
                if chg is None:
                    continue
                if chg > 0:
                    up += 1
                elif chg < 0:
                    down += 1
                else:
                    flat += 1
                total_amount += _num(it.get("f6")) or 0.0
        except Exception:
            pass

    if not idx_parts and not (up + down + flat):
        print("  ⚠️ 大盘环境数据不可达（跳过环境层）")
        return

    if idx_parts:
        print("  指数: " + "  ".join(idx_parts))
    total = up + down + flat
    if total:
        if total < 4500:  # 全 A 股约 5000+，分页被截断时广度数据不可信
            print(f"  ⚠️ 广度数据不完整（仅 {total} 只，分页截断），上涨占比不可用")
        else:
            ratio = up / total * 100
            print(f"  广度: 上涨 {up} / 下跌 {down} / 平盘 {flat}  （上涨占比 {ratio:.0f}%）"
                  f"  成交额 {total_amount / 1e8:.0f} 亿")
            print(f"  环境强弱: {_market_stance(idx_chgs, ratio)}")


def _fetch_stock_news(code: str, limit: int = 5) -> list[dict]:
    """东财个股新闻（curl_cffi 浏览器指纹直连东财搜索 JSONP，绕过 akshare 的 `\\u3000` regex bug）。

    东财对普通 requests 只回「股票搜索(passportWeb)」降级结果，需 curl_cffi impersonate
    才能拿到新闻正文(cmsArticleWebOld)。返回 [{"title", "date", "media"}...] 最新在上；
    无 curl_cffi / 失败返回 []。
    """
    import json as _json
    import time as _time
    try:
        from curl_cffi import requests as _creq
    except Exception:
        return []

    url = "https://search-api-web.eastmoney.com/search/jsonp"
    inner = {
        "uid": "", "keyword": code, "type": ["cmsArticleWebOld"],
        "client": "web", "clientType": "web", "clientVersion": "curr",
        "param": {"cmsArticleWebOld": {
            "searchScope": "default", "sort": "default",
            "pageIndex": 1, "pageSize": max(limit, 5),
            "preTag": "<em>", "postTag": "</em>"}},
    }
    params = {
        "cb": f"cb_{int(_time.time() * 1000)}",
        "param": _json.dumps(inner, ensure_ascii=False),
        "_": str(int(_time.time() * 1000)),
    }
    try:
        resp = _creq.get(url, params=params, impersonate="chrome")
    except Exception:
        return []
    text = getattr(resp, "text", "") or ""
    start, end = text.find("("), text.rfind(")")
    if start == -1 or end == -1:
        return []
    try:
        payload = _json.loads(text[start + 1:end])
    except Exception:
        return []
    items = ((payload.get("result") or {}).get("cmsArticleWebOld")) or []
    out = []
    for it in items[:limit]:
        title = str(it.get("title") or "")
        for tag in ("<em>", "</em>"):
            title = title.replace(tag, "")
        out.append({"title": title.strip(),
                    "date": str(it.get("date") or "").strip(),
                    "media": str(it.get("mediaName") or "").strip()})
    return out


def _print_news_risk(code: str, name: str):
    """【0b 盘中消息风险层】拉大盘快讯 + 个股新闻标题，供 AI 判突发利好/利空。

    只做风险提示：突发利空 → 一票否决抄底/追涨；突发利好 → 仍看量价是否确认。
    不自动判新闻情绪（噪音大），拉取失败静默跳过。
    """
    print()
    print("=" * 72)
    print("【0b. 盘中消息 · 风险提示层（大盘快讯 + 个股新闻，供判突发利好/利空）】")
    print("=" * 72)

    # 大盘快讯（复用盯盘快讯缓存，新浪滚动快讯；缓存缺失时自动回退实时拉取）
    try:
        mkt = fetch_market_news_cached(0, 24, max_count=6)
        if mkt:
            print(f"  大盘快讯（前 {len(mkt)} 条，最新在上）：")
            for n in mkt:
                print(f"    - [{n.time}] {n.title[:60]}")
        else:
            print("  ⚠️ 大盘快讯无数据")
    except Exception:
        print("  ⚠️ 大盘快讯拉取失败")

    # 个股新闻（东财搜索，针对减持/问询/业绩预告等个股级突发）
    news = _fetch_stock_news(code)
    if news:
        print(f"  个股新闻（前 {len(news)} 条，最新在上）：")
        for n in news:
            print(f"    - [{n['date'][:16]}] {n['title'][:60]}")
    else:
        print("  ⚠️ 个股新闻拉取失败/无数据")


def _print_industry(code: str):
    """【0c 行业走势】个股所属行业（东财 f100 → 同花顺行业指数）的趋势 + 相对强弱。

    环境过滤层，非买卖信号：行业趋势向上 = 个股顺水行舟；行业整体走弱 = 个股再强也难独善其身。
    拉取失败静默降级，不阻塞个股数据；ETF 无个股行业归属，直接跳过。
    """
    if code.startswith(("51", "56", "58", "15", "16", "18")):
        return  # ETF 无个股行业归属，跳过

    print()
    print("=" * 72)
    print("【0c. 行业走势（环境过滤层：所属行业趋势 + 相对强弱）】")
    print("=" * 72)

    try:
        from app.hithink import fetch_index_kline, fetch_index_snapshot, match_industry_index
        ind_map = fetch_stock_industry_map([code])
        industry = ind_map.get(code)
        if not industry:
            print("  ⚠️ 未查到个股所属行业（东财行业分类不可达），跳过行业层")
            return
        hit = match_industry_index(industry)
        if not hit:
            print(f"  ⚠️ 行业「{industry}」在 同花顺行业指数 中无对应，跳过行业层")
            return
        thscode, index_name = hit["thscode"], hit["index_name"]
        snap = fetch_index_snapshot([thscode]).get(thscode) or {}
        chg = snap.get("price_change_ratio_pct")
        kl = fetch_index_kline(thscode, days=60)
    except Exception as e:
        print(f"  ⚠️ 行业数据拉取失败，跳过行业层（{type(e).__name__}）")
        return

    if not kl or len(kl) < 20:
        print(f"  ⚠️ 行业「{index_name}」K 线数据不足，跳过")
        return

    closes = [k["close"] for k in kl if k.get("close") is not None]
    ma5, ma10, ma20 = _ma(closes, 5), _ma(closes, 10), _ma(closes, 20)
    rsi = calc_rsi(closes, 14)
    pct5 = (closes[-1] - closes[-6]) / closes[-6] * 100 if len(closes) >= 6 else None
    pct20 = (closes[-1] - closes[-20]) / closes[-20] * 100 if len(closes) >= 20 else None

    if ma5 is not None and ma10 is not None and ma20 is not None:
        if ma5 > ma10 > ma20:
            align = "多头排列"
        elif ma5 < ma10 < ma20:
            align = "空头排列"
        else:
            align = "均线缠绕"
    else:
        align = "数据不足"

    print(f"  行业: {industry}（同花顺指数 {index_name}）  今日涨跌 {_f(chg, 2)}%")
    print(f"  MA5 {_f(ma5)}  MA10 {_f(ma10)}  MA20 {_f(ma20)}  均线 {align}")
    print(f"  RSI(14) {_f(rsi, 0)}  |  近5日 {_f(pct5, 2)}%  近20日 {_f(pct20, 2)}%")

    # 相对大盘（vs 沪深300 近20日，供判行业是领涨还是补涨）
    try:
        hs = fetch_index_kline("000300.SH", days=60)
        hc = [k["close"] for k in hs if k.get("close") is not None]
        if len(hc) >= 20 and pct20 is not None:
            hs20 = (hc[-1] - hc[-20]) / hc[-20] * 100
            rel = pct20 - hs20
            print(f"  相对沪深300: 行业近20日 {pct20:+.1f}% vs 沪深300 {hs20:+.1f}%"
                  f" → 相对强弱 {rel:+.1f}pp（{'强于' if rel > 0 else '弱于'}大盘）")
    except Exception:
        pass


def main():
    if len(sys.argv) < 2:
        print("用法: py .claude/skills/intraday-signal/analyze_intraday.py <代码> [名称] [天数]")
        return 2

    code, name, days = _parse_args(sys.argv)
    market = _detect_market(code)

    load_env(_ROOT)
    config = Config(_ROOT / "watchlist_config.json")

    # ---- 实时快照（必取，无则不往下走）----
    q = _fetch_realtime(code, name)
    if q is None:
        print(f"❌ 未获取到 {code} 实时行情（代码无效 / 非交易时段 / 网络异常）")
        return 1

    # ---- 环境层（先自上而下读大盘 + 个股消息 + 行业，再读个股）----
    _print_market_env()
    _print_news_risk(code, name)
    _print_industry(code)

    _print_realtime(q)

    # ---- 当日资金流（东财 1 分钟序列一次拿全；失败再退回单点/日线/妙想）----
    series = ff = None
    try:
        series = fetch_fund_flow_intraday_series(code, market)
    except Exception:
        series = None
    if series:
        ff = fund_flow_detail_from_series(series)
    if ff is None:
        try:
            ff = fetch_fund_flow_detail(code, market)
        except Exception:
            ff = None
    _print_fund_flow(code, market, ff, series)

    # ---- 近 N 日 K 线 + 趋势 ----
    klines = _print_daily_trend(code, market, days, q)

    # ---- 近 5 日资金流趋势（妙想，可选）----
    mx = None
    if config.mx_apikeys:
        try:
            from app.miaoxiang import MXClient
            mx = MXClient(config.mx_apikeys)
        except Exception:
            mx = None
    flow_sum = _print_flow_trend(code, name, mx)

    # ---- 做 T 测算（5 分钟 K 线）----
    min_klines = _print_t0_measure(code, market, q)

    # ---- 盘中量能走势（复用做T的5分钟K线）----
    _print_intraday_volume(code, market, min_klines)

    # ---- 抄底信号测算（深度回撤 + 参考确认）----
    _print_bottom_signal(code, market, days, q, ff, flow_sum, klines)

    return 0


if __name__ == "__main__":
    sys.exit(main())
