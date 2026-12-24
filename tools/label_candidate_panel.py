#!/usr/bin/env python3
"""候选面板前向收益补算（data/intraday_panel.duckdb）。

盘中 T0MonitorThread 把每轮扫描到的**全量候选**（做T/日内顶部/日内底部，含未触发的）
落到 candidate_panel；本脚本收盘后（15:05+）用本地 min5 给这些候选补算前向收益标签
（15/30/60 分钟原始收益 + 30 分钟 MFE/MAE）写入 candidate_outcomes。

为什么要每天跑：min5.duckdb 只保留近 15 自然日，过了窗口就算不出来了（会标 expired）。
所以建议每日收盘后固定顺序：
  1. py .claude/skills/t0-query/backtest_t0_events.py --refresh
  2. py tools/label_candidate_panel.py

默认会先强制重拉「今日面板里出现过的标的」的当日 5 分钟 K（补收盘最后一根 bar），
--no-refresh 可跳过联网刷新、只用本地 min5 补算。

用法:
    py tools/label_candidate_panel.py                 # 刷新今日 5min K + 补算近 15 天待标候选
    py tools/label_candidate_panel.py --no-refresh    # 不联网，仅本地 min5 补算
    py tools/label_candidate_panel.py --days 5        # 只补算近 5 天的待标候选
"""
from __future__ import annotations

import argparse
import datetime as _dt
import sys
import time
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import intraday_panel  # noqa: E402


def refresh_today_min5(sleep_s: float = 0.3) -> None:
    """强制重拉今日面板标的的 5 分钟 K（补收盘 15:00 bar）。"""
    today = _dt.date.today().isoformat()
    codes = intraday_panel.codes_for_date(today)
    if not codes:
        print("[刷新] 今日面板无候选，跳过 5 分钟 K 补拉")
        return
    targets = []
    skipped = 0
    for code, name in codes:
        market = intraday_panel.resolve_market(code, name)
        if market not in ("SH", "SZ"):
            skipped += 1
            continue
        targets.append((code, market))
    if skipped:
        print(f"[刷新] 跳过 {skipped} 只无分钟源标的（港股/北交所）")
    if not targets:
        return
    from app.technical import refresh_min5

    print(f"[刷新] 补拉 {len(targets)} 只标的的当日 5 分钟 K…")
    ok = no_data = 0
    for code, market in targets:
        try:
            bars = refresh_min5(code, market, 2)
        except Exception as e:
            print(f"  {code} 刷新失败: {e}")
            no_data += 1
            continue
        last = str(bars[-1].date) if bars else ""
        if last.startswith(today):
            ok += 1
        else:
            no_data += 1
            print(f"  {code} 远端无当日数据（最后一根 {last or '—'}）")
        time.sleep(sleep_s)
    print(f"[刷新] 完成：{ok}/{len(targets)} 只已更新到当日，{no_data} 只无当日数据")


def print_summary() -> None:
    """打印面板落库规模，确认数据在增长。"""
    path = intraday_panel._db_path()
    if not path.exists():
        return
    try:
        import duckdb
        con = duckdb.connect(str(path), read_only=True)
        try:
            rows = con.execute(
                "SELECT kind, COUNT(*), MIN(date), MAX(date) FROM candidate_panel "
                "GROUP BY kind ORDER BY kind"
            ).fetchall()
            labeled = con.execute(
                "SELECT kind, COUNT(*) FROM candidate_outcomes WHERE status = 'ok' "
                "GROUP BY kind ORDER BY kind"
            ).fetchall()
        finally:
            con.close()
    except Exception as e:
        print(f"[面板] 读取汇总失败: {e}")
        return
    lab = {str(k): int(n) for k, n in labeled}
    print("[面板] 候选行数（含未触发）/ 已标 ok：")
    total = 0
    for kind, n, dmin, dmax in rows:
        total += int(n)
        print(f"  {kind:<6} {int(n):>7} 行  已标 {lab.get(str(kind), 0):>6}  "
              f"日期 {dmin} ~ {dmax}")
    if total == 0:
        print("  （暂无候选：需先在交易时段运行盯盘 / T0 监控线程）")


def main() -> None:
    ap = argparse.ArgumentParser(description="候选面板前向收益补算")
    ap.add_argument("--days", type=int, default=15,
                    help="补算最近 N 天的待标候选，默认 15（=min5 保留期）")
    ap.add_argument("--no-refresh", action="store_true",
                    help="不联网刷新今日 5 分钟 K，只用本地 min5 补算")
    ap.add_argument("--sleep", type=float, default=0.3, help="刷新间隔秒数，默认 0.3")
    args = ap.parse_args()

    if not args.no_refresh:
        refresh_today_min5(sleep_s=args.sleep)

    stats = intraday_panel.label_pending(days_back=args.days)
    print(f"[补标] 检查 {stats['checked']} 行 | 新标 ok {stats['labeled']} | "
          f"过期 {stats['expired']} | 待补 {stats['pending']} | 无K线 {stats['no_bars']}")
    if stats["pending"]:
        print("  ⚠ 待补=前向窗口还没走完/缺收盘 bar；当天缺 15:00 bar 时先别加 --no-refresh")
    print_summary()


if __name__ == "__main__":
    main()
