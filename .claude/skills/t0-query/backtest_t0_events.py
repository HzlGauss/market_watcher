#!/usr/bin/env python3
"""做T信号事件回测：验证「多重信号共振」等因子是否真的对应更高胜率。

背景（为什么不直接给「确定性评分」）：
  - 做T依赖 5 分钟盘中数据，日K无法忠实回测；
  - 本地 min5.duckdb 只保留近 15 自然日，历史样本有限；
  - 因此先由 T0MonitorThread 把每次触发落库到 state/t0_signal_events.jsonl，
    积累样本后用本脚本按因子分组统计前向收益，验证哪些维度有效，再定权重。

样本持久化（重要）：
  min5.duckdb 15 天滚动清理，若只做即时汇总，超过 15 天的样本永久丢失。
  本脚本把每条事件的 15/30/60 分钟前向收益标签追加到
  state/t0_event_outcomes.jsonl，之后优先读缓存、只补算新事件/新窗口。
  因此建议每个交易日收盘后跑一次，让样本持续累积而不是滚动快照。

回测口径：
  - 入场价 = 事件记录时的现价（信号触发价）；
  - 前向窗口 = 3/6/12 根 5 分钟 K（约 15/30/60 分钟），不跨交易日；
  - 方向收益 = 买入为涨、卖出为跌（卖出看跌算盈利）；
  - 胜 = 方向收益 ≥ --cost（默认 0.2%，覆盖双边成本 + 最小利润）；
  - 同时统计窗口内 MFE / MAE（最大有利/不利偏移）。

用法:
    py .claude/skills/t0-query/backtest_t0_events.py [--horizon 30] [--file PATH]
                                                    [--min-n 3] [--cost 0.2]
                                                    [--rebuild] [--no-persist]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8")
        except Exception:
            pass

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

from app import min5_local  # noqa: E402
from app.helpers import _detect_market  # noqa: E402
from app.t0_factors import AXIS_LABELS  # noqa: E402

EVENTS_PATH = _ROOT / "state" / "t0_signal_events.jsonl"
OUTCOMES_PATH = _ROOT / "state" / "t0_event_outcomes.jsonl"
OUT_PATH = Path(__file__).resolve().parent / "backtest_t0_result.json"

_HORIZON_BARS = {15: 3, 30: 6, 60: 12}
_ALL_HORIZONS = (15, 30, 60)

# 与 app/min5_local._RETENTION_DAYS 对齐：超过该天数的 5 分钟数据已被清理
_RETENTION_DAYS = 15

# 样本充分性门槛：低于这些值前不要据此调 t0_monitor 评分权重
_MIN_TRADING_DAYS = 20   # 需跨 ≥2 种行情 regime，约一个自然月
_MIN_EVENTS = 2000       # 原始事件数，把基准胜率压到 ±3-4pp
_MIN_BUCKET_N = 150      # 关键子组样本数，才够 ±8pp
_SMALL_N = 50            # 低于此值的桶视为小样本，结论不可靠


# --------------------------------------------------------------- 统计工具

def wilson_ci(wins: int, n: int, z: float = 1.96):
    """二项胜率的 Wilson 95% 置信区间，返回 (低, 高)，单位 %。"""
    if n <= 0:
        return (0.0, 0.0)
    p = wins / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, (center - half) * 100), min(100.0, (center + half) * 100))


def win_ci_half(wins: int, n: int) -> float:
    """Wilson 95% 区间半宽（pp），用于表格展示。"""
    lo, hi = wilson_ci(wins, n)
    return (hi - lo) / 2


# --------------------------------------------------------------- 键与装载

def event_key(ev: dict) -> str:
    return f"{ev.get('code')}|{ev.get('signal_type')}|{float(ev.get('event_ts', 0)):.3f}"


def outcome_key(ev: dict, horizon: int) -> str:
    return f"{event_key(ev)}|{horizon}"


def load_events(path: Path) -> List[dict]:
    if not path.exists():
        return []
    out, seen = [], set()
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            key = event_key(ev)
            if key in seen:  # 同一事件重复落库时去重
                continue
            seen.add(key)
            out.append(ev)
    return out


def load_outcomes(path: Path) -> Dict[str, dict]:
    """读已持久化的收益标签，按 outcome_key 去重（先写先赢，结果确定性）。"""
    if not path.exists():
        return {}
    out = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            key = rec.get("key")
            if key and key not in out:
                out[key] = rec
    return out


# --------------------------------------------------------------- 单事件回测

def _bar_dt(bar) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(bar.date))
    except Exception:
        return None


def _load_bars(code: str) -> Optional[list]:
    market = _detect_market(code)
    return min5_local.read_history(code, market)


def evaluate_event(ev: dict, bars: list, horizon_bars: int) -> Optional[dict]:
    """计算该事件在给定前向窗口的收益；数据不足返回 None。"""
    ev_dt = datetime.fromtimestamp(float(ev["event_ts"]))
    price = float(ev.get("price") or 0)
    if price <= 0:
        return None

    # 定位入场后的第一根 bar（事件发生在 bar 之间时取下一根）
    idx = None
    for i, b in enumerate(bars):
        dt = _bar_dt(b)
        if dt and dt >= ev_dt:
            idx = i
            break
    if idx is None or idx + horizon_bars >= len(bars):
        return None

    ev_date = ev_dt.strftime("%Y-%m-%d")
    window = bars[idx: idx + horizon_bars + 1]
    # 前向窗口不跨交易日（避免隔夜跳空污染日内做T统计）
    if any((_bar_dt(b) or ev_dt).strftime("%Y-%m-%d") != ev_date for b in window):
        return None

    fwd_close = float(window[-1].close or 0)
    if fwd_close <= 0:
        return None

    is_buy = ev.get("signal_type") == "buy"
    raw_ret = (fwd_close - price) / price * 100
    dir_ret = raw_ret if is_buy else -raw_ret

    highs = [float(b.high) for b in window if b.high]
    lows = [float(b.low) for b in window if b.low]
    if highs and lows:
        if is_buy:
            mfe = (max(highs) - price) / price * 100
            mae = (min(lows) - price) / price * 100
        else:
            mfe = (price - min(lows)) / price * 100
            mae = (price - max(highs)) / price * 100
    else:
        mfe = mae = dir_ret

    return {
        "dir_ret": round(dir_ret, 3),
        "mfe": round(mfe, 3),
        "mae": round(mae, 3),
        "fwd_close": round(fwd_close, 4),
    }


def _event_expired(ev: dict) -> bool:
    """事件日期早于 min5 保留窗口 → 后续无法再补算，标记过期避免反复重试。"""
    try:
        ev_date = datetime.fromisoformat(str(ev.get("date"))).date()
    except Exception:
        return False
    return ev_date < (_dt.date.today() - timedelta(days=_RETENTION_DAYS))


def _build_outcome(ev: dict, horizon: int, metrics: Optional[dict]) -> dict:
    """构造一行持久化记录：成功标签或过期标记。"""
    rec = {
        "key": outcome_key(ev, horizon),
        "event_key": event_key(ev),
        "code": ev.get("code"),
        "name": ev.get("name"),
        "signal_type": ev.get("signal_type"),
        "date": ev.get("date"),
        "time": ev.get("time"),
        "event_ts": ev.get("event_ts"),
        "horizon_min": horizon,
        "price": ev.get("price"),
        # 因子字段一起持久化：事件日志将来若被清理，回测仍可分组
        "resonance_count": ev.get("resonance_count"),
        "resonance_axes": ev.get("resonance_axes"),
        "prob": ev.get("prob"),
        "risk_reward": ev.get("risk_reward"),
        "trend_direction": ev.get("trend_direction"),
        "conflict": ev.get("conflict"),
        "bb_signal": ev.get("bb_signal"),
        "labeled_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if metrics is None:
        rec["status"] = "expired"
    else:
        rec["status"] = "ok"
        rec.update(metrics)
    return rec


# --------------------------------------------------------------- 分桶统计

def _res_bucket(v) -> str:
    if v is None:
        return "未知"
    v = int(v)
    if v <= 1:
        return "0-1"
    return {2: "2", 3: "3"}.get(v, "4+")


def _prob_bucket(v) -> str:
    if v is None:
        return "未知"
    v = int(v)
    if v < 30:
        return "<30"
    if v < 50:
        return "30-49"
    if v < 70:
        return "50-69"
    return "70+"


def _rr_bucket(v) -> str:
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return "未知"
    if v < 1:
        return "<1"
    if v < 2:
        return "1-2"
    if v < 4:
        return "2-4"
    return "4+"


def _trend_bucket(r: dict) -> str:
    td = r.get("trend_direction")
    st = r.get("signal_type")
    if td is None or st is None:
        return "未知"
    want = 1 if st == "buy" else -1
    if td == want:
        return "顺势"
    if td == 0:
        return "中性/不足"
    return "逆势"


GROUPS = [
    ("多重共振", lambda r: _res_bucket(r.get("resonance_count")),
     ["0-1", "2", "3", "4+"]),
    ("条件满足度", lambda r: _prob_bucket(r.get("prob")),
     ["<30", "30-49", "50-69", "70+"]),
    ("盈亏比 RR", lambda r: _rr_bucket(r.get("risk_reward")),
     ["<1", "1-2", "2-4", "4+"]),
    ("15min趋势", _trend_bucket, ["顺势", "中性/不足", "逆势"]),
    ("多空分歧", lambda r: "是" if r.get("conflict") else "否", ["是", "否"]),
    ("信号方向", lambda r: "买入" if r.get("signal_type") == "buy" else "卖出",
     ["买入", "卖出"]),
    ("布林位置", lambda r: r.get("bb_signal") or "—",
     ["触及上轨", "上轨", "偏强", "中性", "偏弱", "下轨", "触及下轨", "—"]),
] + [
    (f"轴·{label}",
     (lambda ax: (lambda r: "确认" if (r.get("resonance_axes") or {}).get(ax) else "未确认"))(ax),
     ["确认", "未确认"])
    for ax, label in AXIS_LABELS.items()
]


def bucket_stats(rows: List[dict], key_fn, order: List[str],
                 min_n: int, cost: float) -> List[dict]:
    buckets: Dict[str, List[dict]] = {}
    for r in rows:
        buckets.setdefault(key_fn(r), []).append(r)
    out = []
    for key in order:
        items = buckets.get(key)
        if not items or len(items) < min_n:
            continue
        rets = [x["dir_ret"] for x in items]
        wins = sum(1 for x in items if x["dir_ret"] >= cost)
        out.append({
            "bucket": key,
            "n": len(items),
            "win_rate": round(wins / len(items) * 100, 1),
            "ci": round(win_ci_half(wins, len(items)), 1),
            "small": len(items) < _SMALL_N,
            "avg_ret": round(statistics.mean(rets), 3),
            "med_ret": round(statistics.median(rets), 3),
            "avg_mfe": round(statistics.mean([x["mfe"] for x in items]), 3),
            "avg_mae": round(statistics.mean([x["mae"] for x in items]), 3),
        })
    return out


# --------------------------------------------------------------- 输出

def print_baseline(rows: List[dict], horizon: int, cost: float) -> None:
    print(f"\n[基准] 前向 {horizon} 分钟，样本 {len(rows)}")
    if not rows:
        print("  暂无可用样本")
        return
    rets = [r["dir_ret"] for r in rows]
    wins = sum(1 for r in rows if r["dir_ret"] >= cost)
    lo, hi = wilson_ci(wins, len(rows))
    print(f"  胜率 {wins / len(rows) * 100:.1f}%（95%CI {lo:.1f}~{hi:.1f}%）"
          f" | 平均方向收益 {statistics.mean(rets):+.3f}%"
          f" | 中位 {statistics.median(rets):+.3f}%"
          f" | 平均MFE {statistics.mean([r['mfe'] for r in rows]):+.3f}%"
          f" | 平均MAE {statistics.mean([r['mae'] for r in rows]):+.3f}%")
    for st, label in (("buy", "买入"), ("sell", "卖出")):
        sub = [r for r in rows if r["signal_type"] == st]
        if sub:
            w = sum(1 for r in sub if r["dir_ret"] >= cost)
            l, h = wilson_ci(w, len(sub))
            print(f"    {label}: n={len(sub)}"
                  f" 胜率{w / len(sub) * 100:.1f}%（95%CI {l:.1f}~{h:.1f}%）"
                  f" 平均{statistics.mean([r['dir_ret'] for r in sub]):+.3f}%")


def print_coverage(rows: List[dict], events: int, cost: float) -> tuple:
    """按交易日拆分样本，暴露 regime 依赖；返回 (交易日数, 各日子样本)。"""
    by_date: Dict[str, List[dict]] = {}
    for r in rows:
        by_date.setdefault(str(r.get("date") or "?"), []).append(r)
    dates = sorted(by_date)
    print(f"\n[样本覆盖] {len(dates)} 个交易日 / {len(rows)} 个可用样本 / 原始事件 {events} 条")
    print(f"    {'日期':<12}{'n':>5}{'胜率%':>8}{'95%CI':>15}{'平均收益%':>11}")
    for d in dates:
        items = by_date[d]
        w = sum(1 for x in items if x["dir_ret"] >= cost)
        lo, hi = wilson_ci(w, len(items))
        print(f"    {d:<12}{len(items):>5}{w / len(items) * 100:>8.1f}"
              f"{lo:>7.1f}~{hi:<7.1f}"
              f"{statistics.mean([x['dir_ret'] for x in items]):>11.3f}")
    return len(dates), by_date


def print_sufficiency(rows: List[dict], events: int, trading_days: int,
                      bucket_tables: Dict[str, List[dict]]) -> dict:
    """对照样本门槛给出「够不够调权重」的明确结论。"""
    n = len(rows)
    day_ok = trading_days >= _MIN_TRADING_DAYS
    ev_ok = events >= _MIN_EVENTS
    # 关键子组：真正要拿来下结论的高价值桶必须各自够量——
    # 共振 4+（信号质量）与满足度 70+（概率门槛）。密集桶（3 / 50-69）够量无意义。
    required = [("多重共振", "4+"), ("条件满足度", "70+")]
    key_buckets, missing = [], []
    for title, bucket in required:
        match = next((b for b in bucket_tables.get(title, []) if b["bucket"] == bucket), None)
        if match and match["n"] >= _MIN_BUCKET_N:
            key_buckets.append(f"{title}·{bucket}(n={match['n']})")
        else:
            have = match["n"] if match else 0
            missing.append(f"{title}·{bucket}(n={have})")
    sub_ok = not missing
    ok = day_ok and ev_ok and sub_ok

    mark = lambda c: "✅" if c else "❌"  # noqa: E731
    print("\n[样本充分性]")
    print(f"    {mark(day_ok)} 交易日 {trading_days}/{_MIN_TRADING_DAYS}"
          f"（需跨 ≥2 种行情 regime）")
    print(f"    {mark(ev_ok)} 原始事件 {events}/{_MIN_EVENTS}")
    if sub_ok:
        print(f"    ✅ 关键子组够量: {', '.join(key_buckets)}")
    else:
        print(f"    ❌ 关键子组未达 n≥{_MIN_BUCKET_N}: {', '.join(missing)}")
    if ok:
        print("    结论: 样本基本够，可开始评估因子权重调整")
    else:
        print("    结论: 样本不足，勿据此调 t0_monitor 评分权重（继续每日收盘后跑）")
    return {
        "sufficient": ok,
        "trading_days": trading_days,
        "trading_days_ok": day_ok,
        "events": events,
        "events_ok": ev_ok,
        "key_bucket_ok": sub_ok,
        "key_buckets": key_buckets,
        "key_buckets_missing": missing,
    }


def print_bucket_tables(rows: List[dict], min_n: int, cost: float) -> Dict[str, List[dict]]:
    print("\n[因子分组] 胜率 ±95%CI / 平均方向收益（⚠ = n<50 小样本，结论不可靠）")
    tables: Dict[str, List[dict]] = {}
    for title, key_fn, order in GROUPS:
        print(f"\n  {title}")
        print(f"    {'分组':<10}{'n':>5}{'胜率%':>8}{'±pp':>6}{'平均收益%':>10}"
              f"{'中位%':>9}{'MFE%':>8}{'MAE%':>8}")
        any_row = False
        stats = bucket_stats(rows, key_fn, order, min_n, cost)
        tables[title] = stats
        for b in stats:
            any_row = True
            flag = "⚠" if b["small"] else " "
            print(f"    {b['bucket']:<10}{b['n']:>5}{flag}{b['win_rate']:>7.1f}"
                  f"{b['ci']:>6.1f}{b['avg_ret']:>10.3f}{b['med_ret']:>9.3f}"
                  f"{b['avg_mfe']:>8.3f}{b['avg_mae']:>8.3f}")
        if not any_row:
            print("    （样本不足，跳过）")
    return tables


def main() -> None:
    ap = argparse.ArgumentParser(description="做T信号事件因子回测")
    ap.add_argument("--file", default=str(EVENTS_PATH), help="事件 jsonl 路径")
    ap.add_argument("--outcomes", default=str(OUTCOMES_PATH), help="收益标签缓存路径")
    ap.add_argument("--horizon", type=int, default=30, choices=list(_ALL_HORIZONS),
                    help="报告用前向窗口（分钟），默认 30；15/30/60 标签都会持久化")
    ap.add_argument("--cost", type=float, default=0.2,
                    help="胜率门槛：方向收益≥该值算胜，默认 0.2%%")
    ap.add_argument("--min-n", type=int, default=3, help="分桶最少样本数，默认 3")
    ap.add_argument("--rebuild", action="store_true",
                    help="忽略已有标签缓存，重新计算（结果仍会写回缓存）")
    ap.add_argument("--no-persist", action="store_true", help="只回测，不写收益标签缓存")
    ap.add_argument("--json", action="store_true", help="额外提示 JSON 结果路径")
    args = ap.parse_args()

    events = load_events(Path(args.file))
    if not events:
        print(f"暂无信号事件：{args.file}")
        print("事件由做T监控线程（T0MonitorThread）在信号触发时追加，需先重启监控开始积累。")
        return

    outcomes_path = Path(args.outcomes)
    stored = {} if args.rebuild else load_outcomes(outcomes_path)

    bars_cache: Dict[str, Optional[list]] = {}
    new_records: List[dict] = []
    stats = {"cached": 0, "computed": 0, "expired": 0,
             "no_bars": 0, "pending": 0}

    for ev in events:
        code = ev.get("code")
        if not code:
            continue
        need_any = any(outcome_key(ev, h) not in stored for h in _ALL_HORIZONS)
        if not need_any:
            stats["cached"] += len(_ALL_HORIZONS)
            continue

        if code not in bars_cache:
            bars_cache[code] = _load_bars(code)
        bars = bars_cache[code]

        for h in _ALL_HORIZONS:
            k = outcome_key(ev, h)
            if k in stored:
                continue
            if not bars:
                # 无该标的 K 线（如港股/指数）且已超出保留窗口 → 标记过期，避免永久重试
                if _event_expired(ev):
                    new_records.append(_build_outcome(ev, h, None))
                    stats["expired"] += 1
                else:
                    stats["no_bars"] += 1
                continue
            metrics = evaluate_event(ev, bars, _HORIZON_BARS[h])
            if metrics is None:
                # 数据还没走到（尾盘事件等次日）→ 下次再算；超出保留窗口 → 标记过期
                if _event_expired(ev):
                    new_records.append(_build_outcome(ev, h, None))
                    stats["expired"] += 1
                else:
                    stats["pending"] += 1
                continue
            new_records.append(_build_outcome(ev, h, metrics))
            stats["computed"] += 1

    if new_records and not args.no_persist:
        try:
            outcomes_path.parent.mkdir(parents=True, exist_ok=True)
            with open(outcomes_path, "a", encoding="utf-8") as f:
                for rec in new_records:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:
            print(f"写收益标签缓存失败: {e}")

    # 合并缓存 + 本次新算（同日重跑时以缓存为准）
    merged: Dict[str, dict] = dict(stored)
    for rec in new_records:
        merged.setdefault(rec["key"], rec)

    horizon = args.horizon
    rows = [r for r in merged.values()
            if r.get("horizon_min") == horizon and r.get("status") == "ok"]

    print(f"事件 {len(events)} 条 | 已缓存标签 {stats['cached']} | "
          f"本次新算 {stats['computed']} | 待补窗口 {stats['pending']} | "
          f"无K线 {stats['no_bars']} | 已过期 {stats['expired']}")
    print(f"报告窗口 {horizon} 分钟，可用样本 {len(rows)}"
          f"（标签缓存：{outcomes_path.name}）")
    if not rows:
        print("（min5.duckdb 仅保留近 15 自然日；尾盘事件需次日收盘后再跑一次）")
        return

    print_baseline(rows, horizon, args.cost)
    trading_days, _by_date = print_coverage(rows, len(events), args.cost)
    bucket_tables = print_bucket_tables(rows, args.min_n, args.cost)
    sufficiency = print_sufficiency(rows, len(events), trading_days, bucket_tables)

    base_wins = sum(1 for r in rows if r["dir_ret"] >= args.cost)
    base_lo, base_hi = wilson_ci(base_wins, len(rows))
    result = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "horizon_min": horizon,
        "cost_pct": args.cost,
        "events": len(events),
        "samples": len(rows),
        "trading_days": trading_days,
        "sufficiency": sufficiency,
        "label_stats": stats,
        "baseline": {
            "n": len(rows),
            "win_rate": round(base_wins / len(rows) * 100, 1),
            "win_ci95": [round(base_lo, 1), round(base_hi, 1)],
            "avg_ret": round(statistics.mean([r["dir_ret"] for r in rows]), 3),
            "med_ret": round(statistics.median([r["dir_ret"] for r in rows]), 3),
        },
        "buckets": bucket_tables,
    }
    try:
        with open(OUT_PATH, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        if args.json:
            print(f"\n结果已写入 {OUT_PATH}")
    except Exception as e:
        print(f"\n写结果失败: {e}")


if __name__ == "__main__":
    main()
