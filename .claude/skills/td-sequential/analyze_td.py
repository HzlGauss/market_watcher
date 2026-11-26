#!/usr/bin/env python3
"""序列九转（TD Sequential）单标的分析：判断当前「序列低9 / 高9」状态 + 参考位。

核心逻辑（汤姆·迪马克九转序列）：
    - 买入结构（序列低9）：连续「收盘价 < 4 根前收盘价」数到 9 → 下跌动能衰竭、潜在反弹
    - 卖出结构（序列高9）：连续「收盘价 > 4 根前收盘价」数到 9 → 上涨动能衰竭、潜在回落
    - 倒计时 13（简化版）：结构 9 完成后的二次确认计数（仅供参考，非独立信号）

本脚本只负责「取数 + 算计数 + 硬事实输出」；「是否参与 / 买点 / 止损」由 AI 依据
SKILL.md 的分析框架生成。ETF 与个股通用（指标只吃收盘价序列，ETF 走本地 etf_kline 库）。

用法:
    py .claude/skills/td-sequential/analyze_td.py <代码> [名称] [天数]

参数:
    代码   6 位代码（A股个股 或 场内 ETF，如 159915 / 510300）
    名称   名称（可选）
    天数   拉取日K根数（可选，默认 120，上限 250；≥9 即可算序列，越多越能看历史 9 点）
"""
import logging
import os
import sys
from pathlib import Path

os.environ.setdefault("TQDM_DISABLE", "1")
logging.disable(logging.WARNING)
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

from app.utils import load_env
from app.models import WatchItem
from app.helpers import _detect_market
from app.data_fetcher import fetch_quotes
from app.technical import (
    td_sequential,
    td_countdown,
    calc_sma,
    calc_rsi,
    calc_support_resistance,
)
from app.kline_local import fetch_daily_hybrid


def _f(x, nd=2) -> str:
    return f"{x:.{nd}f}" if x is not None else "  --"


def _parse_args(argv):
    code = argv[1].strip()
    name, days = "", 120
    for a in argv[2:]:
        a = a.strip()
        if a.isdigit():
            days = max(9, min(int(a), 250))
        elif a:
            name = a
    return code, name, days


def _realtime(code: str, name: str):
    market = _detect_market(code)
    item = WatchItem(name=name, code=code, market=market, type="其他")
    try:
        quotes = fetch_quotes([item])
        return quotes[0] if quotes else None
    except Exception:
        return None


