#!/usr/bin/env python3
"""日内顶部雷达（intraday-top）：识别「冲高后衰竭」的相对高点。

三层状态机（全部只用已完成的 5 分钟 bar，无未来函数）：

    L1 预警：5min 创日内新高却收在区间下沿（长上影/阴线，常伴缩量新高），
            且下一根不再创新高 → 顶部预警，不追高。
    L2 确认：L1 后连续 2 根 5min 收盘跌破当日累计 VWAP，距高点回撤 ≥0.3%
            → 顶部确认，高β持仓考虑减仓。
    L3 加速：收盘跌破早盘（10:30 前）低点 → 下跌加速，优先降仓。

适用：创业板/中证1000/科创50、300/688/920 个股、成长主题 ETF。
上证50/沪深300/红利/银行等权重只作环境参照（打印但不发信号）。

用法:
    py .claude/skills/intraday-top/scan_intraday_top.py                # 指数 + 持仓中的高β标的
    py .claude/skills/intraday-top/scan_intraday_top.py 指数           # 只看 4 个基准指数
    py .claude/skills/intraday-top/scan_intraday_top.py 持仓           # 只看持仓/自选高β
    py .claude/skills/intraday-top/scan_intraday_top.py 399006,000852,512480
    py .claude/skills/intraday-top/scan_intraday_top.py --backtest 20  # 近20日阈值回测

数据源：5 分钟 K 线（新浪→腾讯多源熔断池），免费，不依赖 MX_APIKEY。
"""
from __future__ import annotations

import csv
import sys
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
    backtest_days = 0
    direction = "top"
    args: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--bottom", "底部"):
            direction = "bottom"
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


def _print_today(targets: list[tuple[str, str, str, bool]]) -> None:
    print(f"\n{'═' * 92}")
    print(f"  ⚡ 日内顶部雷达  {__import__('datetime').datetime.now():%Y-%m-%d %H:%M}")
    print(f"{'═' * 92}")

    states = []
    for code, market, name, applicable in targets:
        bars = fetch_historical_kline(code, market, days=2, scale=5)
        if not bars:
            print(f"  {name}({code}) 无 5min 数据")
            continue
        st = evaluate_top_state(code, name, bars, applicable=applicable)
        if st:
            states.append(st)

    if not states:
        print("  无数据。")
        return

    rank = {"L3": 3, "L2": 2, "L1": 1, "": 0}
    states.sort(key=lambda s: (-rank.get(s.level, 0), s.retrace_pct))

    print("  " + _pad("标的", 32) + _pad("层级", 26)
          + _pad("现价", 10) + _pad("日内高点", 20) + _pad("距高", 9) + "触发链路")
    print("  " + "-" * 100)
    for st in states:
        color = COLOR.get(st.level, "")
        level = LEVEL_LABEL.get(st.level, "无信号") if st.level else "无信号"
        if not st.applicable and st.level:
            level += "（仅参照）"
        chain = " → ".join(
            f"{h.level} {h.time}@{h.price:.3f}" for h in (st.l1, st.l2, st.l3) if h
        ) or "--"
        high = f"{st.day_high:.3f}@{st.high_time}"
        print("  " + _pad(f"{st.name}({st.code})", 32)
              + color + _pad(level, 26) + COLOR['reset']
              + _pad(f"{st.price:.3f}", 10) + _pad(high, 20)
              + _pad(f"{st.retrace_pct:+.2f}%", 9) + chain)

    # 环境参照
    ctx = next((s for s in states if s.code == "000016"), None)
    small = next((s for s in states if s.code in ("000852", "399006")), None)
    if ctx and small:
        note = "权重护盘、小票先崩（结构性风险）" if small.retrace_pct - ctx.retrace_pct < -0.5 \
            else "大小盘同步走弱"
        print(f"\n  环境：上证50 距高 {ctx.retrace_pct:+.2f}% vs {small.name} "
              f"{small.retrace_pct:+.2f}% → {note}")

    # 上游传导：大盘/行业顶部 → 相关持仓（背景标注，不替代自身信号）
    states_map = {s.code: s for s in states}
    # 持仓/代码模式下没扫指数时，补拉 4 个基准指数只作背景，不进主表
    for code, market, name, applicable in INDEX_TARGETS:
        if code in states_map:
            continue
        bars = fetch_historical_kline(code, market, days=2, scale=5)
        if not bars:
            continue
        st = evaluate_top_state(code, name, bars, applicable=applicable)
        if st:
            states_map[code] = st
    context = build_context_warnings(states_map, [(c, n) for c, _m, n, _a in targets])
    if context:
        print(f"\n  {COLOR['bold']}🌐 上游传导（背景标注，不替代个股自身信号）{COLOR['reset']}")
        for w in context[:12]:
            own = f"自身{w.own_level}" if w.own_level else "自身未触发"
            print(f"  · {w.name}({w.code})  {COLOR['dim']}{own}  |  {w.summary}{COLOR['reset']}")
        if len(context) > 12:
            print(f"  {COLOR['dim']}… 另有 {len(context) - 12} 只{COLOR['reset']}")

    # 逐条理由
    alerts = [s for s in states if s.level and s.applicable]
    if alerts:
        print(f"\n  {COLOR['bold']}触发详情{COLOR['reset']}")
        for st in alerts:
            print(f"  · {st.name}({st.code})  {COLOR.get(st.level, '')}{st.level_label}{COLOR['reset']}")
            for r in st.reasons:
                print(f"      {COLOR['dim']}- {r}{COLOR['reset']}")
        print(f"\n  {COLOR['dim']}L1=预警(勿追高) / L2=确认(高β持仓考虑减仓) / "
              f"L3=加速(优先降仓)。仅对高β有效，权重/红利不适用。{COLOR['reset']}")
    else:
        print(f"\n  {COLOR['dim']}今日暂无有效顶部信号（或仅权重指数触发、已标注仅参照）。"
              f"{COLOR['reset']}")


