#!/usr/bin/env python3
"""查询当前做T信号快照（state/t0_signals.json）。

读取 T0MonitorThread 每轮扫描后覆盖写的最新信号快照，输出：
  - 无参数：列出当前所有做T信号（买/卖，含挂单价 + 支撑/压力）
  - <代码>：查单个标的的完整信号详情（买/卖挂单价 + 支撑压力 + RR + 触发时间）

数据源: state/t0_signals.json（由 app/t0_monitor.py 的 _write_snapshot 覆盖写）。
注意: 快照是「最新信号缓存」，信号超过 10 分钟未更新会被清理（age_sec 越大越旧）。
"""
import json
import re
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

_ROOT = Path(__file__).resolve().parents[3]
SNAPSHOT = _ROOT / "state" / "t0_signals.json"

sys.path.insert(0, str(_ROOT))
try:
    from app.t0_factors import AXIS_TOTAL, axes_label
except Exception:  # 旧快照/独立运行兜底
    AXIS_TOTAL = 7

    def axes_label(_axes):
        return "—"

_TYPE_LABEL = {"buy": "买入", "sell": "卖出", "none": "无"}
_BB_SHORT = {"触及上轨": "上轨", "触及下轨": "下轨", "偏强": "偏强", "偏弱": "偏弱", "中性": "中"}


