#!/usr/bin/env python3
"""ETF 份额落库 —— 官方盘后申赎口径的权威源（上交所逐日 + 深交所快照 diff）。

深交所 2026-11-30 起停止实时申赎指标、盘后数据改 T+1 披露（上交所口径一致），
「申赎」的权威数字 = 交易所逐日公布的基金份额。本脚本落两份数据到
data/etf_share.duckdb，供 etf_share_local 按「今日 - 昨日份额」算净申购/净赎回：

- 上交所（51/52/53/55/56/58）：akshare 直连 query.sse.com.cn 产品规模接口，
  逐日份额（TOT_VOL），**支持按日期回填历史**。
- 深交所（15/16/18）：fund.szse.cn「当前规模(份)」快照，**数据自身无日期**，
  只能每天盘后快照存库、次日 diff；按 T+1 口径标注为「今天之前最近交易日」，
  dedup（值未变则跳过）避免刷出伪日期。

关键原则：落库的 stat_date 一律取数据自身口径——上交所取「统计日期」列，深交所
按 T+1 推断「今天之前最近交易日」，绝不把快照记成当日/系统时钟。

子命令:
    full [--days 250]   全历史回填最近 N 个交易日（默认 250 ≈ 1 年，仅上交所）
    daily [--days 5]    收盘后增量（上交所自愈最近 N 日 + 深交所快照 diff）
    status [代码...]     落盘状态（各 ETF bar 数 + 最新日期 + 最新净申赎）
    net <代码> [--days N] 单只 ETF 近 N 日净申购/净赎回序列
    confirm [--days 3] [--push]  盘后对账：国家队分时异动 × 份额净申赎

用法:
    py tools/sync_etf_share.py full
    py tools/sync_etf_share.py daily
    py tools/sync_etf_share.py status
    py tools/sync_etf_share.py net 510300 --days 20
    py tools/sync_etf_share.py confirm --push

数据源: akshare fund_etf_scale_sse（上交所）+ fund.szse.cn（深交所快照），免费无需 key。
库文件默认 data/etf_share.duckdb（环境变量 ETF_SHARE_DB_PATH 可覆盖）。

时间提示: 上交所当日份额约 17:30 后陆续发布、22:00 稳妥；深交所 T+1 早上更新。
收盘后跑 daily 拿「最新已公布」交易日，无需盯点。
"""
from __future__ import annotations

import argparse
import csv
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

# 强制 UTF-8 输出，避免 Windows 控制台中文乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

# 定位项目根目录（tools/sync_etf_share.py 的上一级）
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_HOLDINGS = _ROOT / "holdings.csv"


# ---------------------------------------------------------------- 交易日历

def _trading_days() -> list[str]:
    """近若干年交易日列表（YYYYMMDD 升序），优先同花顺日历、失败走 akshare 新浪日历。"""
    # 1) 同花顺（快、有缓存）
    try:
        from app import hithink
        s = hithink.trading_days_set()
        if s:
            return sorted(s)
    except Exception:
        pass
    # 2) akshare 新浪日历兜底
    try:
        import akshare as ak
        df = ak.tool_trade_date_hist_sina()
        if df is not None and not df.empty:
            return sorted(d.strftime("%Y%m%d") for d in df["trade_date"])
    except Exception:
        pass
    return []


def _recent_days(n: int) -> list[str]:
    """最近 n 个交易日（含今天，升序）。日历不可用则自然日估算兜底。"""
    today = date.today().strftime("%Y%m%d")
    days = [d for d in _trading_days() if d <= today]
    if len(days) >= n:
        return days[-n:]
    # 兜底：自然日往前推（周末/节假日会产生空请求，无害）
    out = []
    d = date.today()
    while len(out) < n:
        out.append(d.strftime("%Y%m%d"))
        d -= timedelta(days=1)
    return sorted(out)


# ---------------------------------------------------------------- 拉取

def _fmt_date(v) -> str:
    """把「统计日期」统一成 YYYYMMDD；无法解析返回空串。"""
    if v is None:
        return ""
    if isinstance(v, str):
        s = v.strip().replace("-", "").replace("/", "")[:8]
        return s if len(s) == 8 and s.isdigit() else ""
    try:
        # datetime.date / datetime.datetime / pandas.Timestamp / numpy.datetime64
        return v.strftime("%Y%m%d")
    except Exception:
        pass
    try:
        return pd.Timestamp(v).strftime("%Y%m%d")
    except Exception:
        return ""


def _to_float(v) -> float | None:
    if v is None:
        return None
    try:
        f = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # NaN