def _print_bottom_today(targets: list[tuple[str, str, str, bool]]) -> None:
    """日内底部雷达：B1/B2/B3 + 向上空间 / 盈亏比。"""
    from datetime import datetime

    print(f"\n{'═' * 100}")
    print(f"  🌱 日内底部雷达  {datetime.now():%Y-%m-%d %H:%M}")
    print(f"{'═' * 100}")

    states = []
    for code, market, name, applicable in targets:
        bars = fetch_historical_kline(code, market, days=2, scale=5)
        if not bars:
            print(f"  {name}({code}) 无 5min 数据")
            continue
        st = evaluate_bottom_state(code, name, bars, applicable=applicable)
        if st:
            states.append(st)
    if not states:
        print("  无数据。")
        return

    states.sort(key=lambda s: (-BOTTOM_RANK.get(s.level, 0), -(s.upside_pct or 0)))
    print("  " + _pad("标的", 32) + _pad("层级", 26) + _pad("现价", 10)
          + _pad("日内低点", 20) + _pad("反弹", 9) + _pad("向上空间", 11)
          + _pad("盈亏比", 9) + "触发链路")
    print("  " + "-" * 108)
    for st in states:
        color = COLOR.get(st.level, "")
        level = BOTTOM_LABEL.get(st.level, "无信号") if st.level else "无信号"
        if not st.applicable and st.level:
            level += "（仅参照）"
        chain = " → ".join(
            f"{h.level} {h.time}@{h.price:.3f}" for h in (st.b1, st.b2, st.b3) if h
        ) or "--"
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
              + _pad(rr, 9) + chain)

    alerts = [s for s in states if s.level and s.applicable]
    if alerts:
        print(f"\n  {COLOR['bold']}底部触发详情{COLOR['reset']}")
        for st in alerts:
            print(f"  · {st.name}({st.code})  {COLOR.get(st.level, '')}"
                  f"{BOTTOM_LABEL.get(st.level)}{COLOR['reset']}")
            for r in st.reasons:
                print(f"      {COLOR['dim']}- {r}{COLOR['reset']}")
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
    else:
        print(f"\n  {COLOR['dim']}今日暂无底部信号。{COLOR['reset']}")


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
    if direction == "bottom":
        _print_bottom_today(targets)
    else:
        _print_today(targets)


if __name__ == "__main__":
    main()
