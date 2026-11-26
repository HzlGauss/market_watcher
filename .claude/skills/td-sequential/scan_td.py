#!/usr/bin/env python3
"""序列九转（TD Sequential）批量扫描：找「序列低9（潜在见底）」或「序列高9（潜在见顶）」候选。

默认扫「序列低9」= 近期完成买入结构 9 或 临门一脚（计数 7/8）的标的，供左侧埋伏/抄底参考；
加 ``--sell`` 扫「序列高9」= 近期完成卖出结构 9 的标的，作减仓/回避的顶部风险提示。

ETF 与个股通用：指标只吃收盘价序列，个股走本地 market.duckdb、ETF 自动走 etf_kline.duckdb。

用法:
    py .claude/skills/td-sequential/scan_td.py <板块/行业|持仓|白名单/CSV|代码列表> [输出数量] [--sell]

参数:
    板块/行业  板块或行业名（创业板/科创板/沪深300/半导体/化工...），走 app.board_pool
    持仓        读 holdings.csv 全部标的（含 ETF）
    白名单/CSV  白马蓝筹/蓝筹白马/白名单 → data/bluechip_whitelist.csv，或 .csv 路径
    代码列表    逗号分隔的 6 位代码（如 600036,300750,159915）
    输出数量     候选数量上限（可选，默认 20）
    --sell      扫高9（顶部风险）而非低9（底部机会，默认）

数据源: 本地 duckdb 日K（前复权，缺该标的才回退新浪），纯技术维度，不依赖 MX_APIKEY。
低9/高9 是逆势衰竭提示，非独立买卖信号，须叠加支撑/缩量/企稳确认。
"""
import logging
import os
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
os.environ.setdefault("TQDM_DISABLE", "1")

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

logging.disable(logging.WARNING)
try:
    from app.utils import load_env
    load_env(_ROOT)
except Exception:
    pass

from app.helpers import _detect_market
from app.technical import td_sequential, td_countdown
from app.kline_local import fetch_daily_local_first

RECENT_MAX = 10      # 9 点距今 ≤10 个交易日才算「近期」
APPROACH = (7, 8)    # 计数 7/8 = 临门一脚


def _f(x, nd=2) -> str:
    return f"{x:.{nd}f}" if x is not None else "  --"


# ---------------------------------------------------------------- 候选池

def _pool_from_holdings() -> dict:
    """读 holdings.csv → {code: {name, source}}（含 ETF）。"""
    import csv
    path = _ROOT / "holdings.csv"
    pool = {}
    if not path.exists():
        return pool
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                code = str(row.get("code", "")).strip().zfill(6)
                if code and code != "000000":
                    pool[code] = {"name": row.get("name", "").strip(), "source": "持仓"}
    except Exception:
        return {}
    return pool


def _pool_from_codes(codes: str) -> dict:
    """逗号分隔代码列表 → {code: {name, source}}。"""
    pool = {}
    for c in codes.split(","):
        code = c.strip()
        if not code:
            continue
        code = "".join(ch for ch in code if ch.isdigit()).zfill(6)
        if code and code != "000000":
            pool[code] = {"name": "", "source": "自选"}
    return pool


def _resolve_pool(query: str) -> dict:
    q = query.strip()
    if q == "持仓":
        return _pool_from_holdings()
    if "," in q and all("".join(ch for ch in x if ch.isdigit()).isdigit() for x in q.split(",") if x.strip()):
        return _pool_from_codes(q)
    from app.board_pool import resolve_board_pool
    return resolve_board_pool(q)


# ---------------------------------------------------------------- 检测 + 打分

def _score_td(code: str, stock: dict, klines, mode: str) -> dict | None:
    """对单标的做九转检测（mode: 'buy'=低9 / 'sell'=高9），返回候选 dict 或 None。"""
    n = len(klines)
    if n < 30:
        return None
    closes = [k.close for k in klines]
    if any(c is None for c in closes[-30:]):
        return None
    price = closes[-1]
    if price is None or price <= 0:
        return None

    td = td_sequential(closes)
    nines = td.buy_nines if mode == "buy" else td.sell_nines
    cur = td.cur_buy if mode == "buy" else td.cur_sell

    # 最近的 9（≤10 个交易日）
    recent9 = None
    for idx in reversed(nines):
        if n - 1 - idx <= RECENT_MAX:
            recent9 = idx
            break

    if recent9 is None and cur < APPROACH[0]:
        return None  # 无近期 9、也非临门一脚

    if recent9 is not None:
        bars_ago = n - 1 - recent9
        c9 = closes[recent9]
        chg_after = (price - c9) / c9 * 100  # 成9后涨跌%

        # 新鲜度（9点距今交易日）
        if bars_ago == 0:
            rec = 35
        elif bars_ago == 1:
            rec = 30
        elif bars_ago <= 3:
            rec = 24
        elif bars_ago <= 6:
            rec = 16
        else:
            rec = 10

        if mode == "buy":
            # 未兑现度：低9 越贴9收盘越值；跌穿太深=9没守住仍在崩；涨太多=已反弹兑现
            if -2 <= chg_after <= 3:
                dist = 35
            elif -5 <= chg_after < -2 or 3 < chg_after <= 8:
                dist = 25
            elif -10 <= chg_after < -5 or 8 < chg_after <= 15:
                dist = 12
            else:
                dist = 8
            cd = td_countdown(closes, [k.high for k in klines], [k.low for k in klines], recent9, "buy")
            signal = "低9已现"
        else:
            # 未兑现度：高9 越未回落越值得警惕（顶部风险未释放）；已深跌=风险已释放
            if chg_after >= -3:
                dist = 35
            elif chg_after >= -8:
                dist = 25
            elif chg_after >= -15:
                dist = 12
            else:
                dist = 8
            cd = td_countdown(closes, [k.high for k in klines], [k.low for k in klines], recent9, "sell")
            signal = "高9已现"

        score = rec + dist
        if cur >= 9:
            score += 8   # 9 仍在延伸（最新 bar 仍满足该结构）
        if cd["done"]:
            score += 7   # 倒计时13 完成 = 二次确认
    else:
        # 临门一脚：计数 7/8，尚未成9
        if mode == "buy":
            score = 30 + (10 if cur == 8 else 5)
            # 回撤深度加分（跌得越深越接近衰竭）
            hi = max(closes[-20:])
            if hi > 0:
                dd = (hi - price) / hi * 100
                score += min(15, dd / 2)
            signal = f"低9临门({cur}/9)"
        else:
            score = 30 + (10 if cur == 8 else 5)
            lo = min(closes[-20:])
            if lo > 0:
                rise = (price - lo) / lo * 100
                score += min(15, rise / 2)
            signal = f"高9临门({cur}/9)"

    return {
        "code": code,
        "name": stock.get("name", ""),
        "source": stock.get("source", ""),
        "price": price,
        "signal": signal,
        "cur": cur,
        "bars_ago": (n - 1 - recent9) if recent9 is not None else None,
        "chg_after": (price - closes[recent9]) / closes[recent9] * 100 if recent9 is not None else None,
        "score": int(round(min(score, 100))),
    }


