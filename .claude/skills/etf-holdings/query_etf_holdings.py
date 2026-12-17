#!/usr/bin/env python3
"""持仓 ETF 全景表 —— 折溢价 + 估值分位 + 五档资金流 + 净申赎 + 近N日趋势。

读 holdings.csv 里的场内 ETF，逐只汇总成一张全景表：

- 折溢价：同花顺官方单位净值 vs 本地收盘价（同日精确，免费）。带 * = 本地收盘日≠净值日，
  仅作滞后参考（QDII 等净值 T-1/T-2）。
- 估值分位：跟踪指数「3年市盈率」历史分位（0~100，越低越便宜），走妙想（唯一可行源）。
- 五档资金流：妙想「超大单/大单/中单/小单净流入」，主力=超大单+大单合成；单位亿元。
- 净申赎：本地 data/etf_share.duckdb 官方份额差的最近一个交易日（单位亿份，+申购/-赎回）。
- 近N日趋势：近 N 个交易日主力净流入合计（亿元）+ 连续净申购/赎回天数。

数据源分工（见 tools/etf_premium.py 头注释）。妙想逐只串行较慢（~1 分钟/18 只）。

用法:
    py .claude/skills/etf-holdings/query_etf_holdings.py [趋势天数]
    py .claude/skills/etf-holdings/query_etf_holdings.py 5     # 近5日趋势（默认）
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 复用 tools/etf_premium.py 的净值/折溢价/估值分位/五档资金流组件，避免重复维护映射
def _load_premium_tool():
    p = _ROOT / "tools" / "etf_premium.py"
    spec = importlib.util.spec_from_file_location("_etf_premium_tool", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


_ep = _load_premium_tool()
_TIERS = _ep._TIERS
_norm_date = _ep._norm_date
_parse_amt = _ep._parse_amt
_pad = _ep._pad


def _flow_series(mx, code: str, name: str, days: int = 6) -> list[dict]:
    """近 days 日五档资金流 → 按日期倒序的 [{date,main,super,large,medium,small}]（元）。

    直接复用 tools/etf_premium.py 的 `_flow_series`（**盘后缓存优先** + 按 code 过滤表），
    与主菜单 E 共用同一份缓存与逻辑。
    """
    return _ep._flow_series(mx, code, name, days=days) or []


def _share_summary(code: str, days: int = 12) -> dict:
    """本地份额口径净申赎：{latest_delta, latest_date, streak, streak_dir, win_sum}。

    latest_delta：最近一个交易日净申赎（份，+申购/-赎回）；
    streak：从最新往前连续同向（申购或赎回）天数；streak_dir：+1 申购 / -1 赎回 / 0 无；
    win_sum：近 days 日净申赎合计（份）。
    """
    try:
        from app import etf_share_local as share
        ns = share.net_subscribe(code, days=days)
    except Exception:
        return {}
    if not ns:
        return {}
    deltas = [(d, delta) for d, _prev, _sh, delta in ns if delta is not None]
    if not deltas:
        return {}
    latest_date, latest_delta = deltas[-1]
    win_sum = sum(d for _, d in deltas)
    streak = 0
    streak_dir = 0
    for _d, delta in reversed(deltas):
        if delta > 0:
            if streak_dir == -1:
                break
            streak_dir = 1
            streak += 1
        elif delta < 0:
            if streak_dir == 1:
                break
            streak_dir = -1
            streak += 1
        else:
            break
    return {
        "latest_delta": latest_delta,
        "latest_date": latest_date,
        "streak": streak,
        "streak_dir": streak_dir,
        "win_sum": win_sum,
    }


def main() -> int:
    trend_days = 5
    if len(sys.argv) > 1:
        try:
            trend_days = max(2, min(10, int(sys.argv[1])))
        except ValueError:
            trend_days = 5

    print("=" * 118)
    print(f"持仓 ETF 全景（折溢价 + 估值分位 + 五档资金流 + 净申赎 + 近{trend_days}日趋势）")
    print("=" * 118)

    etfs = _ep._read_holdings_etfs()
    if not etfs:
        print("❌ holdings.csv 未找到 ETF")
        return 1

    nav_map = _ep._load_ths_nav()

    mx = None
    try:
        from app.config import Config
        from app.miaoxiang import MXClient
        cfg = Config(_ROOT / "watchlist_config.json")
        if cfg.mx_apikeys:
            mx = MXClient(cfg.mx_apikeys)
    except Exception:
        mx = None
    helpers = _ep._load_screen_helpers() if mx is not None else None

    flows: dict = {}
    vals: dict = {}
    if mx is not None:
        import time
        print(f"  妙想：查 {len(etfs)} 只 ETF 的五档资金流 + 跟踪指数估值分位（串行较慢，请稍候）...\n")
        for e in etfs:
            series = []
            for _ in range(3):
                series = _flow_series(mx, e["code"], e["name"], days=trend_days + 1)
                if series:
                    break
                time.sleep(0.7)
            flows[e["code"]] = series
            vals[e["code"]] = _ep._valuation_pct(mx, helpers, e["code"], e["name"])
            time.sleep(0.3)

    # 表头
    hdr = (
        f"  {_pad('代码', 7)}{_pad('名称', 16)}"
        f"{_pad('折溢价', 8, True)}{_pad('估值', 7, True)}  "
        f"{_pad('主力', 7, True)}{_pad('超大', 7, True)}{_pad('大', 7, True)}"
        f"{_pad('中', 7, True)}{_pad('小', 7, True)}  "
        f"{_pad('净申赎', 9, True)}{_pad('连续', 6, True)}  "
        f"{_pad(f'{trend_days}日主力', 9, True)}  {_pad('资金流日', 9)}  {_pad('今日分时路径', 26)}"
    )
    print(hdr)
    print("  " + "-" * 140)

    def _yi(v):
        return f"{v / 1e8:+.2f}" if v is not None else "  --"

    def _share_yi(v):
        return f"{v / 1e8:+.3f}" if v is not None else "  --"

    for e in etfs:
        code, name = e["code"], e["name"]
        cdate, close = _ep._local_close(code, e["market"])
        nav_info = nav_map.get(code)
        nav = nav_info["nav"] if nav_info else None
        nav_date = nav_info["date"] if nav_info else ""
        prem = _ep._premium_pct(close, nav)
        stale = cdate and nav_date and cdate.replace("-", "") != nav_date

        prem_s = f"{prem:+.2f}%" if prem is not None else "  --"
        if stale:
            prem_s = prem_s + "*"
        val = vals.get(code)
        val_s = f"{val:.1f}" if val is not None else "  --"

        series = flows.get(code) or []
        latest = series[0] if series else {}
        flow_date = latest.get("date") or "  --"
        cells = "".join(
            _pad(_yi(latest.get(k)), 7, True) for k in ("main", "super", "large", "medium", "small")
        )
        # 近 N 日主力合计
        mains = [r.get("main") for r in series[:trend_days] if r.get("main") is not None]
        nday_main = sum(mains) if mains else None
        nday_s = f"{nday_main / 1e8:+.2f}" if nday_main is not None else "  --"

        # 净申赎 + 连续天数
        ss = _share_summary(code)
        share_s = _share_yi(ss.get("latest_delta"))
        streak = ss.get("streak", 0)
        sdir = ss.get("streak_dir", 0)
        if streak and sdir:
            streak_s = f"{'申' if sdir > 0 else '赎'}{streak}"
        else:
            streak_s = "  --"

        print(
            f"  {_pad(code, 7)}{_pad(name[:7], 16)}"
            f"{_pad(prem_s, 8, True)}{_pad(val_s, 7, True)}  "
            f"{cells}  "
            f"{_pad(share_s, 9, True)}{_pad(streak_s, 6, True)}  "
            f"{_pad(nday_s, 9, True)}  {_pad(flow_date, 9)}  {_pad(_ep._flow_path_tag(code), 26)}"
        )

    print("  " + "-" * 140)
    print("  折溢价=本地收盘价 vs 同花顺官方单位净值（同日精确；* = 收盘日≠净值日，滞后参考）")
    print("  估值=跟踪指数「3年市盈率」历史分位（0~100，越低越便宜；-- = 指数未识别或未配 MX_APIKEY）")
    print("  五档/近N日主力=妙想五档净流入（亿元，+流入/-流出，主力=超大+大）；日为资金流所属交易日")
    print("  净申赎=本地交易所官方份额差（亿份，+申购/-赎回，最近一个交易日）；连续=自最新起连续同向天数（申/赎N）")
    print("  今日分时路径=本地 1 分钟资金流（尾盘净变化/峰回吐/谷回补/翻向；带「不完整」= 当日分钟档未覆盖到尾盘，仅参考）")
    if mx is None:
        print("  ⚠️ 未配置 MX_APIKEY：估值分位/五档资金流/趋势未查，仅显示折溢价与申赎")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
