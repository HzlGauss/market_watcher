#!/usr/bin/env python3
"""当日资金流 1 分钟序列回补落库（data/fund_flow_intraday.duckdb）。

盯盘时 BackgroundDataCache 每 ~900s 才拉一次资金流，且东财 fflow 间歇封禁，
落库的当日时序常常稀疏/缺档。东财 fflow 的 klt=1 + lmt=0 接口一次就能拿回
「开盘至今每一分钟」的 5 档累计净流入，本脚本据此把缺的分钟补齐：

- 每只标的 1 次请求 → 整段写入 duckdb（按分钟去重，多次运行不会重复堆行）；
- 默认扫 holdings.csv（跳过港股/场外基金），也可传代码列表；
- 标的间 2s 间隔，连续 3 只失败即判东财封禁窗口提前收工（已写入的保留）。

用法:
    py tools/backfill_intraday_flow.py                # 全部持仓
    py tools/backfill_intraday_flow.py 588710 159801  # 指定代码
    py tools/backfill_intraday_flow.py --sleep 3      # 放慢节奏（降低封禁概率）

建议：收盘后（15:05+）跑一次，补齐当日全量分钟序列；盘中跑则补到最新一分钟。
东财被封禁时该脚本会明确提示——此时时序只能靠盯盘快照，稍后重跑即可补齐。
midday-recap / closing-recap 加 `--backfill` 会自动调用本模块的 `backfill()`（同一套逻辑）。
"""
from __future__ import annotations

import csv
import sys
import time
from pathlib import Path

# 强制 UTF-8 输出，避免 Windows 控制台中文乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.data_fetcher import fetch_fund_flow_intraday_series  # noqa: E402
from app.helpers import _detect_market  # noqa: E402
from app.intraday_store import write_series  # noqa: E402

_HOLDINGS = _ROOT / "holdings.csv"


def _load_holdings() -> list[tuple[str, str]]:
    """holdings.csv -> [(code, name)]，只留 6 位 A 股/场内 ETF（跳过港股/场外）。"""
    out: list[tuple[str, str]] = []
    if not _HOLDINGS.exists():
        return out
    try:
        with open(_HOLDINGS, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                code = (row.get("code") or "").strip()
                if len(code) == 6 and code.isdigit():
                    out.append((code, (row.get("name") or "").strip()))
    except Exception as e:
        print(f"⚠️ 读取 holdings.csv 失败: {e}")
    return out


def _fmt_yi(v) -> str:
    return f"{v / 1e8:+.2f}亿" if v is not None else "  --"


def backfill(codes: list[tuple[str, str]], sleep_s: float = 2.0,
             consecutive_limit: int = 3, quiet: bool = False) -> dict:
    """对给定标的回补当日 1 分钟资金流序列（按分钟去重），返回统计 dict。

    供命令行与 midday/closing recap 的 `--backfill` 共用；quiet=True 时不打印逐只明细。
    连续 `consecutive_limit` 只失败即判东财封禁窗口提前收工（已写入的保留）。
    """
    stats = {"ok": 0, "skipped": 0, "fail": 0, "new_rows": 0, "aborted": False}
    total = len(codes)
    consecutive_fail = 0
    for i, (code, name) in enumerate(codes, 1):
        series = fetch_fund_flow_intraday_series(code, _detect_market(code), retries=1)
        if not series:
            stats["fail"] += 1
            consecutive_fail += 1
            if not quiet:
                print(f"  [{i:>2}/{total}] {code} {name}  ❌ 无数据（东财封禁/非交易时段）")
            if consecutive_fail >= consecutive_limit:
                stats["aborted"] = True
                if not quiet:
                    print(f"⚠️ 连续 {consecutive_limit} 只失败，疑似东财 fflow 封禁窗口，"
                          "提前结束；已写入数据保留。稍后重跑可补齐。")
                break
            continue
        consecutive_fail = 0
        added = write_series(code, name, series)
        stats["new_rows"] += added
        if added == 0:
            stats["skipped"] += 1
            if not quiet:
                print(f"  [{i:>2}/{total}] {code} {name}  ✅ 已是最新（{len(series)} 分钟点，主力 {_fmt_yi(series[-1].get('main'))}）")
        else:
            stats["ok"] += 1
            if not quiet:
                print(f"  [{i:>2}/{total}] {code} {name}  ✅ 新增 {added:>3} 分钟（共 {len(series)} 点，主力 {_fmt_yi(series[-1].get('main'))}）")
        if i < total and sleep_s:
            time.sleep(sleep_s)
    return stats


def main(argv: list[str]) -> int:
    sleep_s = 2.0
    codes: list[tuple[str, str]] = []
    it = iter(argv[1:])
    for a in it:
        if a == "--sleep":
            try:
                sleep_s = max(0.0, float(next(it)))
            except (StopIteration, ValueError):
                pass
        elif a.isdigit() and len(a) == 6:
            codes.append((a, ""))
        elif a.isdigit():
            continue
        else:
            print(f"忽略无法识别的参数: {a}")
    if not codes:
        codes = _load_holdings()
    if not codes:
        print("没有可回补的标的（holdings.csv 为空？可显式传代码）")
        return 1

    print(f"资金流 1 分钟序列回补：{len(codes)} 只标的，间隔 {sleep_s:.0f}s")
    stats = backfill(codes, sleep_s=sleep_s)
    print("-" * 60)
    print(f"完成：{stats['ok']} 只新增、{stats['skipped']} 只已最新、"
          f"{stats['fail']} 只无数据；共写入 {stats['new_rows']} 条分钟记录")
    return 0 if (stats["ok"] or stats["skipped"]) else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
