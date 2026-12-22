#!/usr/bin/env python3
"""盘中信号日志查询（state/intraday_alerts.jsonl）。

把盯盘里容易被滚动刷屏冲掉的高优先级提醒落到本地，随时可查：
  - 资金流转向（主力净流入符号翻转）
  - 峰谷折返（自日内高点回落 / 低点回流）
  - 量价背离（拉升出货 / 打压吸筹）
  - 加减仓（日K周期阶段信号）
  - 分时资金形态（冲高派发 / 翻正回流 / 尾盘回流未翻正）
  - 宽基放量（国家队/大资金宽基 ETF 放量异动，指数同期未放量 = ETF独买）

数据由 app/alert_journal.py 写入；盯盘循环、T0MonitorThread 的加减仓扫描、
scan_position.py 批量扫描、国家队监控线程都会落库（同类同向信号有节流，不会刷屏）。

用法:
    py .claude/skills/intraday-alerts/query_intraday_alerts.py
    py .claude/skills/intraday-alerts/query_intraday_alerts.py 600519
    py .claude/skills/intraday-alerts/query_intraday_alerts.py 茅台 --type 转向
    py .claude/skills/intraday-alerts/query_intraday_alerts.py --date 2026-12-08 --asc
    py .claude/skills/intraday-alerts/query_intraday_alerts.py --days 5 --latest
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

_ROOT = Path(__file__).resolve().parents[3]
JOURNAL = _ROOT / "state" / "intraday_alerts.jsonl"

# --type 别名 → 日志里的 category
_TYPE_ALIASES = {
    "资金流转向": "资金流转向", "转向": "资金流转向", "turn": "资金流转向",
    "峰谷折返": "峰谷折返", "峰谷": "峰谷折返", "折返": "峰谷折返",
    "回落": "峰谷折返", "回流": "峰谷折返",
    "量价背离": "量价背离", "背离": "量价背离", "出货": "量价背离", "吸筹": "量价背离",
    "加减仓": "加减仓", "仓位": "加减仓", "加仓": "加减仓", "减仓": "加减仓",
    "分时资金形态": "分时资金形态", "形态": "分时资金形态", "派发": "分时资金形态",
    "宽基放量": "宽基放量", "宽基": "宽基放量", "国家队": "宽基放量", "放量": "宽基放量",
}

_DIR_LABEL = {"bull": "▲ 偏多", "bear": "▼ 偏空",
              "hold": "⏸ 暂缓卖出", "defer_add": "⏸ 暂缓加仓"}


def _money(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "--"
    if abs(x) >= 1e8:
        return f"{x / 1e8:+.2f}亿"
    if abs(x) >= 1e4:
        return f"{x / 1e4:+.0f}万"
    return f"{x:+.0f}"


def _load(date_from: str, date_to: str) -> list[dict]:
    if not JOURNAL.exists():
        return []
    out = []
    try:
        with open(JOURNAL, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                d = rec.get("date")
                if not d and rec.get("event_ts"):
                    d = datetime.fromtimestamp(float(rec["event_ts"])).strftime("%Y-%m-%d")
                if not d or not (date_from <= d <= date_to):
                    continue
                rec["_date"] = d
                out.append(rec)
    except Exception as e:
        print(f"读取 {JOURNAL} 失败: {e}")
    return out


def _match_keyword(rec: dict, kw: str) -> bool:
    kw = kw.strip().lower()
    return kw in str(rec.get("code", "")).lower() or kw in str(rec.get("name", "")).lower()


def _resolve_type(type_arg: str) -> set[str]:
    t = type_arg.strip()
    cats = {cat for alias, cat in _TYPE_ALIASES.items() if alias in t or t in alias}
    if cats:
        return cats
    # 兜底：直接按 category 子串匹配
    return {t}


def main() -> int:
    p = argparse.ArgumentParser(
        description="查询盘中高优先级信号日志（资金流转向/峰谷折返/量价背离/加减仓）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("keyword", nargs="?", default="", help="代码或名称关键字（如 600519 / 茅台）")
    p.add_argument("--type", default="", help="类别过滤：转向/峰谷/背离/加减仓/形态/宽基")
    p.add_argument("--date", default="", help="指定日期 YYYY-MM-DD（默认今天）")
    p.add_argument("--days", type=int, default=1, help="截至 --date 的最近 N 天（默认 1）")
    p.add_argument("--limit", type=int, default=100, help="最多显示条数（默认 100）")
    p.add_argument("--asc", action="store_true", help="按时间正序（默认倒序，最新在上）")
    p.add_argument("--latest", action="store_true", help="每个 (代码, 类别) 只保留最新一条")
    args = p.parse_args()

    try:
        end = date.fromisoformat(args.date) if args.date else date.today()
    except ValueError:
        print(f"日期格式错误: {args.date}（应为 YYYY-MM-DD）")
        return 2
    days = max(1, args.days)
    start = end - timedelta(days=days - 1)

    rows = _load(start.isoformat(), end.isoformat())
    if args.type:
        cats = _resolve_type(args.type)
        rows = [r for r in rows if any(c and c in str(r.get("category", "")) for c in cats)]
    if args.keyword:
        rows = [r for r in rows if _match_keyword(r, args.keyword)]

    if not rows:
        scope = f"{start.isoformat()} ~ {end.isoformat()}" if days > 1 else end.isoformat()
        print(f"\n{scope} 无匹配的盘中信号记录。")
        if not JOURNAL.exists():
            print("（尚未生成 state/intraday_alerts.jsonl：需运行盯盘，或跑过 scan_position）")
        print()
        return 0

    rows.sort(key=lambda r: (r.get("event_ts") or 0), reverse=not args.asc)
    if args.latest:
        seen = set()
        picked = []
        for r in rows:  # 已按时间倒序，首次出现即最新
            key = (r.get("code", ""), r.get("category", ""))
            if key in seen:
                continue
            seen.add(key)
            picked.append(r)
        rows = picked
    shown = rows[: max(1, args.limit)]

    # 汇总
    by_cat: dict[str, int] = {}
    bull = bear = defer = 0
    for r in rows:
        by_cat[r.get("category", "其他")] = by_cat.get(r.get("category", "其他"), 0) + 1
        direction = r.get("direction")
        if direction == "bull":
            bull += 1
        elif direction == "bear":
            bear += 1
        elif direction in ("hold", "defer_add"):
            defer += 1

    scope = f"{start.isoformat()} ~ {end.isoformat()}" if days > 1 else end.isoformat()
    print(f"\n盘中信号日志  {scope}  （共 {len(rows)} 条，显示 {len(shown)} 条）")
    dir_line = f"    方向: 偏多 {bull} / 偏空 {bear}"
    if defer:
        dir_line += f" / 暂缓 {defer}"
    print("类别: " + " · ".join(f"{k} {v}" for k, v in sorted(by_cat.items())) + dir_line)
    print("─" * 78)

    multi_day = days > 1
    for r in shown:
        d = r.get("_date", "")
        stamp = f"{d[5:]} {r.get('time', '')}" if multi_day else r.get("time", "")
        dir_label = _DIR_LABEL.get(r.get("direction", ""), r.get("direction", ""))
        print(f"{stamp:>14}  {dir_label}  {r.get('code', '')} {r.get('name', '')}"
              f"  [{r.get('category', '')}]")
        print(f"{'':>14}  {r.get('message', '')}")
        metrics = []
        if r.get("price") is not None:
            chg = r.get("change_pct")
            metrics.append(f"现价 {r['price']:.2f}" + (f" ({chg:+.2f}%)" if chg is not None else ""))
        if r.get("main_net") is not None:
            extra = f"(占{r['main_pct']:.1f}%)" if r.get("main_pct") is not None else ""
            metrics.append(f"主力净额 {_money(r['main_net'])}{extra}")
        if metrics:
            print(f"{'':>14}  " + " | ".join(metrics))
    if len(rows) > len(shown):
        print(f"\n…另有 {len(rows) - len(shown)} 条，可用 --limit 调大")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
