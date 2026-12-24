#!/usr/bin/env python3
"""候选面板 P1 描述性评估（见 INTRADAY_PANEL_REWEIGHTING_PLAN.md §3 / §6）。

读 data/intraday_panel.duckdb 的 candidate_panel + candidate_outcomes（status='ok'），
对全量候选（含未触发）和已触发信号做**描述性**分桶统计：
  - 原始前向收益（raw，不打方向）：全候选按因子分桶 —— 看「被过滤掉的候选里哪些特征有效」；
  - 方向收益（已触发信号按 kind 语义定方向：t0 buy/sell、top→sell、bottom→buy）：
    分桶 + 对照「全候选同方向」基线；
  - 时间衰减权重 w=exp(-Δt/τ)（Δt 按交易日序号差）与不加权**同时报告**，
    n_eff 按 Kish 公式；按日 block bootstrap 给加权胜率/均值 95% CI。

P1 只做观察、**不调参**（改任何权重/阈值至少等 P2/P3，见设计文档门槛）。

用法:
    py tools/eval_candidate_panel.py                     # 全部 kind，30min，τ=40
    py tools/eval_candidate_panel.py --kind t0 --horizon 30 --tau 20
    py tools/eval_candidate_panel.py --days 20 --bootstrap 300 --min-n 50
    py tools/eval_candidate_panel.py --out state/panel_eval_result.json
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import statistics
import sys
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

DEFAULT_OUT = _ROOT / "state" / "panel_eval_result.json"


# --------------------------------------------------------------- 分桶工具

def _prob_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "未知"
    if v < 30:
        return "<30"
    if v < 50:
        return "30-49"
    if v < 70:
        return "50-69"
    return "70+"


def _rr_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "未知"
    if v < 1:
        return "<1"
    if v < 2:
        return "1-2"
    if v < 4:
        return "2-4"
    return "4+"


def _res_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "未知"
    if v <= 1:
        return "0-1"
    return {2: "2", 3: "3"}.get(v, "4+")


def _count_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "未知"
    if v <= 0:
        return "0"
    if v <= 2:
        return "1-2"
    if v <= 4:
        return "3-4"
    return "5+"


def _vol_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "未知"
    if v <= 0:
        return "0"
    if v == 1:
        return "1"
    return "2+"


def _confluence_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "未知"
    if v <= 0:
        return "0"
    if v == 1:
        return "1"
    return "2+"


def _bool_bucket(v) -> str:
    if v is None:
        return "未知"
    return "是" if v else "否"


def _gap_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "未知"
    if v > 0.3:
        return "高开"
    if v < -0.3:
        return "低开"
    return "平开"


def _retrace_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "未知"
    if v <= -1.0:
        return "≥1%回撤"
    if v <= -0.5:
        return "0.5-1%"
    if v < 0:
        return "<0.5%"
    return "无回撤"


def _rebound_bucket(v) -> str:
    if v is None:
        return "未知"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "未知"
    if v >= 2:
        return "≥2%"
    if v >= 1:
        return "1-2%"
    if v > 0:
        return "0-1%"
    return "≤0"


def _trend_bucket(v) -> str:
    if v is None:
        return "未知"
    if v == 1:
        return "多头"
    if v == -1:
        return "空头"
    return "缠绕/不足"


def _time_bucket(t: str) -> str:
    t = str(t or "")
    try:
        hm = int(t[:2]) * 60 + int(t[3:5])
    except (ValueError, IndexError):
        return "未知"
    if hm < 10 * 60 + 30:
        return "早盘"
    if hm < 13 * 60 + 30:
        return "盘中"
    if hm < 14 * 60 + 30:
        return "午后"
    return "尾盘"


# --------------------------------------------------------------- 数据读取

def load_panel(db_path=None, horizon: int = 30, days: int = 0) -> list[dict]:
    """读候选面板 + 已标 ok 的前向收益，返回行 dict 列表（已解 JSON features）。"""
    path = Path(db_path) if db_path else intraday_panel._db_path()
    if not path.exists():
        return []
    try:
        import duckdb
    except Exception:
        return []
    try:
        con = duckdb.connect(str(path), read_only=True)
        try:
            cols = ("p.kind, p.code, p.name, p.bar_key, p.date, p.time, p.ts, "
                    "p.price, p.signal, p.label, p.applicable, p.features, "
                    "p.factor_version, "
                    "o.fwd_ret_15, o.fwd_ret_30, o.fwd_ret_60, o.mfe_30, o.mae_30")
            sql = (
                f"SELECT {cols} FROM candidate_panel p "
                "JOIN candidate_outcomes o "
                "  ON o.kind = p.kind AND o.code = p.code AND o.bar_key = p.bar_key "
                "WHERE o.status = 'ok'"
            )
            cutoff = None
            if days and days > 0:
                cutoff = (_dt.date.today() - _dt.timedelta(days=days)).isoformat()
                sql += " AND p.date >= ?"
                raw_rows = con.execute(sql, [cutoff]).fetchall()
            else:
                raw_rows = con.execute(sql).fetchall()
        finally:
            con.close()
    except Exception as e:
        print(f"[读取] 候选面板读取失败: {e}")
        return []

    out = []
    for r in raw_rows:
        fwd = {15: r[13], 30: r[14], 60: r[15]}
        raw = fwd.get(horizon)
        if raw is None:
            continue
        feats = r[11]
        if isinstance(feats, str):
            try:
                feats = json.loads(feats)
            except Exception:
                feats = {}
        elif not isinstance(feats, dict):
            feats = {}
        out.append({
            "kind": r[0], "code": r[1], "name": r[2], "bar_key": r[3],
            "date": r[4], "time": r[5], "price": r[7], "signal": r[8] or "none",
            "label": r[9] or "", "applicable": bool(r[10]),
            "f": feats, "factor_version": r[12],
            "raw": float(raw), "mfe_raw": r[16], "mae_raw": r[17],
        })
    return out


# --------------------------------------------------------------- 加权统计

def _weight(rank: int, d_max: int, tau: float) -> float:
    gap = max(0, d_max - rank)
    return math.exp(-gap / max(tau, 1e-6))


def _weighted_median(pairs: list[tuple[float, float]]) -> float:
    """pairs = [(value, weight)] → 加权中位数。"""
    if not pairs:
        return 0.0
    pairs = sorted(pairs, key=lambda x: x[0])
    total = sum(w for _, w in pairs)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= total / 2:
            return v
    return pairs[-1][0]


def _boot_ci(items_w: list[tuple[dict, float]], cost: float,
             n_boot: int, seed: int = 42):
    """按日 block bootstrap（保留日内相关性）给加权胜率/均值 95% CI（单位 % 与原生单位）。"""
    days = len({it["date"] for it, _ in items_w})
    if n_boot <= 0 or days < 3:
        return None
    import random

    by_day: dict[str, list[float]] = {}
    for it, w in items_w:
        rec = by_day.setdefault(it["date"], [0.0, 0.0, 0.0])
        rec[0] += w                                # Σw
        rec[1] += w * it["v"]                      # Σw·ret
        rec[2] += w * (1.0 if it["v"] >= cost else 0.0)  # Σw·win
    agg = list(by_day.values())
    n = len(agg)
    rng = random.Random(seed)
    wins, means = [], []
    for _ in range(n_boot):
        sw = sn = swin = 0.0
        for _ in range(n):
            a = agg[rng.randrange(n)]
            sw += a[0]
            sn += a[1]
            swin += a[2]
        if sw > 0:
            means.append(sn / sw)
            wins.append(swin / sw * 100.0)
    if not wins:
        return None
    wins.sort()
    means.sort()

    def _pct(arr, p):
        idx = int(p * (len(arr) - 1))
        return arr[max(0, min(len(arr) - 1, idx))]

    return {
        "win_lo": _pct(wins, 0.025), "win_hi": _pct(wins, 0.975),
        "mean_lo": _pct(means, 0.025), "mean_hi": _pct(means, 0.975),
    }


def evaluate_items(items: list[dict], tau: float, cost: float, d_max: int,
                   n_boot: int = 500, seed: int = 42) -> dict:
    """对一组候选行算加权/不加权统计 + 按日 bootstrap。items 含 date/rank/v/mfe/mae。"""
    items = [it for it in items if it.get("v") is not None]
    if not items:
        return {"n": 0}

    ws = [_weight(it["rank"], d_max, tau) for it in items]
    pairs = list(zip(items, ws))
    W = sum(ws)
    sum_w2 = sum(w * w for w in ws)
    n_eff = (W * W / sum_w2) if sum_w2 > 0 else 0.0

    vals = [it["v"] for it in items]
    wins_u = sum(1 for v in vals if v >= cost)
    mfes_u = [it["mfe"] for it in items if it.get("mfe") is not None]
    maes_u = [it["mae"] for it in items if it.get("mae") is not None]

    win_w = sum(w for it, w in pairs if it["v"] >= cost) / W * 100 if W > 0 else 0.0
    mean_w = sum(w * it["v"] for it, w in pairs) / W if W > 0 else 0.0
    med_w = _weighted_median([(it["v"], w) for it, w in pairs])
    mfe_w = (sum(w * it["mfe"] for it, w in pairs if it.get("mfe") is not None)
             / sum(w for it, w in pairs if it.get("mfe") is not None)
             if any(it.get("mfe") is not None for it in items) else None)
    mae_w = (sum(w * it["mae"] for it, w in pairs if it.get("mae") is not None)
             / sum(w for it, w in pairs if it.get("mae") is not None)
             if any(it.get("mae") is not None for it in items) else None)

    return {
        "n": len(items),
        "days": len({it["date"] for it in items}),
        "n_eff": round(n_eff, 1),
        "win_w": round(win_w, 1),
        "win_u": round(wins_u / len(items) * 100, 1),
        "mean_w": round(mean_w, 3),
        "mean_u": round(statistics.mean(vals), 3),
        "median_w": round(med_w, 3),
        "median_u": round(statistics.median(vals), 3),
        "mfe_w": round(mfe_w, 3) if mfe_w is not None else None,
        "mae_w": round(mae_w, 3) if mae_w is not None else None,
        "ci": _boot_ci(pairs, cost, n_boot, seed),
    }


# --------------------------------------------------------------- 分桶定义

def _mk_item(r: dict, v: float, direction: int = 0) -> dict:
    """构造评估 item。direction=-1 时把 MFE/MAE 翻转为做空口径。"""
    mfe, mae = r.get("mfe_raw"), r.get("mae_raw")
    if direction < 0:
        mfe, mae = (-mae if mae is not None else None,
                    -mfe if mfe is not None else None)
    return {"date": r["date"], "rank": r["rank"], "v": v, "mfe": mfe, "mae": mae}


def _direction_of(r: dict) -> int:
    """已触发信号的看涨方向：+1 看多（buy/bottom）/ -1 看空（sell/top）/ 0 未触发。"""
    kind, sig = r["kind"], r["signal"]
    if sig in ("none", "", None):
        return 0
    if kind == "t0":
        return 1 if sig == "buy" else (-1 if sig == "sell" else 0)
    if kind == "top":
        return -1
    if kind == "bottom":
        return 1
    return 0


def _t0_all_groups():
    return [
        ("候选结果", lambda r: r["label"],
         ["signal", "rr_filter_buy", "rr_filter_sell", "cooldown", "narrow_range",
          "low_amplitude", "no_amplitude", "no_sr", "no_price", "no_signal"]),
        ("买入条件满足度", lambda r: _prob_bucket(r["f"].get("buy_prob")),
         ["<30", "30-49", "50-69", "70+", "未知"]),
        ("卖出条件满足度", lambda r: _prob_bucket(r["f"].get("sell_prob")),
         ["<30", "30-49", "50-69", "70+", "未知"]),
        ("买入条件数", lambda r: _count_bucket(r["f"].get("buy_count")),
         ["0", "1-2", "3-4", "5+", "未知"]),
        ("卖出条件数", lambda r: _count_bucket(r["f"].get("sell_count")),
         ["0", "1-2", "3-4", "5+", "未知"]),
        ("买入RR", lambda r: _rr_bucket(r["f"].get("risk_reward")),
         ["<1", "1-2", "2-4", "4+", "未知"]),
        ("卖出RR", lambda r: _rr_bucket(r["f"].get("sell_risk_reward")),
         ["<1", "1-2", "2-4", "4+", "未知"]),
        ("15min趋势", lambda r: _trend_bucket(r["f"].get("trend_direction")),
         ["多头", "空头", "缠绕/不足", "未知"]),
        ("5min均线", lambda r: r["f"].get("ma_align") or "未知", []),
        ("布林信号", lambda r: r["f"].get("bb_signal") or "未知", []),
        ("布林挤压", lambda r: _bool_bucket(r["f"].get("bb_squeeze")),
         ["是", "否", "未知"]),
        ("多重共振", lambda r: _res_bucket(r["f"].get("resonance_count")),
         ["0-1", "2", "3", "4+", "未知"]),
        ("放量滞涨", lambda r: _vol_bucket(r["f"].get("vol_stagflation_count")),
         ["0", "1", "2+", "未知"]),
        ("放量止跌", lambda r: _vol_bucket(r["f"].get("vol_absorption_count")),
         ["0", "1", "2+", "未知"]),
        ("支撑共振", lambda r: _confluence_bucket(r["f"].get("sup_confluence")),
         ["0", "1", "2+", "未知"]),
        ("压力共振", lambda r: _confluence_bucket(r["f"].get("res_confluence")),
         ["0", "1", "2+", "未知"]),
        ("时段", lambda r: _time_bucket(r["time"]),
         ["早盘", "盘中", "午后", "尾盘", "未知"]),
    ]


def _t0_triggered_groups():
    return [
        ("信号方向", lambda r: "买入" if r["signal"] == "buy" else "卖出", ["买入", "卖出"]),
        ("触发侧满足度",
         lambda r: _prob_bucket(r["f"].get("buy_prob" if r["signal"] == "buy" else "sell_prob")),
         ["<30", "30-49", "50-69", "70+", "未知"]),
        ("多重共振", lambda r: _res_bucket(r["f"].get("resonance_count")),
         ["0-1", "2", "3", "4+", "未知"]),
        ("15min趋势", _trend_relation_bucket, ["顺势", "逆势", "中性/不足", "未知"]),
        ("布林信号", lambda r: r["f"].get("bb_signal") or "未知", []),
        ("时段", lambda r: _time_bucket(r["time"]),
         ["早盘", "盘中", "午后", "尾盘", "未知"]),
    ]


def _trend_relation_bucket(r: dict) -> str:
    td = r["f"].get("trend_direction")
    if td is None:
        return "未知"
    want = 1 if r["signal"] == "buy" else -1
    if td == want:
        return "顺势"
    if td == 0:
        return "中性/不足"
    return "逆势"


def _level_bucket(r: dict) -> str:
    return r["signal"] if r["signal"] not in ("", None) else "none"


def _top_all_groups():
    return [
        ("等级", _level_bucket, ["none", "L1", "L2", "L3"]),
        ("适用性", lambda r: _bool_bucket(r["applicable"]), ["是", "否"]),
        ("开盘缺口", lambda r: _gap_bucket(r["f"].get("gap_pct")),
         ["高开", "平开", "低开", "未知"]),
        ("距高回撤", lambda r: _retrace_bucket(r["f"].get("retrace_pct")),
         ["≥1%回撤", "0.5-1%", "<0.5%", "无回撤", "未知"]),
        ("缩量", lambda r: _bool_bucket(r["f"].get("vol_shrink")), ["是", "否", "未知"]),
        ("时段", lambda r: _time_bucket(r["time"]),
         ["早盘", "盘中", "午后", "尾盘", "未知"]),
    ]


def _top_triggered_groups():
    return [
        ("等级", _level_bucket, ["L1", "L2", "L3"]),
        ("开盘缺口", lambda r: _gap_bucket(r["f"].get("gap_pct")),
         ["高开", "平开", "低开", "未知"]),
        ("距高回撤", lambda r: _retrace_bucket(r["f"].get("retrace_pct")),
         ["≥1%回撤", "0.5-1%", "<0.5%", "无回撤", "未知"]),
        ("缩量", lambda r: _bool_bucket(r["f"].get("vol_shrink")), ["是", "否", "未知"]),
        ("时段", lambda r: _time_bucket(r["time"]),
         ["早盘", "盘中", "午后", "尾盘", "未知"]),
    ]


def _bottom_all_groups():
    return [
        ("等级", _level_bucket, ["none", "B1", "B2", "B3"]),
        ("适用性", lambda r: _bool_bucket(r["applicable"]), ["是", "否"]),
        ("开盘缺口", lambda r: _gap_bucket(r["f"].get("gap_pct")),
         ["高开", "平开", "低开", "未知"]),
        ("低点反弹", lambda r: _rebound_bucket(r["f"].get("rebound_pct")),
         ["≥2%", "1-2%", "0-1%", "≤0", "未知"]),
        ("缩量", lambda r: _bool_bucket(r["f"].get("vol_shrink")), ["是", "否", "未知"]),
        ("空间充足", lambda r: _bool_bucket(r["f"].get("space_ok")), ["是", "否", "未知"]),
        ("盈亏比RR", lambda r: _rr_bucket(r["f"].get("rr")),
         ["<1", "1-2", "2-4", "4+", "未知"]),
        ("时段", lambda r: _time_bucket(r["time"]),
         ["早盘", "盘中", "午后", "尾盘", "未知"]),
    ]


def _bottom_triggered_groups():
    return [
        ("等级", _level_bucket, ["B1", "B2", "B3"]),
        ("开盘缺口", lambda r: _gap_bucket(r["f"].get("gap_pct")),
         ["高开", "平开", "低开", "未知"]),
        ("低点反弹", lambda r: _rebound_bucket(r["f"].get("rebound_pct")),
         ["≥2%", "1-2%", "0-1%", "≤0", "未知"]),
        ("空间充足", lambda r: _bool_bucket(r["f"].get("space_ok")), ["是", "否", "未知"]),
        ("盈亏比RR", lambda r: _rr_bucket(r["f"].get("rr")),
         ["<1", "1-2", "2-4", "4+", "未知"]),
        ("时段", lambda r: _time_bucket(r["time"]),
         ["早盘", "盘中", "午后", "尾盘", "未知"]),
    ]


# --------------------------------------------------------------- 分桶表

def bucket_table(rows: list[dict], groups, value_fn, tau: float, cost: float,
                 d_max: int, min_n: int, n_boot: int, seed: int = 42) -> list[dict]:
    """按 groups 逐维度分桶评估。value_fn(r) -> (v, direction) 或 None（跳过该行）。"""
    prepared = []
    for r in rows:
        got = value_fn(r)
        if got is None:
            continue
        v, direction = got
        if v is None:
            continue
        prepared.append((r, v, direction))
    if not prepared:
        return []

    tables = []
    for title, key_fn, order in groups:
        buckets: dict[str, list[dict]] = {}
        for r, v, direction in prepared:
            try:
                k = str(key_fn(r))
            except Exception:
                k = "未知"
            buckets.setdefault(k, []).append(_mk_item(r, v, direction))
        keys = [k for k in order if k in buckets]
        keys += [k for k in buckets if k not in order]
        out_rows = []
        for k in keys:
            stats = evaluate_items(buckets[k], tau, cost, d_max, n_boot, seed)
            if stats.get("n", 0) < min_n:
                continue
            stats["bucket"] = k
            out_rows.append(stats)
        if out_rows:
            tables.append({"title": title, "rows": out_rows})
    return tables


def print_tables(tables: list[dict], tau: float, cost: float = 0.2) -> None:
    for t in tables:
        print(f"\n  {t['title']}")
        print(f"    {'分组':<16}{'n':>7}{'n_eff':>8}{'日':>4}"
              f"{'胜率_w%':>8}{'±pp':>6}{'胜率_u%':>8}"
              f"{'均值_w%':>8}{'均值_u%':>8}{'中位_w%':>8}")
        for r in t["rows"]:
            ci = r.get("ci")
            half = f"{(ci['win_hi'] - ci['win_lo']) / 2:.1f}" if ci else "—"
            warn = "⚠" if r["n"] < 50 else " "
            print(f"    {r['bucket']:<16}{r['n']:>6}{warn}{r['n_eff']:>8.1f}"
                  f"{r['days']:>4}{r['win_w']:>8.1f}{half:>6}"
                  f"{r['win_u']:>8.1f}{r['mean_w']:>8.3f}{r['mean_u']:>8.3f}"
                  f"{r['median_w']:>8.3f}")
    print(f"  （加权 τ={tau:g} 交易日；胜=收益≥{cost:g}%；±pp=按日 block bootstrap 95%CI 半宽；⚠ = n<50 小样本）")


def print_baseline(title: str, stats: dict, tau: float, n_eff_20=None) -> None:
    if not stats or stats.get("n", 0) == 0:
        print(f"  {title}: 无样本")
        return
    ci = stats.get("ci")
    ci_txt = (f" win95CI [{ci['win_lo']:.1f},{ci['win_hi']:.1f}] "
              f"mean95CI [{ci['mean_lo']:.3f},{ci['mean_hi']:.3f}]") if ci else ""
    extra = f" | τ=20 n_eff={n_eff_20:.1f}" if n_eff_20 is not None else ""
    print(f"  {title}: n={stats['n']} 日={stats['days']} n_eff(τ={tau:g})={stats['n_eff']}"
          f"{extra}")
    print(f"    加权: 胜率 {stats['win_w']:.1f}% 均值 {stats['mean_w']:+.3f}% "
          f"中位 {stats['median_w']:+.3f}% | 不加权: 胜率 {stats['win_u']:.1f}% "
          f"均值 {stats['mean_u']:+.3f}%{ci_txt}")


def evaluate_kind(rows: list[dict], kind: str, args, d_max: int) -> dict:
    """评估单个 kind，返回结果 dict（同时打印）。"""
    kind_rows = [r for r in rows if r["kind"] == kind]
    print(f"\n{'═' * 96}")
    print(f"  {kind} 候选面板  |  前向 {args.horizon} 分钟  |  τ={args.tau:g} 交易日  |  "
          f"候选 {len(kind_rows)} 行  |  日期 "
          f"{min((r['date'] for r in kind_rows), default='—')} ~ "
          f"{max((r['date'] for r in kind_rows), default='—')}")
    print(f"{'═' * 96}")
    if not kind_rows:
        print("  （无已标 ok 的候选；先让盯盘积累并在收盘后跑 tools/label_candidate_panel.py）")
        return {}

    # --- 全候选 raw 基准
    raw_items = [_mk_item(r, r["raw"]) for r in kind_rows]
    base_raw = evaluate_items(raw_items, args.tau, args.cost, d_max, args.bootstrap)
    # n_eff 参考 τ=20
    ws20 = [_weight(it["rank"], d_max, 20.0) for it in raw_items]
    W20 = sum(ws20)
    sum20 = sum(w * w for w in ws20)
    n_eff_20 = (W20 * W20 / sum20) if sum20 > 0 else 0.0
    print_baseline(f"[基准] 全候选 raw（{args.horizon}min 原始前向，胜=raw≥{args.cost}%）",
                   base_raw, args.tau, n_eff_20)

    result = {
        "rows": len(kind_rows),
        "baseline_raw": base_raw,
        "tables_raw": [],
        "tables_triggered": [],
        "baseline_dir": None,
    }
    if base_raw["days"] < 20:
        print(f"  ⚠ 仅 {base_raw['days']} 个交易日（设计门槛 ≥20 交易日、跨 ≥2 种 regime）；"
              "以下分桶仅为观察，勿据此调参")

    # --- 全候选 raw 分桶表
    groups_all = {"t0": _t0_all_groups, "top": _top_all_groups,
                  "bottom": _bottom_all_groups}[kind]()
    print(f"\n  ── 全候选 raw 前向 {args.horizon}min 分桶（含未触发；要看的是被过滤候选的特征）")
    tables_raw = bucket_table(
        kind_rows, groups_all, lambda r: (r["raw"], 0),
        args.tau, args.cost, d_max, args.min_n, args.bootstrap)
    print_tables(tables_raw, args.tau, args.cost)
    result["tables_raw"] = tables_raw

    # --- 已触发信号（方向收益）
    trig_rows = [r for r in kind_rows if _direction_of(r) != 0]
    if kind in ("top", "bottom"):
        trig_rows = [r for r in trig_rows if r["applicable"]]
    print(f"\n  ── 已触发信号（方向收益，n={len(trig_rows)}）")
    trig_items = []
    for r in trig_rows:
        d = _direction_of(r)
        trig_items.append(_mk_item(r, d * r["raw"], d))
    base_dir = evaluate_items(trig_items, args.tau, args.cost, d_max, args.bootstrap) \
        if trig_items else {"n": 0}

    # 方向基线：全候选按同方向算（top=全部当卖出；bottom=全部当买入；t0 分别给买入/卖出方向）
    if kind == "top":
        all_sell = [_mk_item(r, -1 * r["raw"], -1) for r in kind_rows]
        print_baseline("[方向基线] 全候选全当卖出(-raw)", evaluate_items(
            all_sell, args.tau, args.cost, d_max, args.bootstrap), args.tau)
    elif kind == "bottom":
        all_buy = [_mk_item(r, 1 * r["raw"], 1) for r in kind_rows]
        print_baseline("[方向基线] 全候选全当买入(+raw)", evaluate_items(
            all_buy, args.tau, args.cost, d_max, args.bootstrap), args.tau)
    else:
        all_buy = [_mk_item(r, r["raw"], 1) for r in kind_rows]
        all_sell = [_mk_item(r, -r["raw"], -1) for r in kind_rows]
        print_baseline("[方向基线] 全候选当买入(+raw)", evaluate_items(
            all_buy, args.tau, args.cost, d_max, args.bootstrap), args.tau)
        print_baseline("[方向基线] 全候选当卖出(-raw)", evaluate_items(
            all_sell, args.tau, args.cost, d_max, args.bootstrap), args.tau)
    print_baseline("[已触发] 方向收益", base_dir, args.tau)
    result["baseline_dir"] = base_dir

    if trig_rows:
        groups_trig = {"t0": _t0_triggered_groups, "top": _top_triggered_groups,
                       "bottom": _bottom_triggered_groups}[kind]()
        tables_trig = bucket_table(
            trig_rows, groups_trig,
            lambda r: (_direction_of(r) * r["raw"], _direction_of(r)),
            args.tau, args.cost, d_max, args.min_n, args.bootstrap)
        print_tables(tables_trig, args.tau, args.cost)
        result["tables_triggered"] = tables_trig
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description="候选面板 P1 描述性评估（只观察，不调参）")
    ap.add_argument("--kind", default="all", choices=["all", "t0", "top", "bottom"])
    ap.add_argument("--horizon", type=int, default=30, choices=[15, 30, 60])
    ap.add_argument("--tau", type=float, default=40.0,
                    help="时间衰减常数（交易日），默认 40（半衰期≈28 交易日）；建议 20/40 各跑一次")
    ap.add_argument("--cost", type=float, default=0.2,
                    help="胜门槛：收益≥该值算胜（%%），默认 0.2")
    ap.add_argument("--min-n", type=int, default=20, help="分桶显示最少样本数，默认 20")
    ap.add_argument("--days", type=int, default=0,
                    help="只评估最近 N 自然日；0=全部")
    ap.add_argument("--bootstrap", type=int, default=500,
                    help="按日 block bootstrap 次数；0=不算 CI")
    ap.add_argument("--db", default=None, help="候选面板 duckdb 路径")
    ap.add_argument("--out", default=str(DEFAULT_OUT),
                    help="结果 JSON 输出路径（空字符串=不写）")
    args = ap.parse_args()

    rows = load_panel(args.db, horizon=args.horizon, days=args.days)
    if not rows:
        print("候选面板暂无已标 ok 的数据。")
        print(f"  库路径: {Path(args.db) if args.db else intraday_panel._db_path()}")
        print("  需先运行盯盘积累候选，并在每日收盘后跑 tools/label_candidate_panel.py")
        return

    dates = sorted({r["date"] for r in rows})
    rank = {d: i for i, d in enumerate(dates)}
    for r in rows:
        r["rank"] = rank[r["date"]]
    d_max = len(dates) - 1

    kinds = ["t0", "top", "bottom"] if args.kind == "all" else [args.kind]
    results = {}
    for k in kinds:
        results[k] = evaluate_kind(rows, k, args, d_max)

    print(f"\n{'═' * 96}")
    print(f"  样本充分性提示：当前覆盖 {len(dates)} 个交易日（{dates[0]} ~ {dates[-1]}），"
          f"合格门槛 ≥20 交易日且跨 ≥2 种 regime；P1 只出假设、不调参")
    print(f"  分层/按 regime 切分、walk-forward、随机基线增量验证属 P2/P3（待样本够后实现）")
    print(f"{'═' * 96}")

    if args.out:
        try:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "generated_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "horizon_min": args.horizon,
                "tau": args.tau,
                "cost_pct": args.cost,
                "days_covered": len(dates),
                "date_min": dates[0],
                "date_max": dates[-1],
                "kinds": results,
            }
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            print(f"结果已写入 {out_path}")
        except Exception as e:
            print(f"写结果 JSON 失败: {e}")


if __name__ == "__main__":
    main()
