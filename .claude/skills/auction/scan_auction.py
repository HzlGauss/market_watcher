#!/usr/bin/env python3
"""早盘竞价雷达：个股竞价强弱 + 全市场短线风向标（同花顺集合竞价）。

核心思路：
    1. 拉短线风向标基准（auction/short-term-benchmark）→ 全市场竞价情绪 tags（龙头/补涨/退潮…）
    2. 拉自选/持仓/指定板块的个股竞价快照（auction/snapshot, final）→ 竞价涨跌/量比/换手/未匹配量
    3. 按竞价涨跌幅降序排名，输出「高开强势 / 低开弱势」分层，供早盘 9:15–9:25 决策
    4. ETF 无竞价快照（同花顺 auction 接口仅 A 股），另走实时行情「开盘价 open vs 昨收」近似开盘强弱

本脚本只做「取数 + 排名」，竞价强弱 / 情绪周期的最终结论由 AI 依据 SKILL.md 框架生成。

用法:
    py .claude/skills/auction/scan_auction.py                       # 默认扫自选+持仓（A 股 + ETF）
    py .claude/skills/auction/scan_auction.py 半导体                 # 扫指定板块/行业成分股（A 股）
    py .claude/skills/auction/scan_auction.py 600519,000333,300750  # 扫指定代码列表
    py .claude/skills/auction/scan_auction.py 510300,588200         # 扫指定 ETF 代码列表

参数:
    目标   可选。默认=watchlist.csv+holdings.csv 里的 A 股 + ETF；也可给板块/行业名或逗号分隔代码
    数量   可选。输出候选数上限（默认 30）

数据源: 同花顺官方金融数据（HITHINK_FINANCE_API_KEY，无 key 直接报错）。不依赖 MX_APIKEY。
注意: 竞价快照只支持 .SH/.SZ/.BJ 的 A 股，指数/基金/ETF 不支持；非竞价时段返回未就绪/停牌。
      ETF 另走新浪+腾讯实时行情 open 近似开盘涨跌（9:25 前 open 为虚拟撮合价、9:25 后为定盘价）。
"""
import csv
import json
import os
import re
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

# 强制 UTF-8 输出，避免 Windows 控制台中文乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

# 定位项目根目录（skills/auction 上三级）
_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

import logging
logging.disable(logging.WARNING)

try:
    from app.utils import load_env
    load_env(_ROOT)
except Exception:
    pass


def _num(v):
    if v is None or v == "" or v == "-":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pct(v, signed=True):
    if v is None:
        return "   --"
    sign = "+" if v >= 0 else "-"
    return f"{sign}{abs(v):.2f}%" if signed else f"{v:.2f}%"