def main():
    if len(sys.argv) < 2:
        print("用法: py .claude/skills/td-sequential/analyze_td.py <代码> [名称] [天数]")
        return 2

    code, name, days = _parse_args(sys.argv)
    market = _detect_market(code)
    load_env(_ROOT)

    q = _realtime(code, name)
    if q is not None and q.name:
        name = name or q.name
    is_etf = code.startswith(("51", "56", "58", "15", "16", "18"))

    # ---- 日 K 线（本地优先，ETF 自动走 etf_kline 库）----
    klines = fetch_daily_hybrid(code, market, days=days)
    if not klines:
        print(f"❌ 未查到 {code} 日 K 线数据（本地库无此标的且远端不可达）")
        return 1
    closes = [k.close for k in klines]
    valid = [c for c in closes if c is not None]
    if len(valid) < 9:
        print(f"❌ 有效收盘价不足 9 根（当前 {len(valid)}），无法算九转序列")
        return 1

    price = (q.price if q is not None and q.price else closes[-1])
    kind = "场内ETF" if is_etf else "个股"
    n = len(closes)

    # ---- 九转序列 ----
    td = td_sequential(closes)
    highs = [k.high for k in klines]
    lows = [k.low for k in klines]

    # 最近一次低9 / 高9
    last_buy9 = td.buy_nines[-1] if td.buy_nines else None
    last_sell9 = td.sell_nines[-1] if td.sell_nines else None

    # 参考指标
    ma5 = calc_sma(closes, 5)[-1] if len(valid) >= 5 else None
    ma10 = calc_sma(closes, 10)[-1] if len(valid) >= 10 else None
    ma20 = calc_sma(closes, 20)[-1] if len(valid) >= 20 else None
    rsi = calc_rsi(closes)
    sr = calc_support_resistance(klines, lookback=20)

    # ============================================================ 输出
    print("=" * 72)
    print(f"【序列九转（TD Sequential）】{code} {name}（{kind}）")
    print("=" * 72)
    print(f"  现价 {_f(price)}  |  涨跌幅 {_f(q.change_pct) if q else ' --'}%  |  数据 {n} 根日K")

    # ---- 1. 当前结构计数 ----
    print()
    print("=" * 72)
    print("【1. 当前结构计数】")
    print("=" * 72)
    if td.cur_buy >= 9:
        buy_txt = f"✅ 买入结构已到 9（序列低9，近期完成/仍在延伸）"
    elif td.cur_buy >= 7:
        buy_txt = f"⏳ 买入结构进行中 {td.cur_buy}/9（临门一脚，还有 {9 - td.cur_buy} 根成低9）"
    elif td.cur_buy > 0:
        buy_txt = f"🔸 买入结构进行中 {td.cur_buy}/9"
    else:
        buy_txt = "— 当前无进行中的买入结构"
    print(f"  买入结构（低9方向）: {buy_txt}")

    if td.cur_sell >= 9:
        sell_txt = f"✅ 卖出结构已到 9（序列高9，近期完成/仍在延伸）"
    elif td.cur_sell >= 7:
        sell_txt = f"⏳ 卖出结构进行中 {td.cur_sell}/9（还有 {9 - td.cur_sell} 根成高9）"
    elif td.cur_sell > 0:
        sell_txt = f"🔸 卖出结构进行中 {td.cur_sell}/9"
    else:
        sell_txt = "— 当前无进行中的卖出结构"
    print(f"  卖出结构（高9方向）: {sell_txt}")

    # ---- 2. 最近低9 / 高9 ----
    print()
    print("=" * 72)
    print("【2. 最近完成的 9】")
    print("=" * 72)
    if last_buy9 is not None:
        bars_ago = n - 1 - last_buy9
        c9 = closes[last_buy9]
        chg_after = (price - c9) / c9 * 100 if c9 else None
        d9 = klines[last_buy9].date
        cd = td_countdown(closes, highs, lows, last_buy9, "buy")
        print(f"  最近序列低9: {d9} 完成（收盘 {_f(c9)}），距今 {bars_ago} 个交易日")
        print(f"    成9后涨跌: {_f(chg_after)}%（{'已反弹' if (chg_after or 0) > 0 else '仍在9点附近/继续下探'}）")
        print(f"    倒计时13(买): {cd['count']}/13 {'✅ 已完成' if cd['done'] else '⏳ 进行中'}（简化口径，仅供参考）")
    else:
        print("  最近序列低9: 无（近 {} 日内未出现买入结构 9）".format(n))

    if last_sell9 is not None:
        bars_ago = n - 1 - last_sell9
        c9 = closes[last_sell9]
        chg_after = (price - c9) / c9 * 100 if c9 else None
        d9 = klines[last_sell9].date
        cd = td_countdown(closes, highs, lows, last_sell9, "sell")
        print(f"  最近序列高9: {d9} 完成（收盘 {_f(c9)}），距今 {bars_ago} 个交易日")
        print(f"    成9后涨跌: {_f(chg_after)}%（{'已回落' if (chg_after or 0) < 0 else '仍在9点附近/继续上冲'}）")
        print(f"    倒计时13(卖): {cd['count']}/13 {'✅ 已完成' if cd['done'] else '⏳ 进行中'}（简化口径，仅供参考）")
    else:
        print("  最近序列高9: 无（近 {} 日内未出现卖出结构 9）".format(n))

    # ---- 3. 九转标记表（近 20 根）----
    print()
    print("=" * 72)
    print("【3. 九转标记（近 20 日，●=低9完成 ▲=高9完成）】")
    print("=" * 72)
    show = max(0, n - 20)
    print(f"  {'日期':<12}{'收盘':>9}{'低9计数':>9}{'高9计数':>9}  标记")
    print("  " + "-" * 48)
    for i in range(show, n):
        mark = ""
        if i in td.buy_nines:
            mark = "● 低9"
        if i in td.sell_nines:
            mark += ("  " if mark else "") + "▲ 高9"
        bc = td.buy_counts[i]
        sc = td.sell_counts[i]
        bc_txt = str(bc) if bc else "·"
        sc_txt = str(sc) if sc else "·"
        print(f"  {klines[i].date:<12}{closes[i]:>9.2f}{bc_txt:>9}{sc_txt:>9}  {mark}")

    # ---- 4. 参考关键位 ----
    print()
    print("=" * 72)
    print("【4. 参考关键位】")
    print("=" * 72)
    print(f"  MA5 {_f(ma5)}  MA10 {_f(ma10)}  MA20 {_f(ma20)}")
    print(f"  RSI(14) {_f(rsi, 0)}  |  技术支撑 {_f(sr.support)} / 压力 {_f(sr.resistance)}")
    if sr.swing_supports:
        print(f"  波段支撑: " + " / ".join(_f(x) for x in sr.swing_supports[:3]))
    if sr.swing_resistances:
        print(f"  波段压力: " + " / ".join(_f(x) for x in sr.swing_resistances[:3]))

    print()
    print("  说明: 低9/高9 是逆势衰竭提示，非独立买卖信号，须叠加支撑/缩量/企稳/趋势确认；")
    print("        单边急跌中低9可反复失效，倒计时13 为简化口径仅供参考。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