def _load():
    if not SNAPSHOT.exists():
        return None
    try:
        with open(SNAPSHOT, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _fmt(v, nd=3):
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return "--"


def _prob_of(s):
    """条件满足度 %：优先结构化字段，旧快照从 reason 的「(N%满足条件)」兜底解析。"""
    p = s.get("prob")
    if p is not None:
        return int(p)
    m = re.search(r"\((\d+)%满足条件\)", str(s.get("reason", "")))
    return int(m.group(1)) if m else None


def _res_of(s):
    """独立维度共振数 / 总维度（旧快照无此字段返回 None）。"""
    n = s.get("resonance_count")
    return None if n is None else int(n)


def _vol_badge(s):
    """分时量价背离徽标：放量滞涨N根 / 放量止跌N根，无则 —。"""
    stag = s.get("vol_stagflation_count", 0) or 0
    absn = s.get("vol_absorption_count", 0) or 0
    parts = []
    if stag:
        parts.append(f"滞{stag}")
    if absn:
        parts.append(f"止{absn}")
    return " ".join(parts) if parts else "—"


def _show_one(snap, code):
    sig = snap.get("signals", {}).get(code)
    if not sig:
        hits = [c for c, s in snap.get("signals", {}).items()
                if code in c or code in str(s.get("name", ""))]
        if len(hits) == 1:
            sig = snap["signals"][hits[0]]
            code = hits[0]
        elif len(hits) > 1:
            print(f"匹配到多个代码: {', '.join(sorted(hits))}，请指定完整代码")
            return
        else:
            print(f"快照中无 {code} 的做T信号（可能尚未触发，或信号已过期被清理）")
            return

    t = _TYPE_LABEL.get(sig.get("signal_type"), sig.get("signal_type"))
    age = sig.get("age_sec", 0)
    print(f"\n  {t}信号  {sig.get('name')}({code})  "
          f"[快照更新于 {snap.get('updated_at', '')}，信号 {age} 秒前]")
    print(f"    现价:           {_fmt(sig.get('price'))}")
    print(f"    建议买入挂单:   {_fmt(sig.get('buy_price'))}")
    print(f"    建议卖出挂单:   {_fmt(sig.get('sell_price'))}")
    print(f"    支撑: {_fmt(sig.get('support'))}    压力: {_fmt(sig.get('resistance'))}")
    # 布林带（5分钟K线 period=20）
    bb_upper, bb_middle, bb_lower = sig.get("bb_upper"), sig.get("bb_middle"), sig.get("bb_lower")
    if bb_upper or bb_middle or bb_lower:
        print(f"    布林带: 上轨 {_fmt(bb_upper)} / 中轨 {_fmt(bb_middle)} / 下轨 {_fmt(bb_lower)}")
        bw = sig.get("bb_width")
        bs = sig.get("bb_signal")
        extra = []
        if bw is not None:
            extra.append(f"带宽 {bw:.1f}%")
        if bs:
            extra.append(f"位置 {bs}")
        if sig.get("bb_squeeze"):
            extra.append(f"挤压({sig.get('bb_squeeze_note') or '变盘临近'})")
        if extra:
            print(f"               {' / '.join(extra)}")
    rr = sig.get("risk_reward", 0)
    print(f"    盈亏比 RR:      {rr:.1f}x" if rr else "    盈亏比 RR:      --")
    prob = _prob_of(sig)
    if prob is not None:
        print(f"    条件满足度:     {prob}%（满足条件数/总条件数，非胜率）")
    res = _res_of(sig)
    if res is not None:
        print(f"    多重共振:       {res}/{AXIS_TOTAL} 维 [{axes_label(sig.get('resonance_axes'))}]")
    td = sig.get("trend_direction")
    if td is not None:
        td_map = {1: "多", -1: "空", 0: "缠绕/数据不足"}
        print(f"    15min趋势:      {td_map.get(td, td)}"
              + (f"    5min均线: {sig.get('ma_align')}" if sig.get("ma_align") else ""))
    if sig.get("conflict"):
        print("    ⚠️ 多空分歧：买卖条件接近，方向确定性打折")
    reason = sig.get("reason", "")
    if reason:
        print(f"    触发条件: {reason}")
    stag_n = sig.get("vol_stagflation_count", 0) or 0
    abs_n = sig.get("vol_absorption_count", 0) or 0
    if stag_n or abs_n:
        parts = []
        if stag_n:
            parts.append(f"放量滞涨{stag_n}根")
        if abs_n:
            parts.append(f"放量止跌{abs_n}根")
        print(f"    分时量价: {'；'.join(parts)}")
    print()


def _show_all(snap):
    signals = snap.get("signals", {})
    if not signals:
        print(f"当前无做T信号（快照更新于 {snap.get('updated_at', '')}，可能尚未触发）")
        return
    print(f"\n做T信号快照（更新于 {snap.get('updated_at', '')}，共 {len(signals)} 个）\n")
    print(f"  {'代码':<8}{'名称':<10}{'方向':<6}{'现价':>9}{'买挂单':>9}"
          f"{'卖挂单':>9}{'支撑':>9}{'压力':>9}{'上/下轨':>16}{'布林':>6}{'RR':>6}"
          f"{'满足':>7}{'共振':>8}{'量价背离':>9}{'龄(秒)':>7}")
    print("  " + "─" * 130)
    for code, s in sorted(signals.items(), key=lambda kv: -kv[1].get("age_sec", 0)):
        t = _TYPE_LABEL.get(s.get("signal_type"), s.get("signal_type"))
        rr = s.get("risk_reward", 0)
        rr_s = f"{rr:.1f}" if rr else "--"
        bb = _BB_SHORT.get(s.get("bb_signal"), "—")
        bb_up, bb_lo = s.get("bb_upper"), s.get("bb_lower")
        band = "--" if bb_up is None and bb_lo is None else f"{_fmt(bb_up)}/{_fmt(bb_lo)}"
        prob = _prob_of(s)
        prob_s = f"{prob}%" if prob is not None else "—"
        res = _res_of(s)
        res_s = f"{res}/{AXIS_TOTAL}" if res is not None else "—"
        print(f"  {code:<8}{str(s.get('name', ''))[:8]:<10}{t:<6}"
              f"{_fmt(s.get('price')):>9}{_fmt(s.get('buy_price')):>9}"
              f"{_fmt(s.get('sell_price')):>9}{_fmt(s.get('support')):>9}"
              f"{_fmt(s.get('resistance')):>9}{band:>16}{bb:>6}{rr_s:>6}"
              f"{prob_s:>7}{res_s:>8}{_vol_badge(s):>9}{s.get('age_sec', 0):>7}")
    print()


def main():
    snap = _load()
    if snap is None:
        print("未找到 state/t0_signals.json —— 做T监控线程可能尚未运行，或尚未触发任何信号。")
        print("启动监控（python __main__.py 选项 4，开启做T监控）后会自动生成。")
        return
    args = [a for a in sys.argv[1:] if a.strip()]
    if args:
        _show_one(snap, args[0].strip())
    else:
        _show_all(snap)


if __name__ == "__main__":
    main()