def _verdict(score: int) -> str:
    if score >= 70:
        return "✅ 强"
    if score >= 55:
        return "⚠️ 中"
    return "🔸 弱"


# ---------------------------------------------------------------- 主流程

def _parse_args(argv):
    if not argv[1:]:
        return None, 20, False
    query = argv[1].strip()
    top = 20
    sell = False
    for a in argv[2:]:
        a = a.strip()
        if a.isdigit():
            top = max(5, min(int(a), 50))
        elif a in ("--sell", "-s", "高9", "高九"):
            sell = True
    return query, top, sell


def main():
    query, top, sell = _parse_args(sys.argv)
    if not query:
        print(__doc__)
        return 2

    mode = "sell" if sell else "buy"
    label = "序列高9（潜在见顶/减仓回避）" if sell else "序列低9（潜在见底/左侧埋伏）"

    pool = _resolve_pool(query)
    if not pool:
        print(f"❌ 无法解析「{query}」的候选池")
        print("   支持: 持仓 / 板块(创业板/科创板/沪深300/半导体...) / 白马蓝筹 / CSV路径 / 逗号分隔代码列表")
        return 1

    print("=" * 72)
    print(f"九转扫描（{label}）  候选池 {len(pool)} 只")
    print("=" * 72)
    print(f"  逐股检测中（{len(pool)} 只，约需 1~4 分钟）...")

    results = []
    done = 0
    for code, stock in pool.items():
        try:
            market = _detect_market(code)
            klines = fetch_daily_local_first(code, market, days=250)
            if not klines or len(klines) < 30:
                continue
            r = _score_td(code, stock, klines, mode)
            if r is not None:
                results.append(r)
        except Exception:
            pass
        done += 1
        if done % 50 == 0:
            print(f"    已检测 {done}/{len(pool)} ...", file=sys.stderr)

    if not results:
        msg = ("当前候选池无近期「高9」标的（上涨结构未到衰竭，或已回落到位）" if sell
               else "当前候选池无近期「低9」或临门标的（下跌结构未到衰竭，或 9 点已反弹兑现）")
        print(f"\n❌ {msg}")
        return 0

    results.sort(key=lambda x: -x["score"])

    print()
    print("=" * 72)
    print(f"{label} 候选（按信号分降序，共 {len(results)} 只，显示前 {min(top, len(results))}）")
    print("=" * 72)
    header = (f"  {'代码':<8}{'名称':<10}{'来源':<8} {'现价':>8} {'信号':<14}"
              f"{'计数':>4} {'9点日前':>7} {'成9后%':>7} {'分':>4}  分级")
    print(header)
    print("  " + "-" * 100)
    for r in results[:top]:
        ba = f"{r['bars_ago']}" if r["bars_ago"] is not None else "--"
        print(f"  {r['code']:<8}{r['name']:<10}{r['source']:<8} {r['price']:>8.2f} {r['signal']:<14}"
              f"{r['cur']:>4} {ba:>7} {_f(r['chg_after']):>7} {r['score']:>4}  {_verdict(r['score'])}")

    print()
    print("  说明:")
    if sell:
        print("    - 高9 = 连续9根「收盘>4根前收盘」的上涨衰竭提示，作减仓/回避参考")
        print("    - 成9后% 为负 = 已开始回落；仍为正 = 顶部风险未释放")
    else:
        print("    - 低9 = 连续9根「收盘<4根前收盘」的下跌衰竭提示，作左侧埋伏参考")
        print("    - 成9后% 为正 = 已反弹兑现；仍为负 = 9点附近/继续下探")
    print("    - 当前计数 = 最新一根的运行计数（7/8=临门一脚，9=已到9/仍在延伸）")
    print("    - 9点日前 = 最近一次结构9距今交易日数（≤10 才算近期）")
    print("    - 分级：✅强(≥70) / ⚠️中(55~69) / 🔸弱(<55)，仅供初筛")
    print("    - 低9/高9 非独立信号，须叠加支撑/缩量/企稳/趋势确认，单只运行 analyze_td.py 细看")
    return 0


if __name__ == "__main__":
    sys.exit(main())
