#!/usr/bin/env python3
"""日内顶底雷达（intraday-top）：一次扫描同时给出「冲高衰竭」顶部与「探底回升」底部。

顶部三层状态机（只用已完成 5 分钟 bar，无未来函数）：
    L1 预警：5min 创日内新高却收在区间下沿（长上影/阴线，常伴缩量新高），
            且下一根不再创新高 → 顶部预警，不追高。
    L2 确认：L1 后连续 2 根 5min 收盘跌破当日累计 VWAP，距高点回撤 ≥0.3%
            → 顶部确认，高β持仓考虑减仓。
    L3 加速：收盘跌破早盘（10:30 前）低点 → 下跌加速，优先降仓。

底部（镜像）：
    B1 预警：创日内新低却收在区间上沿（长下影/阳线），下一根不再创新低。
    B2 确认：B1 后连续 2 根站上 VWAP，反弹 ≥0.3%。
    B3 启动：收盘突破早盘高点 → 右侧确认。

适用：创业板/中证1000/科创50、300/688/920 个股、成长主题 ETF。
上证50/沪深300/红利/银行等权重只作环境参照（打印但不发信号）。

用法:
    py .../scan_intraday_top.py                    # 顶部 + 底部 + 合并时间线（默认）
    py .../scan_intraday_top.py --top              # 只看顶部
    py .../scan_intraday_top.py --bottom           # 只看底部
    py .../scan_intraday_top.py 指数               # 只看 4 个基准指数
    py .../scan_intraday_top.py 持仓               # 只看持仓/自选高β
    py .../scan_intraday_top.py 399006,000852,512480
    py .../scan_intraday_top.py --backtest 20      # 近20日顶部阈值回测
    py .../scan_intraday_top.py --backtest 20 --bottom   # 近20日底部阈值回测

数据源：5 分钟 K 线（新浪→腾讯多源熔断池），免费，不依赖 MX_APIKEY。
"""
from __future__ import annotations

import csv
import sys
from datetime import datetime
from pathlib import Path

# 强制 UTF-8 输出，避免 Windows 控制台中文乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

import logging
logging.disable(logging.WARNING)

try:
    from app.utils import load_env
    load_env(_ROOT)
except Exception:
    pass

from app.helpers import _detect_market
from app.intraday_top import (
    BOTTOM_LABEL,
    BOTTOM_RANK,
    INDEX_TARGETS,
    LEVEL_LABEL,
    backtest_bottom_summary,
    backtest_summary,
    build_context_warnings,
    evaluate_bottom_state,
    evaluate_top_state,
    is_high_beta,
)
from app.sector_proxy import proxy_etf, sector_for
from app.technical import _fetch_minute_pooled, fetch_historical_kline

COLOR = {
    "L1": "\033[93m",
    "L2": "\033[91m",
    "L3": "\033[1;91m",
    "B1": "\033[93m",
    "B2": "\033[92m",
    "B3": "\033[1;92m",
    "dim": "\033[2m",
    "bold": "\033[1m",
    "reset": "\033[0m",
}

TOP_RANK = {"L3": 3, "L2": 2, "L1": 1, "": 0}
BOTTOM_RANK_LOCAL = {"B3": 3, "B2": 2, "B1": 1, "": 0}


def _hm(ts: str) -> str:
    return ts[11:16] if len(ts) >= 16 else ts