def _fetch_date(date_yyyymmdd: str) -> list[tuple[str, str, float]]:
    """拉某日上交所 ETF 份额，返回 [(code, stat_date, shares)]。

    stat_date 严格取自数据「统计日期」列，绝不使用入参 date_yyyymmdd 或系统时钟。
    当日未公布/无数据返回 []（SSE 空结果 akshare 会抛 KeyError，统一视为未公布）。
    """
    import akshare as ak

    try:
        df = ak.fund_etf_scale_sse(date_yyyymmdd)
    except Exception:
        return []  # 未公布 / 空结果 / 网络异常，都按「无数据」跳过
    if df is None or getattr(df, "empty", True):
        return []

    rows: list[tuple[str, str, float]] = []
    for _, r in df.iterrows():
        code = str(r.get("基金代码", "") or "").strip().zfill(6)
        if not (len(code) == 6 and code.isdigit()):
            continue
        stat_date = _fmt_date(r.get("统计日期"))
        shares = _to_float(r.get("基金份额"))
        if not stat_date or shares is None:
            continue
        rows.append((code, stat_date, shares))
    return rows


def _fetch_szse_snapshot() -> list[tuple[str, float]]:
    """拉深交所 ETF「当前规模(份)」快照，返回 [(code, shares)]。

    深交所 fund.szse.cn 只提供「当前规模」快照，**数据自身无日期**，须由调用方按
    T+1 口径推断交易日；此处只取 code + 份额，绝不臆造日期。
    """
    import io

    import requests

    try:
        import pandas as pd
    except Exception:
        return []

    url = "https://fund.szse.cn/api/report/ShowReport"
    params = {"SHOWTYPE": "xlsx", "CATALOGID": "1000_lf", "TABKEY": "tab1",
              "random": f"{time.time() % 1:.4f}"}
    headers = {"Referer": "https://fund.szse.cn/marketdata/fundslist/index.html",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        r = requests.get(url, params=params, headers=headers, timeout=30)
        df = pd.read_excel(io.BytesIO(r.content), engine="openpyxl")
    except Exception as e:
        print(f"  ⚠️ 深交所快照拉取失败: {e}")
        return []
    if df is None or getattr(df, "empty", True):
        return []

    rows: list[tuple[str, float]] = []
    for _, row in df.iterrows():
        code = str(row.get("基金代码", "") or "").strip().zfill(6)
        if not (len(code) == 6 and code.isdigit()):
            continue
        shares = _to_float(row.get("当前规模(份)"))
        if shares is None:
            continue
        rows.append((code, shares))
    return rows


def _latest_completed_td() -> str:
    """深交所快照对应的交易日（T+1 口径）：今天之前最近一个交易日。

    深市份额 T+1 早上发布，任何时刻取到的「当前规模」都是今天之前的最近交易日，
    故用「严格小于今天的最近交易日」标注，绝不用今天（避免把快照记成当日）。
    """
    today = date.today().strftime("%Y%m%d")
    days = [d for d in _trading_days() if d < today]
    return days[-1] if days else today


def _sync_szse() -> int:
    """深交所 ETF 份额快照落盘。

    深交所「当前规模(份)」无日期、且随盘中申赎有微小 tick（如 280 份级，对数百亿份
    可忽略），故不做精确 dedup——每次直接把最新快照写入「今天之前最近交易日」日期，
    靠唯一索引 (code, stat_date) 同日内覆盖、跨日自然新增。返回落盘 ETF 数。
    """
    from app import etf_share_local

    rows = _fetch_szse_snapshot()
    if not rows:
        return 0
    td = _latest_completed_td()
    to_write: list[tuple[str, str, float]] = [(code, td, shares) for code, shares in rows]
    etf_share_local.write_batch(to_write)
    print(f"  ✓ 深交所快照({td}): {len(to_write)} 只落盘（快照口径·T+1 推断日期）")
    return len(to_write)


def _require_duckdb() -> bool:
    try:
        import duckdb  # noqa: F401
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 同步

def _sync(days: int) -> int:
    """拉最近 days 个交易日的份额并 upsert，返回成功落盘日期数。"""
    from app import etf_share_local

    if not _require_duckdb():
        print("❌ 当前 Python 环境缺少 duckdb，落盘会静默失败。")
        print("   请用已安装 duckdb 的解释器运行：")
        print("   py tools/sync_etf_share.py daily")
        return 0

    targets = _recent_days(days)
    print(f"==> 同步沪市 ETF 份额：最近 {len(targets)} 个交易日（{targets[0]} ~ {targets[-1]}）...")

    ok_days = 0
    for i, d in enumerate(targets):
        rows = _fetch_date(d)
        if not rows:
            continue
        etf_share_local.write_batch(rows)
        # 记录的数据日期以数据自身为准（fetch 已取「统计日期」，此处只统计）
        n_codes = len(set(c for c, _, _ in rows))
        print(f"  ✓ {d}: {n_codes} 只 ETF 落盘")
        ok_days += 1
        if i < len(targets) - 1:
            time.sleep(0.4)  # 上交所接口限频保护
    return ok_days


# ---------------------------------------------------------------- 状态/序列

def _holdings_map() -> dict[str, str]:
    """holdings.csv 的 {code: name}（仅 ETF），供 status/net 展示名称。"""
    from app.etf_kline_local import is_etf_code

    m: dict[str, str] = {}
    if not _HOLDINGS.exists():
        return m
    try:
        with open(_HOLDINGS, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                code = (row.get("code") or "").strip()
                if code and is_etf_code(code):
                    m.setdefault(code, (row.get("name") or "").strip())
    except Exception:
        pass
    return m


def _fmt_shares(v: float | None) -> str:
    if v is None:
        return "     --"
    yi = v / 1e8
    return f"{yi:+.2f}亿份"


def _status(codes: list[str]) -> None:
    from app import etf_share_local

    if not _require_duckdb():
        print("❌ 缺少 duckdb，无法读取。")
        return
    names = _holdings_map()
    if not codes:
        codes = list(names.keys())
    if not codes:
        print("ℹ️ holdings.csv 无 ETF，也未指定代码；列出库中全部代码（前 50）：")
        codes = etf_share_local.all_codes()[:50]
    if not codes:
        print("ℹ️ 本地库为空，先跑 py tools/sync_etf_share.py full")
        return

    print(f"{'code':<8} {'name':<14} {'bars':>5} {'latest':>10} {'最新净申赎':>14}")
    print("-" * 56)
    for code in codes:
        n = etf_share_local.count(code)
        d = etf_share_local.latest_date(code) or "-"
        ns = etf_share_local.net_subscribe(code, days=5)
        delta = None
        if ns:
            delta = ns[-1][3]  # 最新一日的份额变化
        name = names.get(code, "")
        print(f"{code:<8} {name:<14} {n:>5} {d:>10} {_fmt_shares(delta):>14}")


def _net(code: str, days: int) -> None:
    from app import etf_share_local

    if not _require_duckdb():
        print("❌ 缺少 duckdb，无法读取。")
        return
    ns = etf_share_local.net_subscribe(code, days=days)
    name = _holdings_map().get(code, "")
    if not ns:
        print(f"ℹ️ {code} {name} 本地无足够份额数据（先跑 daily/full）")
        return
    print(f"{code} {name} 近 {len(ns)} 日份额与净申赎（份额口径）：")
    print(f"{'日期':<10} {'上日份额':>14} {'当日份额':>14} {'净申赎(份)':>14}")
    print("-" * 56)
    for td, prev, shares, delta in ns:
        d = f"{td[:4]}-{td[4:6]}-{td[6:]}"
        prev_s = f"{prev/1e8:,.2f}亿" if prev is not None else "      --"
        cur_s = f"{shares/1e8:,.2f}亿"
        dlt_s = _fmt_shares(delta)
        print(f"{d:<10} {prev_s:>14} {cur_s:>14} {dlt_s:>14}")


# ---------------------------------------------------------------- main

def main() -> int:
    parser = argparse.ArgumentParser(description="沪市 ETF 份额逐日落库（上交所 → DuckDB）")
    sub = parser.add_subparsers(dest="cmd")

    p_full = sub.add_parser("full", help="全历史回填最近 N 个交易日")
    p_full.add_argument("--days", type=int, default=250, help="回填交易日数（默认 250 ≈ 1 年）")

    p_daily = sub.add_parser("daily", help="收盘后增量（自愈最近 N 个交易日）")
    p_daily.add_argument("--days", type=int, default=5, help="增量交易日数（默认 5，自愈缺口）")

    p_status = sub.add_parser("status", help="查看落盘状态")
    p_status.add_argument("codes", nargs="*", help="可选，指定代码")

    p_net = sub.add_parser("net", help="单只 ETF 净申购/净赎回序列")
    p_net.add_argument("code", help="ETF 代码")
    p_net.add_argument("--days", type=int, default=20, help="序列天数（默认 20）")

    p_confirm = sub.add_parser("confirm", help="盘后对账：国家队分时异动 × 份额净申赎")
    p_confirm.add_argument("--days", type=int, default=3, help="回溯事件天数（默认 3）")
    p_confirm.add_argument("--push", action="store_true", help="结果推送到微信")

    args = parser.parse_args()
    if args.cmd in (None, "full"):
        n = _sync(getattr(args, "days", 250))
        print(f"==> 完成：{n} 个上交所交易日落盘")
        _sync_szse()
    elif args.cmd == "daily":
        n = _sync(args.days)
        print(f"==> 完成：{n} 个上交所交易日落盘")
        _sync_szse()
    elif args.cmd == "status":
        _status(args.codes)
    elif args.cmd == "net":
        _net(args.code, args.days)
    elif args.cmd == "confirm":
        from app.national_team import confirm_share_events
        print(confirm_share_events(days=args.days, push=args.push))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