def _short(s, n=9):
    s = str(s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def _is_ashare(code: str) -> bool:
    """竞价快照只支持 A 股（.SH/.SZ/.BJ），排除 ETF/LOF/基金/B 股/港股。"""
    try:
        from app.helpers import is_a_share_stock
        return bool(is_a_share_stock(code))
    except Exception:
        c = str(code).strip()
        return len(c) == 6 and c.startswith(("60", "68", "00", "30"))


_ETF_PREFIXES = ("51", "56", "58", "15", "16", "18")


def _is_etf(code: str) -> bool:
    """场内 ETF/LOF 号段（竞价快照不支持，另走实时行情 open 近似）。"""
    c = str(code).strip()
    return len(c) == 6 and c.startswith(_ETF_PREFIXES)


def _read_csv_codes(filename: str) -> list[tuple[str, str]]:
    """读 CSV 的 name/code 列，返回 [(code, name)]（仅 A 股）。"""
    path = _ROOT / filename
    if not path.exists():
        return []
    out = []
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                code = str(row.get("code", "")).strip().zfill(6)
                name = str(row.get("name", "")).strip()
                if len(code) == 6 and _is_ashare(code):
                    out.append((code, name))
    except Exception:
        pass
    return out


def _default_targets() -> list[tuple[str, str]]:
    """默认目标 = holdings.csv + watchlist.csv 里的 A 股（去重，持仓优先）。"""
    seen = {}
    for code, name in _read_csv_codes("holdings.csv") + _read_csv_codes("watchlist.csv"):
        seen.setdefault(code, name)
    return list(seen.items())


def _resolve_targets(arg: str) -> list[tuple[str, str]]:
    """解析命令行目标：代码列表 / 板块行业 / 空=默认自选。"""
    if not arg:
        return _default_targets()
    # 逗号分隔代码列表（或单个 6 位代码）
    if all(re.fullmatch(r"\d{6}", t.strip()) for t in arg.split(",")):
        return [(t.strip().zfill(6), "") for t in arg.split(",") if _is_ashare(t.strip())]
    # 板块/行业名 → 成分股池
    try:
        from app.board_pool import resolve_board_pool
        pool = resolve_board_pool(arg)
        return [(code, info.get("name", "")) for code, info in pool.items() if _is_ashare(code)]
    except Exception:
        return []


def _read_csv_etf_codes(filename: str) -> list[tuple[str, str]]:
    """读 CSV 的 name/code 列，返回 [(code, name)]（仅场内 ETF/LOF）。"""
    path = _ROOT / filename
    if not path.exists():
        return []
    out = []
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                code = str(row.get("code", "")).strip().zfill(6)
                name = str(row.get("name", "")).strip()
                if _is_etf(code):
                    out.append((code, name))
    except Exception:
        pass
    return out


def _default_etf_targets() -> list[tuple[str, str]]:
    """默认 ETF 目标 = holdings.csv + watchlist.csv 里的 ETF/LOF（去重，持仓优先）。"""
    seen = {}
    for code, name in _read_csv_etf_codes("holdings.csv") + _read_csv_etf_codes("watchlist.csv"):
        seen.setdefault(code, name)
    return list(seen.items())


def _resolve_etf_targets(arg: str) -> list[tuple[str, str]]:
    """解析 ETF 目标：代码列表（含 ETF 号段）或空=默认自选。板块/行业名不产出 ETF。"""
    if not arg:
        return _default_etf_targets()
    if all(re.fullmatch(r"\d{6}", t.strip()) for t in arg.split(",")):
        return [(t.strip().zfill(6), "") for t in arg.split(",") if _is_etf(t.strip())]
    return []


def _print_benchmark():
    """【1. 短线风向标】全市场竞价基准（tags 保留服务端标签，不自行推导）。"""
    print()
    print("=" * 76)
    print("【1. 短线风向标 · 全市场竞价基准】")
    print("=" * 76)
    try:
        from app import hithink
        items = hithink.fetch_auction_benchmark()
    except Exception:
        items = []
    if not items:
        print("  ⚠️ 无短线风向标数据（无 key / 接口不可达 / 非交易日）")
        return
    header = f"  {'名称':<12}{'竞价涨跌':>10}{'标签':<32}"
    print(header)
    print("  " + "-" * 72)
    for it in items:
        name = _short(it.get("name") or it.get("ticker") or "", 11)
        pct = _pct(_num(it.get("auction_pct")))
        tags = " / ".join(str(t) for t in (it.get("tags") or []))
        print(f"  {name:<12}{pct:>10}  {_short(tags, 30):<32}")


def _print_snapshot(targets: list[tuple[str, str]], limit: int):
    """【2. 个股竞价强弱】按竞价涨跌幅降序排名。"""
    print()
    print("=" * 76)
    print("【2. 个股竞价强弱排名（按竞价涨跌幅降序）】")
    print("=" * 76)
    codes = [c for c, _ in targets][:100]  # 竞价快照上限 100 只
    if not codes:
        print("  ⚠️ 无有效 A 股目标（自选/持仓里没有 A 股，或板块无成分）")
        return []
    try:
        from app import hithink
        meta = hithink.fetch_auction_snapshot_meta(codes, "final")
    except Exception:
        meta = {}
    items = list(meta.get("item") or []) if meta else []
    status = meta.get("data_status") or ""
    phase = meta.get("auction_phase") or ""
    if status:
        print(f"  数据状态: {status}" + (f" / 竞价阶段: {phase}" if phase else ""))
    if not items:
        print("  ⚠️ 无竞价快照数据（非竞价时段 / 停牌 / 未就绪；status 见上）")
        return []

    # name 兜底：用目标列表里的名称补
    name_map = {c: n for c, n in targets}
    rows = []
    for it in items:
        ticker = str(it.get("ticker") or "").zfill(6)
        rows.append({
            "code": ticker,
            "name": str(it.get("name") or "") or name_map.get(ticker, ""),
            "price": _num(it.get("auction_price")),
            "pct": _num(it.get("auction_pct")),
            "vol_ratio": _num(it.get("auction_volume_ratio")),
            "turnover": _num(it.get("auction_turnover_pct")),
            "yday_ratio": _num(it.get("auction_yesterday_ratio_pct")),
            "unmatched": _num(it.get("auction_unmatched")),
        })
    rows.sort(key=lambda x: -(x["pct"] if x["pct"] is not None else -1e9))

    header = (f"  {'代码':<8}{'名称':<10}{'竞价价':>8}{'竞价涨跌':>10}"
              f"{'量比':>7}{'竞价换手':>9}{'昨量比':>9}{'未匹配':>9}")
    print(header)
    print("  " + "-" * 72)
    for r in rows[:limit]:
        price = f"{r['price']:.2f}" if r["price"] is not None else "     --"
        vr = f"{r['vol_ratio']:.2f}" if r["vol_ratio"] is not None else "    --"
        tr = _pct(r["turnover"], signed=False)
        yr = _pct(r["yday_ratio"], signed=False)
        um = f"{r['unmatched']:.0f}" if r["unmatched"] is not None else "      --"
        print(f"  {r['code']:<8}{_short(r['name']):<10}{price:>8}{_pct(r['pct']):>10}"
              f"{vr:>7}{tr:>9}{yr:>9}{um:>9}")

    if len(rows) > limit:
        print(f"  ... 省略 {len(rows) - limit} 只 ...")
    # 高开/低开分层统计
    high = sum(1 for r in rows if r["pct"] is not None and r["pct"] > 3)
    low = sum(1 for r in rows if r["pct"] is not None and r["pct"] < -3)
    print(f"  汇总: 竞价 >+3% 强势高开 {high} 只 / <-3% 弱势低开 {low} 只 / 共 {len(rows)} 只")
    return rows


def _fetch_etf_quotes(targets: list[tuple[str, str]]) -> list[dict]:
    """拉 ETF 实时行情（新浪+腾讯量比换手），算开盘涨跌 = (open - prev_close)/prev_close。

    ETF 无竞价快照，开盘价 open 即集合竞价定出的开盘价（9:25 前为虚拟撮合价）。
    返回 [{"code","name","open","open_pct","price","pct","vol_ratio","turnover"}]，按开盘涨跌降序。
    """
    if not targets:
        return []
    try:
        from app.data_fetcher import fetch_quotes
        from app.helpers import _detect_market
        from app.models import WatchItem
        items = [WatchItem(name=name, code=code, market=_detect_market(code), type="ETF")
                 for code, name in targets]
        quotes = fetch_quotes(items)
    except Exception:
        return []
    rows = []
    for q in quotes:
        if q.open is None or q.pre_close is None or q.pre_close == 0:
            continue
        open_pct = (q.open - q.pre_close) / q.pre_close * 100
        rows.append({
            "code": q.code,
            "name": q.name,
            "open": q.open,
            "open_pct": open_pct,
            "price": q.price,
            "pct": q.change_pct,
            "vol_ratio": q.volume_ratio,
            "turnover": q.turnover_rate,
        })
    rows.sort(key=lambda x: -(x["open_pct"] if x["open_pct"] is not None else -1e9))
    return rows


def _print_etf_open(targets: list[tuple[str, str]], limit: int) -> list[dict]:
    """【5. ETF 开盘强弱】ETF 无竞价快照，用实时行情 open vs 昨收近似开盘涨跌。"""
    print()
    print("=" * 76)
    print("【5. ETF 开盘强弱（开盘价定盘 · 无竞价快照，open vs 昨收近似）】")
    print("=" * 76)
    rows = _fetch_etf_quotes(targets)
    if not rows:
        print("  ⚠️ 无 ETF 目标或行情未就绪（9:25 前 open 为虚拟撮合价，9:25 后为定盘价）")
        return rows

    header = (f"  {'代码':<8}{'名称':<10}{'开盘价':>8}{'开盘涨跌':>9}"
              f"{'现价':>8}{'涨跌幅':>8}{'量比':>7}{'换手':>7}")
    print(header)
    print("  " + "-" * 72)
    for r in rows[:limit]:
        op = f"{r['open']:.3f}" if r["open"] is not None else "     --"
        pr = f"{r['price']:.3f}" if r["price"] is not None else "     --"
        vr = f"{r['vol_ratio']:.2f}" if r["vol_ratio"] is not None else "    --"
        tr = _pct(r["turnover"], signed=False)
        print(f"  {r['code']:<8}{_short(r['name']):<10}{op:>8}{_pct(r['open_pct']):>9}"
              f"{pr:>8}{_pct(r['pct']):>8}{vr:>7}{tr:>7}")

    if len(rows) > limit:
        print(f"  ... 省略 {len(rows) - limit} 只 ...")
    high = sum(1 for r in rows if r["open_pct"] is not None and r["open_pct"] > 0.5)
    low = sum(1 for r in rows if r["open_pct"] is not None and r["open_pct"] < -0.5)
    print(f"  汇总: 开盘 >+0.5% 高开 {high} 只 / <-0.5% 低开 {low} 只 / 共 {len(rows)} 只")
    return rows


def _fmt_yuan(x) -> str:
    """金额（元）→ 带符号 亿/万/元。"""
    if x is None:
        return "     --"
    sign = "+" if x >= 0 else "-"
    a = abs(x)
    if a >= 1e8:
        return f"{sign}{a / 1e8:.2f}亿"
    if a >= 1e4:
        return f"{sign}{a / 1e4:.0f}万"
    return f"{sign}{a:.0f}元"


def _fmt_shares(x) -> str:
    """份额（份）→ 带符号 亿份/万份/份。"""
    if x is None:
        return "     --"
    sign = "+" if x >= 0 else "-"
    a = abs(x)
    if a >= 1e8:
        return f"{sign}{a / 1e8:.2f}亿份"
    if a >= 1e4:
        return f"{sign}{a / 1e4:.0f}万份"
    return f"{sign}{a:.0f}份"


def _local_flow_last(code: str, day: str | None = None) -> dict | None:
    """本地「上一交易日」资金流最后一条快照（data/fund_flow_intraday.duckdb，东财源为主）。

    返回 {"main": main_net(元), "ts": datetime, "source": str}，未命中返回 None。
    注意是盯盘线程盘中累计到落库时刻，非全天口径（须 ≥14:45 落库才近全天）。

    必须锁定到 day（上一交易日）而不是「全表最后一条」：盯盘改为东财 1 分钟序列落库后，
    09:31 起当天就会有当日累计行，直接取末行会把这半截当日值当成「昨主力」展示。
    day 当天无数据时回退到「早于今天的最新一条」，由调用方用 `*` 标注陈旧。
    """
    try:
        import duckdb
        con = duckdb.connect(
            str(_ROOT / "data" / "fund_flow_intraday.duckdb"), read_only=True
        )
        try:
            sql = ("SELECT main_net, ts, source FROM fund_flow_intraday "
                   "WHERE code = ? AND CAST(ts AS DATE) = CAST(? AS DATE) "
                   "ORDER BY (COALESCE(source, 'eastmoney') IN ('eastmoney', 'miaoxiang')) DESC, "
                   "ts DESC LIMIT 1")
            params: list = [str(code).strip(), day]
            if not day:
                sql = ("SELECT main_net, ts, source FROM fund_flow_intraday "
                       "WHERE code = ? AND CAST(ts AS DATE) < CURRENT_DATE "
                       "ORDER BY (COALESCE(source, 'eastmoney') IN ('eastmoney', 'miaoxiang')) DESC, "
                       "ts DESC LIMIT 1")
                params = [str(code).strip()]
            row = con.execute(sql, params).fetchone()
            if not row and day:
                # 上一交易日无落库（盯盘未跑/停牌）：回退到更早的最新一条，交由 * 标记
                row = con.execute(
                    "SELECT main_net, ts, source FROM fund_flow_intraday "
                    "WHERE code = ? AND CAST(ts AS DATE) < CURRENT_DATE "
                    "ORDER BY (COALESCE(source, 'eastmoney') IN ('eastmoney', 'miaoxiang')) DESC, "
                    "ts DESC LIMIT 1",
                    [str(code).strip()],
                ).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if not row:
        return None
    return {"main": row[0], "ts": row[1], "source": row[2]}


def _print_etf_flow(etf_targets: list[tuple[str, str]], prev_day: str, limit: int) -> None:
    """【6. ETF 申赎/资金流背景】昨净申赎（份额）+ 昨主力净流入（元），本地权威口径。

    净申赎走 data/etf_share.duckdb（沪市逐日精确 + 深市快照 T+1），
    主力净流入走 data/fund_flow_intraday.duckdb（盯盘线程盘中累计最后一条）。
    两者均本地零网络，无数据则 --；供 AI 与【5】开盘强弱三层对齐。
    """
    print()
    print("=" * 76)
    print("【6. ETF 申赎/资金流背景（昨净申赎份额 + 昨主力净流入 · 本地权威口径）】")
    print("=" * 76)
    if not etf_targets:
        print("  ⚠️ 无 ETF 目标")
        return

    rows = []
    for code, name in etf_targets:
        # 净申赎（份额 delta）
        delta = td = None
        try:
            from app import etf_share_local
            ns = etf_share_local.net_subscribe(code, days=5)
        except Exception:
            ns = None
        if ns:
            _td, _prev, _shares, _delta = ns[-1]
            if _delta is not None:
                delta, td = _delta, _td
        # 主力净流入（元）
        fl = _local_flow_last(code, prev_day)
        rows.append({
            "code": code,
            "name": name,
            "delta": delta,
            "td": td,
            "main": fl["main"] if fl else None,
            "ts": fl["ts"] if fl else None,
            "src": fl["source"] if fl else None,
        })

    # 排序：有净申赎数据的优先，再按净申赎力度降序（机构净申购最多的靠前）
    rows.sort(key=lambda r: -(r["delta"] if r["delta"] is not None else -1e18))

    header = (f"  {'代码':<8}{'名称':<10}{'昨净申赎(份)':>16}{'申赎日':>8}"
              f"{'昨主力净流入':>14}{'资金日':>18}")
    print(header)
    print("  " + "-" * 72)
    for r in rows[:limit]:
        name = _short(r["name"])
        if r["delta"] is None:
            sub_s = "            --"
        else:
            sub_s = f"{_fmt_shares(r['delta'])} {'净申购' if r['delta'] > 0 else '净赎回'}"
        td_s = f"{r['td'][4:6]}-{r['td'][6:]}" if r["td"] and len(r["td"]) == 8 else "      --"
        if r["main"] is None:
            flow_s = "          --"
        else:
            flow_s = f"{_fmt_yuan(r['main'])} {'净流入' if r['main'] > 0 else '净流出'}"
        if r["ts"] is None:
            ft_s = "              --"
        else:
            ts = r["ts"]
            ts_date = f"{ts:%Y-%m-%d}" if hasattr(ts, "strftime") else str(ts)[:10]
            ts_tm = f"{ts:%H:%M}" if hasattr(ts, "strftime") else str(ts)[11:16]
            stale = "*" if ts_date != prev_day else ""
            ft_s = f"{ts_date[5:]} {ts_tm}{stale}"
        print(f"  {r['code']:<8}{name:<10}{sub_s:>16}{td_s:>8}{flow_s:>14}{ft_s:>18}")

    if len(rows) > limit:
        print(f"  ... 省略 {len(rows) - limit} 只 ...")
    n_sub = sum(1 for r in rows if r["delta"] is not None)
    n_flow = sum(1 for r in rows if r["main"] is not None)
    print(f"  汇总: 有申赎数据 {n_sub} 只 / 有资金流 {n_flow} 只 / 共 {len(rows)} 只")
    print("  口径: 净申赎=交易所日频份额(沪市逐日精确/深市T+1)；主力净流入=盯盘线程盘中累计最后落库值，")
    print("        资金日标 * = 早于上一交易日(陈旧/停更)；须 ≥14:45 落库才近全天口径。")


def _load_close_drift() -> tuple[str, dict[str, dict]]:
    """读收盘后落盘的 state/close_drift_latest.json → (trade_date, {code: row})。"""
    path = _ROOT / "state" / "close_drift_latest.json"
    if not path.exists():
        return "", {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("rows") or {}
        return str(data.get("trade_date") or ""), {str(k): v for k, v in rows.items()}
    except Exception:
        return "", {}


def _prev_trade_day() -> str:
    """上一交易日 YYYY-MM-DD（同花顺交易日历优先，退回上一工作日近似）。"""
    try:
        from app import hithink
        days = hithink.fetch_trade_days()
        if days:
            today = date.today().strftime("%Y%m%d")
            past = [d for d in days if d < today]
            if past:
                d = past[-1]
                return f"{d[:4]}-{d[4:6]}-{d[6:]}"
    except Exception:
        pass
    d = date.today() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _print_combo(open_rows: list[dict], cd_map: dict[str, dict], cd_trade_date: str,
                 prev_day: str, limit: int) -> None:
    """【3. 昨尾盘 → 今竞价/今开盘 组合】跨日连续性：昨尾盘资金方向 vs 今竞价高/低开。

    昨尾盘取 close-drift 的 drift（个股 ±0.3% / ETF ±0.15% 抢/砸），
    今竞价/开盘取 pct（个股 ±0.5% / ETF ±0.3% 高/低开）。
    个股用竞价 pct、ETF 用开盘涨跌 open_pct（ETF 做市商平滑，阈值收紧）。
    """
    print()
    print("=" * 76)
    print("【3. 昨尾盘 → 今竞价/今开盘 组合（跨日连续性 · 需先收盘后跑 close-drift 落盘）】")
    print("=" * 76)
    if not cd_map:
        print("  ⚠️ 无昨尾盘缓存（state/close_drift_latest.json）。先收盘后跑 close-drift，次日竞价才有本段。")
        return
    if prev_day and cd_trade_date and cd_trade_date != prev_day:
        print(f"  ⚠️ 尾盘缓存交易日 {cd_trade_date}，非上一交易日（预期 {prev_day}）——可能停牌/假期/未更新，口径需注意")
    elif cd_trade_date:
        print(f"  昨尾盘交易日: {cd_trade_date}")

    combos = []
    for r in open_rows:
        code = r["code"]
        cd = cd_map.get(code)
        if not cd or cd.get("drift") is None or r.get("pct") is None:
            continue
        drift = cd["drift"]
        pct = r["pct"]
        # ETF 做市商平滑，漂移/开盘波动天然更小 → 阈值收紧
        is_etf = r.get("kind") == "ETF"
        drift_hi, drift_lo = (0.15, -0.15) if is_etf else (0.3, -0.3)
        open_hi, open_lo = (0.3, -0.3) if is_etf else (0.5, -0.5)
        if drift > drift_hi:
            d = "抢筹"
        elif drift < drift_lo:
            d = "砸盘"
        else:
            d = "平盘"
        if pct > open_hi:
            o = "高开"
        elif pct < open_lo:
            o = "低开"
        else:
            o = "平开"
        if d == "抢筹" and o == "高开":
            label = "情绪接力 顺势关注"
        elif d == "抢筹" and o == "低开":
            label = "抢筹被闷杀 警惕诱多"
        elif d == "砸盘" and o == "高开":
            label = "利空出尽 或修复"
        elif d == "砸盘" and o == "低开":
            label = "恐慌延续 继续承压"
        else:
            label = "方向不明 观望"
        combos.append({
            "code": code,
            "name": r.get("name") or cd.get("name") or "",
            "kind": r.get("kind", "个股"),
            "yday_drift": drift,
            "yday_day_pct": cd.get("day_pct"),
            "pct": pct,
            "label": label,
        })

    if not combos:
        print("  ⚠️ 竞价/开盘与昨尾盘无共同标的（需前一日收盘后跑 close-drift 落盘）")
        return

    combos.sort(key=lambda x: -(x["pct"] if x["pct"] is not None else -1e9))

    header = (f"  {'代码':<8}{'名称':<10}{'类型':<5}{'昨尾盘漂移':>10}{'昨当日涨跌':>10}"
              f"{'今竞价涨跌':>10}{'组合解读':<20}")
    print(header)
    print("  " + "-" * 72)
    for c in combos[:limit]:
        drift_s = _pct(c["yday_drift"])
        day_s = _pct(c["yday_day_pct"])
        pct_s = _pct(c["pct"])
        print(f"  {c['code']:<8}{_short(c['name']):<10}{c['kind']:<5}{drift_s:>10}{day_s:>10}"
              f"{pct_s:>10}{c['label']:<20}")

    if len(combos) > limit:
        print(f"  ... 省略 {len(combos) - limit} 只 ...")

    cnt = Counter(c["label"] for c in combos)
    summary = " / ".join(f"{k} {v} 只" for k, v in cnt.items())
    print(f"  汇总: {summary} / 共 {len(combos)} 只")


def _print_auction_opportunities(limit: int):
    """【竞价机会】同花顺集合竞价机会筛选（涨停试盘等 18 种异动）。"""
    print()
    print("=" * 76)
    print("【4. 竞价机会（同花顺 · 涨停试盘等异动）】")
    print("=" * 76)
    try:
        from app import hithink
        dates = hithink.fetch_auction_opportunity_dates()
        items = hithink.fetch_auction_stock_opportunities()
    except Exception:
        dates, items = {}, []
    latest = (dates or {}).get("latest_date")
    if latest:
        print(f"  竞价机会交易日: {latest}")
    if not items:
        print("  ⚠️ 无竞价机会数据（无 key / 非竞价时段 / 接口不可达）")
        return
    header = f"  {'代码':<8}{'名称':<10}{'机会类型':<12}{'竞价价':>8}{'竞价涨跌':>9}{'竞价额':>9}"
    print(header)
    print("  " + "-" * 72)
    for it in items[:limit]:
        code = str(it.get("ticker") or "").zfill(6)
        name = _short(it.get("name") or "", 9)
        warn = _short(it.get("warn_name") or str(it.get("warn_type") or ""), 11)
        bid_price = it.get("bid_price")
        bid_chg = it.get("bid_change_ratio")
        bid_amt = it.get("bid_amount")
        price_s = f"{bid_price:.2f}" if bid_price is not None else "     --"
        chg_s = f"{bid_chg * 100:+.2f}%" if bid_chg is not None else "    --"
        amt_s = f"{bid_amt / 1e8:.2f}亿" if bid_amt is not None else "   --"
        print(f"  {code:<8}{name:<10}{warn:<12}{price_s:>8}{chg_s:>9}{amt_s:>9}")
    if len(items) > limit:
        print(f"  ... 省略 {len(items) - limit} 条 ...")


def main():
    argv = sys.argv[1:]
    target = ""
    limit = 30
    for a in argv:
        a = a.strip()
        if a.isdigit():
            limit = max(1, min(int(a), 100))
        elif a and not a.startswith("-"):
            target = a

    print("=" * 76)
    print("早盘竞价雷达（个股竞价强弱 + ETF 开盘强弱 + 全市场短线风向标 · 同花顺）")
    print("=" * 76)

    targets = _resolve_targets(target)
    etf_targets = _resolve_etf_targets(target)
    if target and not targets and not etf_targets:
        print(f"❌ 目标「{target}」解析为空（非 A 股/ETF / 板块无成分 / 需 HITHINK_FINANCE_API_KEY）")
        return 1

    _print_benchmark()
    rows = _print_snapshot(targets, limit)
    etf_rows = _print_etf_open(etf_targets, limit)
    _print_etf_flow(etf_targets, _prev_trade_day(), limit)

    # 【3】组合：个股用竞价 pct，ETF 用开盘涨跌 open_pct（同阈值）
    open_rows = [dict(r, kind="个股") for r in rows]
    open_rows += [dict(r, kind="ETF", pct=r["open_pct"]) for r in etf_rows]

    cd_trade_date, cd_map = _load_close_drift()
    _print_combo(open_rows, cd_map, cd_trade_date, _prev_trade_day(), limit)
    _print_auction_opportunities(limit)

    print()
    print("  说明:")
    print("    - 竞价快照只支持 A 股（.SH/.SZ/.BJ），ETF/基金/指数不支持")
    print("    - 竞价涨跌 = 竞价价相对昨收涨跌幅；量比/换手/昨量比反映竞价承接力度")
    print("    - 未匹配量 = 竞价未成交委托量；大额未匹配 + 高开 = 抢筹，低开 = 抛压")
    print("    - 【5】ETF 无竞价快照，用实时行情 open vs 昨收近似开盘涨跌；9:25 前 open 为虚拟撮合价")
    print("    - 短线风向标 tags 为服务端原标签，未自行推导；非竞价时段数据未就绪/停牌属正常")
    print("    - 本脚本只做取数排名，『竞价强弱 / 情绪周期』结论由 AI 依据 SKILL.md 框架生成")
    print("    - 【3】昨尾盘→今竞价/今开盘组合 = 收盘后 close-drift 落盘 + 今竞价/开盘拼接；个股用竞价、ETF 用开盘")
    return 0


if __name__ == "__main__":
    sys.exit(main())