def _disp_w(s: str) -> int:
    """终端显示宽度：中文/全角按 2 列算。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def _pad(s: str, width: int) -> str:
    return s + " " * max(0, width - _disp_w(s))


def _read_codes_from_csv(name: str) -> list[tuple[str, str, str]]:
    path = _ROOT / name
    out: list[tuple[str, str, str]] = []
    if not path.exists():
        return out
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            code = (row.get("code") or "").strip()
            market = (row.get("market") or "").strip().upper()
            cname = (row.get("name") or "").strip() or code
            if not code or not code[0].isdigit() or len(code) != 6:
                continue
            market = _detect_market(code, market)
            out.append((code, market, cname))
    return out


def _default_targets() -> list[tuple[str, str, str, bool]]:
    targets: list[tuple[str, str, str, bool]] = []
    seen: set = set()
    for code, market, name, applicable in INDEX_TARGETS:
        targets.append((code, market, name, applicable))
        seen.add(code)
    for code, market, name in _read_codes_from_csv("holdings.csv") + _read_codes_from_csv("watchlist.csv"):
        # 港股/北交所缺可靠的 5min 分钟源，跳过避免「无数据」噪音
        if code in seen or market in ("HK", "BJ"):
            continue
        if is_high_beta(code, name):
            targets.append((code, market, name, True))
            seen.add(code)
            _append_sector_proxy(targets, seen, code, name)
    return targets


def _append_sector_proxy(targets: list, seen: set, code: str, name: str) -> None:
    """把持仓所属行业的代表 ETF 加入扫描池（行业级传导用）。"""
    sector = sector_for(code, name)
    if not sector:
        return
    proxy = proxy_etf(sector)
    if not proxy:
        return
    pcode, pmarket, pname = proxy
    if pcode in seen:
        return
    targets.append((pcode, pmarket, pname, True))
    seen.add(pcode)


def _parse_args(argv: list[str]) -> tuple[list[tuple[str, str, str, bool]], int, str]:
    """返回 (targets, backtest_days, direction)；direction ∈ {both, top, bottom}。"""
    backtest_days = 0
    direction = "both"
    args: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--bottom", "底部"):
            direction = "bottom"
            i += 1
            continue
        if a in ("--top", "顶部"):
            direction = "top"
            i += 1
            continue
        if a in ("--both", "全部"):
            direction = "both"
            i += 1
            continue
        if a == "--backtest":
            backtest_days = int(argv[i + 1]) if i + 1 < len(argv) and argv[i + 1].isdigit() else 20
            i += 2
            continue
        args.append(a)
        i += 1

    if not args:
        return _default_targets(), backtest_days, direction
    if args[0] == "指数":
        return [(c, m, n, a) for c, m, n, a in INDEX_TARGETS], backtest_days, direction
    if args[0] == "持仓":
        targets = []
        seen: set = set()
        for c, m, n in _read_codes_from_csv("holdings.csv"):
            if m in ("HK", "BJ") or not is_high_beta(c, n) or c in seen:
                continue
            targets.append((c, m, n, True))
            seen.add(c)
            _append_sector_proxy(targets, seen, c, n)
        return targets, backtest_days, direction

    # 指数代码必须用显式映射：000852 既可能是中证1000指数、也可能是股票 000852
    index_map = {c: (m, n, a) for c, m, n, a in INDEX_TARGETS}
    holdings_map = {c: (m, n) for c, m, n in _read_codes_from_csv("holdings.csv")}
    targets = []
    seen: set = set()
    for token in args[0].replace("，", ",").split(","):
        token = token.strip()
        if not token:
            continue
        if not (token.isdigit() and len(token) == 6):
            continue
        if token in index_map:
            market, name, applicable = index_map[token]
        elif token in holdings_map:
            market, name = holdings_map[token]
            applicable = is_high_beta(token, name)
        else:
            market = _detect_market(token)
            name = token
            applicable = is_high_beta(token, name)
        if market in ("HK", "BJ"):
            continue
        targets.append((token, market, name, applicable))
        seen.add(token)
        _append_sector_proxy(targets, seen, token, name)
    return targets, backtest_days, direction


# ───────────────────────── 数据采集：一次拉取、两侧共用 ─────────────────────────

def _flow_tags(code: str) -> tuple[str, str]:
    """分时资金流确认标签（顶部/底部），无数据返回 ('','')。

    本地 1 分钟资金流（指数自动用代理 ETF）；信号本身不变，只给可信度加注。
    """
    try:
        from app import flow_shape as FS
        shape = FS.read_shape_for(code, session="intraday")
        if not shape:
            return "", ""
        return FS.confirmation_tag(shape, "top"), FS.confirmation_tag(shape, "bottom")
    except Exception:
        return "", ""


def _evaluate_targets(targets: list[tuple[str, str, str, bool]]) -> tuple[list[dict], dict[str, list], list[tuple[str, str]]]:
    """对每个标的只拉一次 5min K，同时算顶部与底部状态。

    返回 (rows, bars_cache, missing)：
      rows: [{code,name,applicable,top,bottom}]
      bars_cache: {code: bars}，供补拉指数背景时复用
      missing: [(code,name)] 无 5min 数据的标的
    """
    cache: dict[str, list] = {}
    rows: list[dict] = []
    missing: list[tuple[str, str]] = []
    for code, market, name, applicable in targets:
        if code not in cache:
            cache[code] = fetch_historical_kline(code, market, days=2, scale=5) or []
        bars = cache[code]
        if not bars:
            missing.append((code, name))
            continue
        top_state = evaluate_top_state(code, name, bars, applicable=applicable)
        bottom_state = evaluate_bottom_state(code, name, bars, applicable=applicable)
        flow_top, flow_bottom = ("", "")
        if (top_state and top_state.level) or (bottom_state and bottom_state.level):
            flow_top, flow_bottom = _flow_tags(code)
        rows.append({
            "code": code,
            "name": name,
            "applicable": applicable,
            "top": top_state,
            "bottom": bottom_state,
            "flow_top": flow_top,
            "flow_bottom": flow_bottom,
        })
    return rows, cache, missing


def _ensure_index_rows(rows: list[dict], cache: dict[str, list]) -> list[dict]:
    """补拉 4 个基准指数的顶部状态（只作背景，不重复进主表）。"""
    have = {r["code"] for r in rows}
    extra: list[dict] = []
    for code, market, name, applicable in INDEX_TARGETS:
        if code in have:
            continue
        if code not in cache:
            cache[code] = fetch_historical_kline(code, market, days=2, scale=5) or []
        bars = cache[code]
        if not bars:
            continue
        extra.append({
            "code": code, "name": name, "applicable": applicable,
            "top": evaluate_top_state(code, name, bars, applicable=applicable),
            "bottom": None,
        })
    return extra


def _chain(hits) -> str:
    return " → ".join(f"{h.level} {h.time}@{h.price:.3f}" for h in hits if h) or "--"


def _timeline(t, b) -> list[tuple[str, str, float]]:
    """按时间合并顶部/底部命中点，并插入日内低/高标记。"""
    ev: list[tuple[str, str, float]] = []
    if b:
        for h in (b.b1, b.b2, b.b3):
            if h:
                ev.append((h.time, h.level, h.price))
        if b.low_time:
            ev.append((b.low_time, "低", b.day_low))
    if t:
        for h in (t.l1, t.l2, t.l3):
            if h:
                ev.append((h.time, h.level, h.price))
        if t.high_time:
            ev.append((t.high_time, "高", t.day_high))
    # 同一分钟内：先排信号点、后排「低/高」标记（如 B3 突破早盘高点那根即日内高点）
    order = {"低": 1, "高": 1}
    ev.sort(key=lambda x: (x[0], order.get(x[1], 0)))
    return ev


def _phase(t, b) -> str:
    labels = [lv for _tm, lv, _px in _timeline(t, b) if lv not in ("低", "高")]
    return "→".join(labels) if labels else "—"


# ───────────────────────────── 输出：顶部 ─────────────────────────────

def _print_top_section(rows: list[dict]) -> None:
    rows_with = [r for r in rows if r.get("top")]
    if not rows_with:
        print("  无数据。")
        return
    rows_with.sort(key=lambda r: (-TOP_RANK.get(r["top"].level, 0), r["top"].retrace_pct))
    print("  " + _pad("标的", 32) + _pad("层级", 26)
          + _pad("现价", 10) + _pad("日内高点", 20) + _pad("距高", 9)
          + _pad("资金确认", 26) + "触发链路")
    print("  " + "-" * 126)
    for r in rows_with:
        st = r["top"]
        color = COLOR.get(st.level, "")
        level = LEVEL_LABEL.get(st.level, "无信号") if st.level else "无信号"
        if not st.applicable and st.level:
            level += "（仅参照）"
        chain = _chain((st.l1, st.l2, st.l3))
        high = f"{st.day_high:.3f}@{st.high_time}"
        print("  " + _pad(f"{st.name}({st.code})", 32)
              + color + _pad(level, 26) + COLOR['reset']
              + _pad(f"{st.price:.3f}", 10) + _pad(high, 20)
              + _pad(f"{st.retrace_pct:+.2f}%", 9)
              + _pad(r.get("flow_top") or "--", 26) + chain)


def _print_environment(states) -> None:
    ctx = next((s for s in states if s.code == "000016"), None)
    small = next((s for s in states if s.code in ("000852", "399006")), None)
    if ctx and small:
        note = "权重护盘、小票先崩（结构性风险）" if small.retrace_pct - ctx.retrace_pct < -0.5 \
            else "大小盘同步走弱"
        print(f"\n  环境：上证50 距高 {ctx.retrace_pct:+.2f}% vs {small.name} "
              f"{small.retrace_pct:+.2f}% → {note}")


def _print_context(rows: list[dict], cache: dict[str, list]) -> None:
    top_states = [r["top"] for r in rows if r.get("top")]
    states_map = {s.code: s for s in top_states}
    for r in _ensure_index_rows(rows, cache):
        if r.get("top"):
            states_map[r["code"]] = r["top"]
    context = build_context_warnings(
        states_map, [(r["code"], r["name"]) for r in rows]
    )
    if not context:
        return
    print(f"\n  {COLOR['bold']}🌐 上游传导（背景标注，不替代个股自身信号）{COLOR['reset']}")
    for w in context[:12]:
        own = f"自身{w.own_level}" if w.own_level else "自身未触发"
        print(f"  · {w.name}({w.code})  {COLOR['dim']}{own}  |  {w.summary}{COLOR['reset']}")
    if len(context) > 12:
        print(f"  {COLOR['dim']}… 另有 {len(context) - 12} 只{COLOR['reset']}")


def _print_top_details(rows: list[dict]) -> None:
    alerts = [r for r in rows if r.get("top") and r["top"].level and r["top"].applicable]
    if not alerts:
        print(f"\n  {COLOR['dim']}今日暂无有效顶部信号（或仅权重指数触发、已标注仅参照）。"
              f"{COLOR['reset']}")
        return
    print(f"\n  {COLOR['bold']}顶部触发详情{COLOR['reset']}")
    for row in alerts:
        st = row["top"]
        print(f"  · {st.name}({st.code})  {COLOR.get(st.level, '')}{st.level_label}{COLOR['reset']}")
        for r in st.reasons:
            print(f"      {COLOR['dim']}- {r}{COLOR['reset']}")
        fc = row.get("flow_top")
        if fc:
            print(f"      {COLOR['dim']}- 资金确认: {fc}{COLOR['reset']}")
    print(f"\n  {COLOR['dim']}L1=预警(勿追高) / L2=确认(高β持仓考虑减仓) / "
          f"L3=加速(优先降仓)。仅对高β有效，权重/红利不适用。{COLOR['reset']}")


# ───────────────────────────── 输出：底部 ─────────────────────────────

def _print_bottom_section(rows: list[dict]) -> None:
    rows_with = [r for r in rows if r.get("bottom")]
    if not rows_with:
        print("  无数据。")
        return
    rows_with.sort(key=lambda r: (-BOTTOM_RANK.get(r["bottom"].level, 0), -(r["bottom"].upside_pct or 0)))
    print("  " + _pad("标的", 32) + _pad("层级", 26) + _pad("现价", 10)
          + _pad("日内低点", 20) + _pad("反弹", 9) + _pad("向上空间", 11)
          + _pad("盈亏比", 9) + _pad("资金确认", 26) + "触发链路")
    print("  " + "-" * 134)
    for r in rows_with:
        st = r["bottom"]
        color = COLOR.get(st.level, "")
        level = BOTTOM_LABEL.get(st.level, "无信号") if st.level else "无信号"
        if not st.applicable and st.level:
            level += "（仅参照）"
        chain = _chain((st.b1, st.b2, st.b3))
        up = f"{st.upside_pct:+.2f}%" if st.upside_pct is not None else "--"
        rr = f"{st.rr:.1f}x" if st.rr else "--"
        if st.space_ok:
            up += " ✅"
        elif st.level == "B1" and st.space_large:
            up += " 🟡"
        low = f"{st.day_low:.3f}@{st.low_time}"
        print("  " + _pad(f"{st.name}({st.code})", 32)
              + color + _pad(level, 26) + COLOR["reset"]
              + _pad(f"{st.price:.3f}", 10) + _pad(low, 20)
              + _pad(f"{st.rebound_pct:+.2f}%", 9) + _pad(up, 11)
              + _pad(rr, 9) + _pad(r.get("flow_bottom") or "--", 26) + chain)


def _print_bottom_details(rows: list[dict]) -> None:
    alerts = [r for r in rows if r.get("bottom") and r["bottom"].level and r["bottom"].applicable]
    if not alerts:
        print(f"\n  {COLOR['dim']}今日暂无底部信号。{COLOR['reset']}")
        return
    print(f"\n  {COLOR['bold']}底部触发详情{COLOR['reset']}")
    for row in alerts:
        st = row["bottom"]
        print(f"  · {st.name}({st.code})  {COLOR.get(st.level, '')}"
              f"{BOTTOM_LABEL.get(st.level)}{COLOR['reset']}")
        for r in st.reasons:
            print(f"      {COLOR['dim']}- {r}{COLOR['reset']}")
        fc = row.get("flow_bottom")
        if fc:
            print(f"      {COLOR['dim']}- 资金确认: {fc}{COLOR['reset']}")
        if st.upside_pct is not None:
            stop = f"，止损空间 {st.downside_pct:.2f}%" if st.downside_pct else ""
            rr = f"，盈亏比 {st.rr:.1f}x" if st.rr else ""
            flag = ("✅ 空间充足" if st.space_ok
                    else ("🟡 潜在空间充足（待确认）" if st.level == "B1" and st.space_large
                          else "空间一般"))
            print(f"      向上空间 {st.upside_pct:+.2f}%（至 {st.overhead:.3f}）"
                  f"{stop}{rr}  {flag}")
    print(f"\n  {COLOR['dim']}B1=预警(停止杀跌) / B2=确认(试仓/低吸，止损放信号低点) / "
          f"B3=启动(右侧加仓)。向上空间=到昨收/今开/早盘高点的最近压力。{COLOR['reset']}")


# ───────────────────────────── 输出：合并 ─────────────────────────────

def _print_combined(rows: list[dict], cache: dict[str, list]) -> None:
    """顶部 + 底部一屏：合并主表 + 综合时间线 + 两侧触发详情。"""
    print(f"\n{'═' * 104}")
    print(f"  ⚡🌱 日内顶底雷达（顶部 L1-L3 / 底部 B1-B3）  {datetime.now():%Y-%m-%d %H:%M}")
    print(f"{'═' * 104}")

    def _has_sig(r: dict) -> bool:
        t, b = r.get("top"), r.get("bottom")
        return bool((t and t.level and t.applicable) or (b and b.level and b.applicable))

    def _strength(r: dict) -> int:
        t, b = r.get("top"), r.get("bottom")
        return (TOP_RANK.get(t.level, 0) if t else 0) + (BOTTOM_RANK_LOCAL.get(b.level, 0) if b else 0)

    rows_sorted = sorted(rows, key=lambda r: (-int(_has_sig(r)), -_strength(r), r["name"]))

    print("  " + _pad("标的", 30) + _pad("阶段", 16) + _pad("现价", 10)
          + _pad("日内低→高", 22) + _pad("反弹/距高", 15) + _pad("空间/盈亏比", 13)
          + _pad("较昨收", 10) + _pad("资金确认", 26))
    print("  " + "-" * 142)
    for r in rows_sorted:
        t, b = r.get("top"), r.get("bottom")
        ref = t or b
        if not ref:
            continue
        phase = _phase(t, b)
        color = ""
        # 用「当前最后一个信号」上色：有顶信号优先红/黄，其次底部绿
        if t and t.level:
            color = COLOR.get(t.level, "")
        elif b and b.level:
            color = COLOR.get(b.level, "")
        if not r["applicable"] and ((t and t.level) or (b and b.level)):
            phase = "*" + phase
        price = f"{ref.price:.3f}"
        low = f"{b.day_low:.3f}" if b else "--"
        high = f"{t.day_high:.3f}" if t else "--"
        rng = f"{low}→{high}"
        reb = f"{b.rebound_pct:+.2f}%" if b else "--"
        ret = f"{t.retrace_pct:+.2f}%" if t else "--"
        move = f"{reb}/{ret}"
        if b and b.upside_pct is not None:
            rr = f"{b.rr:.1f}x" if b.rr else "--"
            space = f"{b.upside_pct:+.2f}%/{rr}"
            if b.space_ok:
                space += "✅"
            elif b.level == "B1" and b.space_large:
                space += "🟡"
        else:
            space = "--"
        chg = "--"
        if ref.prev_close:
            chg = f"{(ref.price / ref.prev_close - 1) * 100:+.2f}%"
        flow_tag = ""
        if t and t.level:
            flow_tag = r.get("flow_top") or ""
        elif b and b.level:
            flow_tag = r.get("flow_bottom") or ""
        print("  " + _pad(f"{r['name']}({r['code']})", 30)
              + color + _pad(phase, 16) + COLOR["reset"]
              + _pad(price, 10) + _pad(rng, 22)
              + _pad(move, 15) + _pad(space, 13) + _pad(chg, 10)
              + _pad(flow_tag or "--", 26))

    # 综合时间线（把顶/底命中点按时间串成一条）
    timed = [(r, _timeline(r.get("top"), r.get("bottom"))) for r in rows_sorted]
    timed = [(r, ev) for r, ev in timed if len(ev) >= 2]
    if timed:
        print(f"\n  {COLOR['bold']}🔀 综合时间线（低点→底部信号→高点→顶部信号）{COLOR['reset']}")
        for r, ev in timed:
            seg = " → ".join(f"{lv} {tm}@{px:.3f}" for tm, lv, px in ev)
            print(f"  · {r['name']}({r['code']})  {COLOR['dim']}{seg}{COLOR['reset']}")

    _print_environment([r["top"] for r in rows if r.get("top")])
    _print_context(rows, cache)
    _print_top_details(rows)
    _print_bottom_details(rows)


# ───────────────────────────── 回测 ─────────────────────────────

def _print_backtest_bottom(days: int) -> None:
    print(f"\n{'═' * 96}")
    print(f"  日内底部雷达 · 近 {days} 日阈值回测（触发→收盘，收涨为胜）")
    print(f"{'═' * 96}")
    print("  注：样本短、regime 偏弱；B2 的「空间充足」子集仅作方向性参考。\n")
    for code, market, name, applicable in INDEX_TARGETS:
        raw = _fetch_minute_pooled(code, market, 5, days + 1)
        if not raw:
            continue
        by_day: dict[str, list] = {}
        for b in raw:
            by_day.setdefault(b.date[:10], []).append(b)
        by_day = {d: v for d, v in by_day.items() if len(v) >= 8}
        if len(by_day) < 5:
            continue
        bt = backtest_bottom_summary(by_day)
        tag = "" if applicable else "（仅参照）"
        print(f"  {name}({code}) {tag}")
        if not bt:
            print("    无信号\n")
            continue
        for lv in ("B1", "B2", "B3"):
            if lv not in bt:
                print(f"    {lv}: 无信号")
                continue
            d = bt[lv]
            extra = ""
            if lv == "B2" and d.get("space_n"):
                extra = f" | 空间充足子集 {d['space_n']} 日，均值 {d['space_avg_ret']:+.2f}%"
            print(f"    {lv}: 命中 {d['n']}/{len(by_day)} 日 | 收涨 {d['win_rate'] * 100:.0f}% | "
                  f"均值 {d['avg_ret']:+.2f}%{extra}")
        print()


def _price_at_time(bars: list, hhmm: str) -> float | None:
    for b in bars:
        if _hm(b.date) >= hhmm:
            return b.close
    return None


def _print_backtest(days: int) -> None:
    print(f"\n{'═' * 92}")
    print(f"  日内顶部雷达 · 近 {days} 日阈值回测（触发→收盘）")
    print(f"{'═' * 92}")
    print("  注：样本短、且当前处于偏弱 regime，基线对照仅作方向性参考，不是稳定 alpha。\n")

    for code, market, name, applicable in INDEX_TARGETS:
        raw = _fetch_minute_pooled(code, market, 5, days + 1)
        if not raw:
            continue
        by_day: dict[str, list] = {}
        for b in raw:
            by_day.setdefault(b.date[:10], []).append(b)
        by_day = {d: v for d, v in by_day.items() if len(v) >= 8}
        if len(by_day) < 5:
            continue
        bt = backtest_summary(by_day)
        tag = "" if applicable else "（仅参照，不适用）"
        print(f"  {name}({code}) {tag}")
        if not bt:
            print("    无信号\n")
            continue
        for lv in ("L1", "L2", "L3"):
            if lv not in bt:
                print(f"    {lv}: 无信号")
                continue
            d = bt[lv]
            # 基线：同一时刻（各信号时间的均价）→ 收盘，跨全部交易日
            times = []
            for day, bars in by_day.items():
                st = evaluate_top_state(code, name, bars, applicable=True)
                hit = {"L1": st.l1, "L2": st.l2, "L3": st.l3}[lv] if st else None
                if hit:
                    times.append(hit.time)
            base_rets = []
            for t in times:
                vals = []
                for bars in by_day.values():
                    p = _price_at_time(bars, t)
                    if p and bars[-1].close:
                        vals.append((bars[-1].close / p - 1) * 100)
                if vals:
                    base_rets.append(sum(vals) / len(vals))
            base = sum(base_rets) / len(base_rets) if base_rets else 0.0
            edge = d["avg_ret"] - base
            print(f"    {lv}: 命中 {d['n']}/{len(by_day)} 日 | "
                  f"收跌 {d['win_rate'] * 100:.0f}% | 均值 {d['avg_ret']:+.2f}% | "
                  f"同时刻基线 {base:+.2f}% | 超额 {edge:+.2f}%")
        print()


def main() -> None:
    targets, backtest_days, direction = _parse_args(sys.argv[1:])
    if backtest_days:
        if direction == "bottom":
            _print_backtest_bottom(backtest_days)
        else:
            _print_backtest(backtest_days)
        return
    if not targets:
        print("未找到可分析标的（持仓/自选为空，或指定代码无高β特征）。")
        return

    rows, cache, missing = _evaluate_targets(targets)
    if missing:
        for code, name in missing:
            print(f"  {name}({code}) 无 5min 数据")

    if direction == "top":
        print(f"\n{'═' * 92}")
        print(f"  ⚡ 日内顶部雷达  {datetime.now():%Y-%m-%d %H:%M}")
        print(f"{'═' * 92}")
        _print_top_section(rows)
        _print_environment([r["top"] for r in rows if r.get("top")])
        _print_context(rows, cache)
        _print_top_details(rows)
    elif direction == "bottom":
        print(f"\n{'═' * 100}")
        print(f"  🌱 日内底部雷达  {datetime.now():%Y-%m-%d %H:%M}")
        print(f"{'═' * 100}")
        _print_bottom_section(rows)
        _print_bottom_details(rows)
    else:
        _print_combined(rows, cache)


if __name__ == "__main__":
    main()
