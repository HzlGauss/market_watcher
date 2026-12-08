#!/usr/bin/env python3
"""ETF 份额落库 —— 官方盘后申赎口径的权威源（上交所逐日 + 深交所日频）。

深交所 2026-11-30 起停止实时申赎指标、盘后数据改 T+1 披露（上交所口径一致），
「申赎」的权威数字 = 交易所逐日公布的基金份额。本脚本落两份数据到
data/etf_share.duckdb，供 etf_share_local 按「今日 - 昨日份额」算净申购/净赎回：

- 上交所（51/52/53/55/56/58）：akshare 直连 query.sse.com.cn 产品规模接口，
  逐日份额（TOT_VOL），**支持按日期回填历史**。
- 深交所（15/16/18）：akshare fund_scale_daily_szse（深交所「基金规模-日频」接口
  scsj_fund_jjgm），**逐日、带真实日期**，与沪市口径一致，也支持按日期回填。
  （旧实现用 fund.szse.cn「当前规模」快照 diff，快照不变就 diff 出 0、且日期靠
  推断，会产生伪 0 与错记日期，已废弃。）

关键原则：落库的 stat_date 一律取数据自身口径——沪市取「统计日期」列、深市取
「日期」列，绝不使用系统时钟或推断日期。

子命令:
    full [--days 250]   全历史回填最近 N 个交易日（默认 250 ≈ 1 年）
    daily [--days 5]    收盘后增量（两市自愈最近 N 日）
    status [代码...]     落盘状态（各 ETF bar 数 + 最新日期 + 最新净申赎）
    net <代码> [--days N] 单只 ETF 近 N 日净申购/净赎回序列
    confirm [--days 3] [--push]  盘后对账：国家队分时异动 × 份额净申赎

用法:
    py tools/sync_etf_share.py full
    py tools/sync_etf_share.py daily
    py tools/sync_etf_share.py status
    py tools/sync_etf_share.py net 510300 --days 20
    py tools/sync_etf_share.py confirm --push

数据源: akshare fund_etf_scale_sse（上交所）+ fund_scale_daily_szse（深交所日频），
免费无需 key。库文件默认 data/etf_share.duckdb（环境变量 ETF_SHARE_DB_PATH 可覆盖）。

时间提示: 沪市当日份额约 17:30 后陆续发布、22:00 稳妥；深市日频份额 T+1 发布。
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
        import pandas as pd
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


def _fetch_szse_range(start_yyyymmdd: str, end_yyyymmdd: str) -> list[tuple[str, str, float]]:
    """拉深交所 ETF 官方日频份额（带真实日期），返回 [(code, stat_date, shares)]。

    数据源 ak.fund_scale_daily_szse（深交所「基金规模-日频」接口 scsj_fund_jjgm），
    逐日给出每只 ETF 的基金份额，stat_date 严格取自「日期」列。接口单次最多 6 个月，
    调用方负责切窗。
    """
    try:
        import akshare as ak
    except Exception:
        return []

    try:
        df = ak.fund_scale_daily_szse(
            start_date=start_yyyymmdd, end_date=end_yyyymmdd, symbol="ETF"
        )
    except Exception as e:
        print(f"  ⚠️ 深交所日频份额拉取失败（{start_yyyymmdd}~{end_yyyymmdd}）: {e}")
        return []
    if df is None or getattr(df, "empty", True):
        return []

    rows: list[tuple[str, str, float]] = []
    for _, r in df.iterrows():
        code = str(r.get("基金代码", "") or "").strip().zfill(6)
        if not (len(code) == 6 and code.isdigit()):
            continue
        stat_date = _fmt_date(r.get("日期"))
        shares = _to_float(r.get("基金份额"))
        if not stat_date or shares is None:
            continue
        rows.append((code, stat_date, shares))
    return rows


def _sync_szse(days: int = 5) -> int:
    """深交所 ETF 官方日频份额落盘（逐日、带真实日期）。

    拉最近 days 个交易日区间（接口单次上限 6 个月，超长自动切窗），逐日写入
    (code, stat_date, shares)。返回落盘行数。
    """
    from app import etf_share_local

    targets = _recent_days(max(days, 2))
    if not targets:
        return 0
    start, end = targets[0], targets[-1]
    # 接口单次最多 6 个月：按 ~150 自然日切窗
    windows: list[tuple[str, str]] = []
    cur_start = datetime.strptime(start, "%Y%m%d").date()
    end_d = datetime.strptime(end, "%Y%m%d").date()
    while cur_start <= end_d:
        cur_end = min(cur_start + timedelta(days=150), end_d)
        windows.append((cur_start.strftime("%Y%m%d"), cur_end.strftime("%Y%m%d")))
        cur_start = cur_end + timedelta(days=1)

    total = 0
    for ws, we in windows:
        rows = _fetch_szse_range(ws, we)
        if not rows:
            continue
        etf_share_local.write_batch(rows)
        n_dates = len(set(d for _, d, _ in rows))
        n_codes = len(set(c for c, _, _ in rows))
        total += len(rows)
        print(f"  ✓ 深交所日频({ws}~{we}): {n_codes} 只 × {n_dates} 日 落盘")
    return total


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
        _sync_szse(getattr(args, "days", 250))
    elif args.cmd == "daily":
        n = _sync(args.days)
        print(f"==> 完成：{n} 个上交所交易日落盘")
        _sync_szse(args.days)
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
