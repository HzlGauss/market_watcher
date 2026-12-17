#!/usr/bin/env python3
"""当日资金流 1 分钟序列回补落库（data/fund_flow_intraday.duckdb）。

盯盘时 BackgroundDataCache 每 ~900s 才拉一次资金流，且东财 fflow 间歇封禁，
落库的当日时序常常稀疏/缺档。东财 fflow 的 klt=1 + lmt=0 接口一次就能拿回
「开盘至今每一分钟」的 5 档累计净流入，本脚本据此把缺的分钟补齐：

- 每只标的 1 次请求 → 整段写入 duckdb（按分钟去重，多次运行不会重复堆行）；
- 默认扫 holdings.csv（跳过港股/场外基金），也可传代码列表；
- 标的间 2s 间隔，连续 3 只失败即判东财封禁窗口提前收工（已写入的保留）；
- 东财无数据时可降级「腾讯分笔重算」（source=tencent_tick，仅当日，口径≠东财，
  只作形态/转向参考；每只约 5~40s、30~70 次分页请求）。
  显式传代码列表时默认开启该降级，扫全持仓时需加 `--tencent-fallback` 手动开启
  （避免封禁窗口下跑 20 只耗时 10+ 分钟）；`--no-tencent-fallback` 可关闭。

用法:
    py tools/backfill_intraday_flow.py                # 全部持仓（仅东财）
    py tools/backfill_intraday_flow.py 588710 159801  # 指定代码（东财→失败自动腾讯分笔重算）
    py tools/backfill_intraday_flow.py --sleep 3      # 放慢节奏（降低封禁概率）
    py tools/backfill_intraday_flow.py --tencent-fallback          # 全持仓也允许腾讯降级
    py tools/backfill_intraday_flow.py 588200 --no-tencent-fallback # 只走东财

建议：收盘后（15:05+）跑一次，补齐当日全量分钟序列；盘中跑则补到最新一分钟。
东财被封禁时该脚本会明确提示——腾讯分笔重算只在「当日」有效，不可回补历史。
midday-recap / closing-recap 加 `--backfill` 会自动调用本模块的 `backfill()`（仅东财逻辑）。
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
from app.tencent_tick_flow import fetch_fund_flow_intraday_series_tencent  # noqa: E402
from app.flow_source_router import get_flow_router  # noqa: E402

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


def _series_looks_incomplete(series: list[dict]) -> bool:
    """东财序列是否明显残缺：盘中最后一点落后 >20 分钟 / 午休未到 11:29 / 收盘后未到 14:55。"""
    from datetime import datetime
    last = series[-1].get("ts") if series else None
    if not hasattr(last, "hour"):
        return False
    now = datetime.now()
    hm = now.hour * 60 + now.minute
    last_hm = last.hour * 60 + last.minute
    if 11 * 60 + 35 <= hm < 13 * 60:      # 午间休市
        return last_hm < 11 * 60 + 29
    if hm >= 15 * 60:                     # 收盘后
        return last_hm < 14 * 60 + 55
    if hm >= 9 * 60 + 35:                 # 盘中（含集合竞价后）
        return (now - last).total_seconds() > 20 * 60
    return False


def backfill(codes: list[tuple[str, str]], sleep_s: float = 2.0,
             consecutive_limit: int = 3, quiet: bool = False,
             tencent_fallback: bool = False) -> dict:
    """对给定标的回补当日 1 分钟资金流序列（按分钟去重），返回统计 dict。

    供命令行与 midday/closing recap 的 `--backfill` 共用；quiet=True 时不打印逐只明细。
    连续 `consecutive_limit` 只失败即判东财封禁窗口提前收工（已写入的保留）。
    tencent_fallback=True 时东财无数据（或序列明显残缺，如封禁边缘只回了前几分钟）的标的
    改用腾讯分笔重算（source=tencent_tick，仅当日、口径≠东财，耗时 ~5~40s/只）。
    当日粘性主源（state/flow_primary_source.json）：东财连续 3 只失败即判今日不可用、
    降级后当日不再探测东财（跳过、直接走腾讯分笔重算）；次日自动重置。
    """
    stats = {"ok": 0, "skipped": 0, "fail": 0, "new_rows": 0, "aborted": False,
             "tencent": 0}
    total = len(codes)
    consecutive_fail = 0
    router = get_flow_router()
    for i, (code, name) in enumerate(codes, 1):
        market = _detect_market(code)
        series = None
        src = "eastmoney"
        em_added = 0
        em_demoted = False
        try:
            em_demoted = router.is_eastmoney_demoted()
        except Exception:
            em_demoted = False
        if em_demoted:
            # 当日粘性主源已降级：跳过东财，不再探测（当日不回切）
            if not quiet and i == 1:
                print("  ℹ️ 今日资金流主源已降级（东财今日不可用），跳过东财、直接走腾讯分笔重算")
        else:
            series = fetch_fund_flow_intraday_series(code, market, retries=1)
            if series:
                try:
                    router.record_eastmoney_success()
                except Exception:
                    pass
                em_added = write_series(code, name, series, source="eastmoney")
            else:
                newly = False
                try:
                    newly = router.record_eastmoney_failure()
                except Exception:
                    newly = False
                if newly and not quiet:
                    print("  ⚠️ 今日资金流主源降级：东财 fflow 连续失败 → 分钟序列回补改用腾讯分笔重算"
                          "（口径≠东财，仅当日有效；次日自动重置）")
        # 东财无数据，或序列明显残缺（封禁边缘只回了前几分钟）→ 尝试腾讯分笔重算
        need_tencent = (not series) or _series_looks_incomplete(series)
        if tencent_fallback and need_tencent:
            if not quiet:
                reason = ("今日主源已降级" if em_demoted else
                          ("无数据" if not series else
                           f"序列残缺({len(series)}点止于{series[-1]['ts'].strftime('%H:%M')})"))
                print(f"  [{i:>2}/{total}] {code} {name}  {reason} → 腾讯分笔重算中（仅当日，口径≠东财，约 5~40s）…")
            alt = fetch_fund_flow_intraday_series_tencent(code, market)
            if alt and (not series or len(alt) > len(series)):
                series, src = alt, "tencent_tick"
        if not series:
            stats["fail"] += 1
            consecutive_fail += 1
            if not quiet:
                msg = "无数据（今日东财主源已降级，需 --tencent-fallback）" if em_demoted else "无数据（东财封禁/非交易时段）"
                print(f"  [{i:>2}/{total}] {code} {name}  ❌ {msg}")
            if consecutive_fail >= consecutive_limit:
                stats["aborted"] = True
                if not quiet:
                    print(f"⚠️ 连续 {consecutive_limit} 只失败，"
                          + ("今日东财主源已降级" if em_demoted else "疑似东财 fflow 封禁窗口")
                          + "，提前结束；已写入数据保留。")
                break
            continue
        consecutive_fail = 0
        if src == "tencent_tick":
            stats["tencent"] += 1
            added = write_series(code, name, series, source="tencent_tick")
        else:
            added = em_added
        stats["new_rows"] += added
        src_note = "，腾讯分笔重算" if src == "tencent_tick" else ""
        if added == 0:
            stats["skipped"] += 1
            if not quiet:
                print(f"  [{i:>2}/{total}] {code} {name}  ✅ 已是最新（{len(series)} 分钟点，主力 {_fmt_yi(series[-1].get('main'))}{src_note}）")
        else:
            stats["ok"] += 1
            if not quiet:
                print(f"  [{i:>2}/{total}] {code} {name}  ✅ 新增 {added:>3} 分钟（共 {len(series)} 点，主力 {_fmt_yi(series[-1].get('main'))}{src_note}）")
        if i < total and sleep_s:
            time.sleep(sleep_s)
    return stats


def main(argv: list[str]) -> int:
    sleep_s = 2.0
    codes: list[tuple[str, str]] = []
    tencent_arg: bool | None = None
    it = iter(argv[1:])
    for a in it:
        if a == "--sleep":
            try:
                sleep_s = max(0.0, float(next(it)))
            except (StopIteration, ValueError):
                pass
        elif a == "--tencent-fallback":
            tencent_arg = True
        elif a == "--no-tencent-fallback":
            tencent_arg = False
        elif a.isdigit() and len(a) == 6:
            codes.append((a, ""))
        elif a.isdigit():
            continue
        else:
            print(f"忽略无法识别的参数: {a}")
    explicit = bool(codes)
    if not codes:
        codes = _load_holdings()
    if not codes:
        print("没有可回补的标的（holdings.csv 为空？可显式传代码）")
        return 1
    # 显式传代码（单只/少量）默认开启腾讯分笔降级；扫全持仓需显式 --tencent-fallback
    tencent_fallback = explicit if tencent_arg is None else tencent_arg

    print(f"资金流 1 分钟序列回补：{len(codes)} 只标的，间隔 {sleep_s:.0f}s"
          f"，腾讯分笔降级={'开' if tencent_fallback else '关'}")
    stats = backfill(codes, sleep_s=sleep_s, tencent_fallback=tencent_fallback)
    print("-" * 60)
    extra = f"（其中腾讯分笔重算 {stats['tencent']} 只）" if stats["tencent"] else ""
    print(f"完成：{stats['ok']} 只新增、{stats['skipped']} 只已最新、"
          f"{stats['fail']} 只无数据{extra}；共写入 {stats['new_rows']} 条分钟记录")
    return 0 if (stats["ok"] or stats["skipped"]) else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
