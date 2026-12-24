#!/usr/bin/env python3
"""盘中信号统一回测（做T / 日内顶底 / 盘中提醒）。

背景（为什么不直接给「确定性评分」）：
  - 做T依赖 5 分钟盘中数据，日K无法忠实回测；
  - 本地 min5.duckdb 只保留近 15 自然日，历史样本有限；
  - 因此先由监控线程把每次触发落库到 state/*.jsonl，
    积累样本后用本脚本按因子分组统计前向收益，验证哪些维度有效，再定权重。

覆盖的四类事件（一次运行全部回测，分区出结论，不混算）：
  ┌ t0      做T信号        state/t0_signal_events.jsonl      buy/sell 原样
  ├ top     日内顶部       state/intraday_top_events.jsonl   L1/L2/L3 → sell
  ├ bottom  日内底部       state/intraday_bottom_events.jsonl B1/B2/B3 → buy
  └ alert   盘中提醒       state/intraday_alerts.jsonl       bull→buy / bear→sell
每类事件的方向语义不同（做T是交易信号、顶底是时点信号、提醒是观察信号），
因此基准/指标/样本门槛各自独立，只在最后给一张跨类汇总。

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
    py .claude/skills/t0-query/backtest_t0_events.py                 # 四类全跑
    py .claude/skills/t0-query/backtest_t0_events.py --source top    # 只跑一类
    py .claude/skills/t0-query/backtest_t0_events.py --refresh       # 先补当天最后一根 bar 再跑
    py .claude/skills/t0-query/backtest_t0_events.py [--horizon 30] [--cost 0.2]
                                                    [--min-n 3] [--rebuild] [--json]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional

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

STATE_DIR = _ROOT / "state"
OUTCOMES_PATH = STATE_DIR / "t0_event_outcomes.jsonl"
OUT_PATH = Path(__file__).resolve().parent / "backtest_t0_result.json"

_HORIZON_BARS = {15: 3, 30: 6, 60: 12}
_ALL_HORIZONS = (15, 30, 60)

# 与 app/min5_local._RETENTION_DAYS 对齐：超过该天数的 5 分钟数据已被清理
_RETENTION_DAYS = 15

# 指数代码 → 市场：指数的 6 位代码会与个股/ETF 号段撞车，_detect_market 只按号段
# 判市场会张冠李戴，回测便读到另一只标的的分钟 K，算出 ±99% 的假收益。
#   - 399xxx：深证指数专用号段，无个股冲突 → 一律 SZ
#   - 000xxx：沪市指数与深市个股同码（000852 既是 sh 中证1000 又是 sz 石化机械；
#     000688 既是 sh 科创50 又是 sz 国城矿业），必须再用名称确认才认成沪市指数
_SZ_INDEX_PREFIX = "399"
_SH_INDEX_BY_NAME = {
    "000001": "上证指数", "000016": "上证50", "000300": "沪深300",
    "000905": "中证500", "000852": "中证1000", "000688": "科创50",
    "000510": "A股", "000922": "中证红利",
}


def resolve_market(code, name: str = "") -> str:
    """把事件里的代码解析成真正取分钟 K 的市场（指数按代码+名称双确认）。"""
    code = str(code or "")
    if code.startswith(_SZ_INDEX_PREFIX):
        return "SZ"
    index_name = _SH_INDEX_BY_NAME.get(code)
    if index_name:
        nm = str(name or "")
        # 名称命中指数名（或含「指」）才认定为沪市指数，避免把 000001 平安银行当上证指数
        if nm and (index_name in nm or nm in index_name or "指" in nm):
            return "SH"
    return _detect_market(code)


# 样本充分性门槛：低于这些值前不要据此调评分权重
_MIN_TRADING_DAYS = 20   # 需跨 ≥2 种行情 regime，约一个自然月

# 事件日志里分组要用到的因子字段：一起写进收益标签缓存，
# 将来事件日志被清理时回测仍可分组。
FACTOR_FIELDS = (
    # 做T
    "resonance_count", "resonance_axes", "prob", "risk_reward",
    "trend_direction", "conflict", "bb_signal",
    # 日内顶底
    "level", "applicable", "gap_pct", "retrace_pct", "vol_shrink",
    "rebound_pct", "upside_pct", "downside_pct", "space_ok", "rr",
    # 盘中提醒
    "category", "direction", "main_pct", "change_pct", "extra",
)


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


# --------------------------------------------------------------- 分桶函数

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


def _time_bucket(r: dict) -> str:
    """按触发时段分桶：早盘/盘中/午后/尾盘。"""
    t = str(r.get("time") or "")
    try:
        hh, mm = int(t[:2]), int(t[3:5])
    except (ValueError, IndexError):
        return "未知"
    hm = hh * 60 + mm
    if hm < 10 * 60 + 30:
        return "早盘"
    if hm < 13 * 60 + 30:
        return "盘中"
    if hm < 14 * 60 + 30:
        return "午后"
    return "尾盘"


def _gap_bucket(v) -> str:
    if v is None:
        return "未知"
    v = float(v)
    if v > 0.3:
        return "高开"
    if v < -0.3:
        return "低开"
    return "平开"


def _retrace_bucket(v) -> str:
    if v is None:
        return "未知"
    v = float(v)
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
    v = float(v)
    if v >= 2:
        return "≥2%"
    if v >= 1:
        return "1-2%"
    if v > 0:
        return "0-1%"
    return "≤0"


def _bool_bucket(v) -> str:
    if v is None:
        return "未知"
    return "是" if v else "否"


def _conf_bucket(v) -> str:
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "未知"
    if v < 40:
        return "<40"
    if v < 60:
        return "40-59"
    if v < 80:
        return "60-79"
    return "80+"


_SIGNAL_DIR_GROUP = ("信号方向", lambda r: "买入" if r.get("signal_type") == "buy" else "卖出",
                     ["买入", "卖出"])
_TIME_GROUP = ("触发时段", _time_bucket, ["早盘", "盘中", "午后", "尾盘"])


def _flow_sig_bucket(r: dict) -> str:
    v = r.get("flow_sig")
    if v:
        return v
    return "无数据" if r.get("flow_n") is None else "无信号"


def _flow_giveback_bucket(r: dict) -> str:
    v = r.get("flow_giveback")
    if v is None:
        return "—"
    if v >= 0.6:
        return "≥60%"
    if v >= 0.3:
        return "30-59%"
    return "<30%"


def _flow_tail_bucket(r: dict) -> str:
    v = r.get("flow_tail_ratio")
    if v is None:
        return "—"
    if v >= 0.2:
        return "强流入≥0.2"
    if v > 0:
        return "流入0~0.2"
    if v > -0.2:
        return "流出-0.2~0"
    return "强流出<-0.2"


def _flow_groups():
    """分时资金路径分桶（事件时点切片的局部资金流形态，仅观察验证，不据此调权重）。"""
    return [
        ("分时路径信号", _flow_sig_bucket,
         ["偏空·冲高派发", "偏多·翻正回流", "中性·尾盘回流", "无信号", "无数据"]),
        ("峰值回吐", _flow_giveback_bucket, ["≥60%", "30-59%", "<30%", "—"]),
        ("近30分资金强度", _flow_tail_bucket,
         ["强流入≥0.2", "流入0~0.2", "流出-0.2~0", "强流出<-0.2", "—"]),
        ("五档结构", lambda r: r.get("flow_super_tag") or "—",
         ["超大单买·大单卖", "超大单卖·大单买", "—"]),
    ]


def _t0_groups():
    return [
        ("多重共振", lambda r: _res_bucket(r.get("resonance_count")),
         ["0-1", "2", "3", "4+"]),
        ("条件满足度", lambda r: _prob_bucket(r.get("prob")),
         ["<30", "30-49", "50-69", "70+"]),
        ("盈亏比 RR", lambda r: _rr_bucket(r.get("risk_reward")),
         ["<1", "1-2", "2-4", "4+"]),
        ("15min趋势", _trend_bucket, ["顺势", "中性/不足", "逆势"]),
        ("多空分歧", lambda r: "是" if r.get("conflict") else "否", ["是", "否"]),
        _SIGNAL_DIR_GROUP,
        ("布林位置", lambda r: r.get("bb_signal") or "—",
         ["触及上轨", "上轨", "偏强", "中性", "偏弱", "下轨", "触及下轨", "—"]),
        _TIME_GROUP,
    ] + [
        (f"轴·{label}",
         (lambda ax: (lambda r: "确认" if (r.get("resonance_axes") or {}).get(ax) else "未确认"))(ax),
         ["确认", "未确认"])
        for ax, label in AXIS_LABELS.items()
    ] + _flow_groups()


def _top_groups():
    return [
        ("等级", lambda r: r.get("level") or "—", ["L1", "L2", "L3"]),
        ("适用性", lambda r: _bool_bucket(r.get("applicable")), ["是", "否"]),
        ("开盘缺口", lambda r: _gap_bucket(r.get("gap_pct")), ["高开", "平开", "低开"]),
        ("高点回撤", lambda r: _retrace_bucket(r.get("retrace_pct")),
         ["≥1%回撤", "0.5-1%", "<0.5%", "无回撤"]),
        ("缩量", lambda r: _bool_bucket(r.get("vol_shrink")), ["是", "否"]),
        _TIME_GROUP,
    ] + _flow_groups()


def _bottom_groups():
    return [
        ("等级", lambda r: r.get("level") or "—", ["B1", "B2", "B3"]),
        ("适用性", lambda r: _bool_bucket(r.get("applicable")), ["是", "否"]),
        ("开盘缺口", lambda r: _gap_bucket(r.get("gap_pct")), ["高开", "平开", "低开"]),
        ("低点反弹", lambda r: _rebound_bucket(r.get("rebound_pct")),
         ["≥2%", "1-2%", "0-1%", "≤0"]),
        ("空间充足", lambda r: _bool_bucket(r.get("space_ok")), ["是", "否"]),
        ("盈亏比 RR", lambda r: _rr_bucket(r.get("rr")), ["<1", "1-2", "2-4", "4+"]),
        ("缩量", lambda r: _bool_bucket(r.get("vol_shrink")), ["是", "否"]),
        _TIME_GROUP,
    ] + _flow_groups()


_KEY_LEVEL_STATES = [
    "breakout", "breakout_retest", "breakout_pending",
    "resistance_rejection", "testing_resistance",
    "support_hold", "support_breakdown", "breakdown_pending", "testing_support",
    "conflict", "neutral", "—",
]


def _alert_groups():
    return [
        ("提醒类别", lambda r: r.get("category") or "—",
         ["资金流转向", "峰谷折返", "量价背离", "加减仓", "分时资金形态"]),
        ("方向", lambda r: {"bull": "看多", "bear": "看空",
                            "hold": "暂缓卖出", "defer_add": "暂缓加仓"}.get(
                                r.get("direction") or "", "—"),
         ["看多", "看空", "暂缓卖出", "暂缓加仓"]),
        ("加减仓动作", lambda r: (r.get("extra") or {}).get("action") or "—",
         ["add", "reduce", "hold", "defer_add", "—"]),
        ("关键位状态", lambda r: (r.get("extra") or {}).get("key_level_state") or "—",
         _KEY_LEVEL_STATES),
        ("关键位修正", lambda r: ("是" if (r.get("extra") or {}).get("key_level_override") else "否")
         if (r.get("extra") or {}).get("key_level_state") else "—",
         ["是", "否", "—"]),
        ("技术阶段", lambda r: (r.get("extra") or {}).get("stage") or "—",
         ["下跌期", "磨底期", "上涨期", "—"]),
        ("置信度", lambda r: _conf_bucket((r.get("extra") or {}).get("confidence")),
         ["<40", "40-59", "60-79", "80+"]),
        ("行情环境", lambda r: (r.get("extra") or {}).get("regime") or "—",
         ["熊市", "震荡", "牛市", "—"]),
        _TIME_GROUP,
    ] + _flow_groups()


# --------------------------------------------------------------- 事件源注册

def _t0_signal_type(ev: dict) -> Optional[str]:
    return ev.get("signal_type")


def _always(direction: str) -> Callable[[dict], str]:
    return lambda _ev: direction


def _alert_signal_type(ev: dict) -> Optional[str]:
    return {"bull": "buy", "bear": "sell"}.get((ev.get("direction") or "").lower())


def _t0_tag(_ev: dict) -> str:
    return ""


def _level_tag(ev: dict) -> str:
    return str(ev.get("level") or "")


def _category_tag(ev: dict) -> str:
    return str(ev.get("category") or "")


class Source:
    """一类事件的回测配置。"""

    def __init__(self, key: str, label: str, path: Path,
                 signal_type: Callable[[dict], Optional[str]],
                 tag: Callable[[dict], str],
                 groups: Callable[[], list],
                 key_buckets: List[tuple],
                 min_events: int,
                 min_bucket_n: int = 150,
                 note: str = ""):
        self.key = key
        self.label = label
        self.path = path
        self.signal_type = signal_type
        self.tag = tag
        self.groups = groups
        self.key_buckets = key_buckets
        self.min_events = min_events
        self.min_bucket_n = min_bucket_n
        self.note = note


SOURCES: Dict[str, Source] = {s.key: s for s in [
    Source("t0", "做T信号", STATE_DIR / "t0_signal_events.jsonl",
           _t0_signal_type, _t0_tag, _t0_groups,
           [("多重共振", "4+"), ("条件满足度", "70+")],
           min_events=2000, min_bucket_n=150,
           note="buy/sell 交易信号，15/30/60 分钟方向收益"),
    Source("top", "日内顶部", STATE_DIR / "intraday_top_events.jsonl",
           _always("sell"), _level_tag, _top_groups,
           [("等级", "L2"), ("等级", "L3")],
           min_events=300, min_bucket_n=100,
           note="L1/L2/L3 一律按 sell 计（看跌为胜），不是交易指令"),
    Source("bottom", "日内底部", STATE_DIR / "intraday_bottom_events.jsonl",
           _always("buy"), _level_tag, _bottom_groups,
           [("等级", "B2"), ("等级", "B3")],
           min_events=300, min_bucket_n=100,
           note="B1/B2/B3 一律按 buy 计（看涨为胜），底部反弹时点信号"),
    Source("alert", "盘中提醒", STATE_DIR / "intraday_alerts.jsonl",
           _alert_signal_type, _category_tag, _alert_groups,
           [("提醒类别", "加减仓"), ("提醒类别", "资金流转向")],
           min_events=200, min_bucket_n=100,
           note="bull→buy / bear→sell 的方向性参考，提醒本身不是交易信号"),
]}


def normalize_event(ev: dict, src: Source) -> Optional[dict]:
    """补齐 signal_type / _tag / _source，方向识别失败返回 None。"""
    st = src.signal_type(ev)
    if st not in ("buy", "sell"):
        return None
    out = dict(ev)
    out["signal_type"] = st
    out["_tag"] = src.tag(ev)
    out["_source"] = src.key
    return out


# --------------------------------------------------------------- 键与装载

def event_key(ev: dict, source: str = "t0") -> str:
    # t0 沿用老格式（兼容已积累的收益标签缓存）；其他来源加前缀与 tag 防撞键
    base = (f"{ev.get('code')}|{ev.get('signal_type')}|"
            f"{float(ev.get('event_ts', 0)):.3f}")
    if source == "t0":
        return base
    return f"{source}|{base}|{ev.get('_tag') or ''}"


def outcome_key(ev: dict, horizon: int, source: str = "t0") -> str:
    return f"{event_key(ev, source)}|{horizon}"


def load_events(src: Source) -> List[dict]:
    path = src.path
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
            ev = normalize_event(ev, src)
            if ev is None:
                continue
            key = event_key(ev, src.key)
            if key in seen:  # 同一事件重复落库时去重
                continue
            seen.add(key)
            out.append(ev)
    return out


def load_outcomes(path: Path, source: Optional[str] = None) -> Dict[str, dict]:
    """读已持久化的收益标签，按 key 去重（先写先赢，结果确定性）。

    历史记录没有 source 字段，一律视为 t0。
    """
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
            if not key or key in out:
                continue
            if source is not None and rec.get("source", "t0") != source:
                continue
            out[key] = rec
    return out


# --------------------------------------------------------------- 当日 K 线补拉

def refresh_today_bars(all_events: Dict[str, List[dict]], sleep_s: float = 0.3) -> None:
    """强制重拉「今天有事件」的标的 5 分钟 K，补上收盘那根 15:00 bar。

    为什么需要：收盘后 `min5_local.try_read_fresh` 只要「最后一根是今天」就直接
    返回缓存，15:00 那根若当天没有扫描恰好落在 15:00:00–15:00:59 写入，就会永久
    缺失（缓存不会自愈），导致 14:55 之后的事件算不出 15 分钟前向标签。
    本步骤直接打远端覆盖写回，静默容忍失败，不阻断回测。
    """
    today = _dt.date.today().isoformat()
    codes: Dict[str, str] = {}
    for events in all_events.values():
        for ev in events:
            code = ev.get("code")
            if code and str(ev.get("date") or "") == today and code not in codes:
                codes[str(code)] = resolve_market(code, ev.get("name"))
    if not codes:
        print("[刷新] 今天无事件标的，跳过 5 分钟 K 补拉")
        return

    # 分钟 K 源只有沪深：港股/北交所无数据，直接跳过（硬拉反而会误触腾讯限流）
    skipped = [c for c, m in codes.items() if m not in ("SH", "SZ")]
    codes = {c: m for c, m in codes.items() if m in ("SH", "SZ")}
    if skipped:
        print(f"[刷新] 跳过 {len(skipped)} 只无分钟源标的（港股/北交所）: {', '.join(skipped)}")
    if not codes:
        return

    from app.technical import refresh_min5

    print(f"[刷新] 补拉 {len(codes)} 只标的的当日 5 分钟 K（收盘最后一根 bar）…")
    ok = no_data = 0
    for code, market in codes.items():
        try:
            bars = refresh_min5(code, market, 2)
        except Exception as e:  # 单只失败不影响整体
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
    print(f"[刷新] 完成：{ok}/{len(codes)} 只已更新到当日，{no_data} 只无当日数据")


# --------------------------------------------------------------- 单事件回测

def _bar_dt(bar) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(bar.date))
    except Exception:
        return None


def _load_bars(code: str, name: str = "") -> Optional[list]:
    market = resolve_market(code, name)
    return min5_local.read_history(code, market)


def evaluate_event(ev: dict, bars: list, horizon_bars: int) -> Optional[dict]:
    """计算该事件在给定前向窗口的收益；数据不足返回 None。

    前向终点 = bars[idx+horizon_bars].close；MFE/MAE 窗口排除含事件的那根 bar
    （bars[idx] 以结束时间标注、high/low 含事件前价格），从 idx+1 起，避免前视偏差。
    """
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

    # MFE/MAE 窗口排除含事件的那根 bar（bars[idx] 以结束时间标注、high/low 含事件前
    # 价格），从 idx+1 起到前向终点，避免前视偏差
    mfe_window = bars[idx + 1: idx + horizon_bars + 1]
    highs = [float(b.high) for b in mfe_window if b.high]
    lows = [float(b.low) for b in mfe_window if b.low]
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


def _event_flow_factors(ev: dict, series_cache: Optional[dict] = None) -> dict:
    """事件时点的分时资金路径因子（本地 1 分钟序列切到事件时刻；只用于分桶观察）。

    指数代码自动用代理 ETF（app.flow_shape.INDEX_FLOW_PROXY）。
    无本地分钟数据返回 {}。
    """
    code = ev.get("code")
    ts = ev.get("event_ts")
    if not code or ts is None:
        return {}
    try:
        from app import flow_shape as FS
        ev_dt = datetime.fromtimestamp(float(ts))
        proxy = FS.INDEX_FLOW_PROXY.get(code)
        read_code = proxy or code
        key = (read_code, ev_dt.date())
        if series_cache is not None and key in series_cache:
            series = series_cache[key]
        else:
            series = FS.read_series(read_code, ev_dt.date())
            if not series and proxy:
                series = FS.read_series(code, ev_dt.date())
            if series_cache is not None:
                series_cache[key] = series
        if not series:
            return {}
        cutoff = ev_dt.replace(second=0, microsecond=0)
        sliced = [p for p in series if p["ts"] <= cutoff]
        shape = FS.compute_shape(sliced, session="intraday")
    except Exception:
        return {}
    if not shape:
        return {}
    peak, trough = shape.get("peak"), shape.get("trough")
    scale = max(abs(peak or 0), abs(trough or 0), 1.0)
    last30 = shape.get("last30_delta")
    tail_ratio = (last30 / scale) if last30 is not None else None
    sig = FS.classify_shape_signal(shape, shape.get("last_main"))
    sig_label = ""
    if sig:
        d, why = sig
        if "冲高派发" in why:
            sig_label = "偏空·冲高派发"
        elif "翻正" in why:
            sig_label = "偏多·翻正回流"
        elif "回流" in why:
            sig_label = "中性·尾盘回流"
        else:
            sig_label = d
    return {
        "flow_n": shape.get("n"),
        "flow_reliable": shape.get("reliable"),
        "flow_giveback": (round(shape["peak_giveback"], 4)
                          if shape.get("peak_giveback") is not None else None),
        "flow_recovery": (round(shape["trough_recovery"], 4)
                          if shape.get("trough_recovery") is not None else None),
        "flow_tail_ratio": round(tail_ratio, 4) if tail_ratio is not None else None,
        "flow_turns": shape.get("turns"),
        "flow_super_tag": shape.get("super_small_tag") or "",
        "flow_sig": sig_label,
    }


def _build_outcome(ev: dict, horizon: int, metrics: Optional[dict],
                   flow_factors: Optional[dict] = None) -> dict:
    """构造一行持久化记录：成功标签或过期标记。"""
    rec = {
        "key": outcome_key(ev, horizon, ev.get("_source", "t0")),
        "event_key": event_key(ev, ev.get("_source", "t0")),
        "source": ev.get("_source", "t0"),
        "tag": ev.get("_tag"),
        "code": ev.get("code"),
        "name": ev.get("name"),
        "market": ev.get("market") or resolve_market(ev.get("code"), ev.get("name")),
        "signal_type": ev.get("signal_type"),
        "date": ev.get("date"),
        "time": ev.get("time"),
        "event_ts": ev.get("event_ts"),
        "horizon_min": horizon,
        "price": ev.get("price"),
        # 因子字段一起持久化：事件日志将来若被清理，回测仍可分组
        **{k: ev.get(k) for k in FACTOR_FIELDS if k in ev},
        **(flow_factors or {}),
        "labeled_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if metrics is None:
        rec["status"] = "expired"
    else:
        rec["status"] = "ok"
        rec.update(metrics)
    return rec


# --------------------------------------------------------------- 分桶统计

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
            "small": len(items) < 50,
            "avg_ret": round(statistics.mean(rets), 3),
            "med_ret": round(statistics.median(rets), 3),
            "avg_mfe": round(statistics.mean([x["mfe"] for x in items]), 3),
            "avg_mae": round(statistics.mean([x["mae"] for x in items]), 3),
        })
    return out


# --------------------------------------------------------------- 输出

def print_baseline(rows: List[dict], horizon: int, cost: float) -> dict:
    print(f"\n[基准] 前向 {horizon} 分钟，样本 {len(rows)}")
    if not rows:
        print("  暂无可用样本")
        return {}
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
    return {
        "n": len(rows),
        "win_rate": round(wins / len(rows) * 100, 1),
        "win_ci95": [round(lo, 1), round(hi, 1)],
        "avg_ret": round(statistics.mean(rets), 3),
        "med_ret": round(statistics.median(rets), 3),
    }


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
                      bucket_tables: Dict[str, List[dict]], src: Source) -> dict:
    """对照样本门槛给出「够不够调权重」的明确结论。"""
    n = len(rows)
    day_ok = trading_days >= _MIN_TRADING_DAYS
    ev_ok = events >= src.min_events
    key_buckets, missing = [], []
    for title, bucket in src.key_buckets:
        match = next((b for b in bucket_tables.get(title, []) if b["bucket"] == bucket), None)
        if match and match["n"] >= src.min_bucket_n:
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
    print(f"    {mark(ev_ok)} 原始事件 {events}/{src.min_events}")
    if sub_ok:
        print(f"    ✅ 关键子组够量: {', '.join(key_buckets)}")
    else:
        print(f"    ❌ 关键子组未达 n≥{src.min_bucket_n}: {', '.join(missing)}")
    if ok:
        print("    结论: 样本基本够，可开始评估因子权重调整")
    else:
        print("    结论: 样本不足，勿据此调评分权重（继续每日收盘后跑）")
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


def print_bucket_tables(rows: List[dict], min_n: int, cost: float,
                        groups: list) -> Dict[str, List[dict]]:
    print("\n[因子分组] 胜率 ±95%CI / 平均方向收益（⚠ = n<50 小样本，结论不可靠）")
    tables: Dict[str, List[dict]] = {}
    for title, key_fn, order in groups:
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


# --------------------------------------------------------------- 主流程

def compute_labels(src: Source, events: List[dict], stored: Dict[str, dict],
                   bars_cache: Dict[str, Optional[list]],
                   new_records: List[dict]) -> dict:
    """补算该来源缺失的收益标签（写入 new_records），返回统计。"""
    stats = {"cached": 0, "computed": 0, "expired": 0,
             "no_bars": 0, "pending": 0}
    flow_cache: dict = {}

    for ev in events:
        code = ev.get("code")
        if not code:
            continue
        need_any = any(outcome_key(ev, h, src.key) not in stored for h in _ALL_HORIZONS)
        if not need_any:
            stats["cached"] += len(_ALL_HORIZONS)
            continue

        if code not in bars_cache:
            bars_cache[code] = _load_bars(code, ev.get("name"))
        bars = bars_cache[code]
        flow_factors = _event_flow_factors(ev, flow_cache)

        for h in _ALL_HORIZONS:
            k = outcome_key(ev, h, src.key)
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
            new_records.append(_build_outcome(ev, h, metrics, flow_factors))
            stats["computed"] += 1
    return stats


def report_source(src: Source, events: List[dict], merged: Dict[str, dict],
                  stats: dict, args) -> Optional[dict]:
    """基于合并后的标签缓存，输出该来源的基准/覆盖/分桶/充分性报告。"""
    print(f"\n{'═' * 96}")
    print(f"  {src.label}  |  {src.note}")
    print(f"  {src.path.name}  ({len(events)} 条事件)")
    print(f"{'═' * 96}")
    print(f"事件 {len(events)} 条 | 已缓存标签 {stats['cached']} | "
          f"本次新算 {stats['computed']} | 待补窗口 {stats['pending']} | "
          f"无K线 {stats['no_bars']} | 已过期 {stats['expired']}")
    if stats["pending"]:
        print("  ⚠ 待补窗口含两类：①收盘最后一根 15:00 bar 缺失 → 加 --refresh 重跑；"
              "②尾盘事件前向窗口不跨交易日 → 永远补不上，15 天后标 expired")

    horizon = args.horizon
    rows = [r for r in merged.values()
            if r.get("source", "t0") == src.key
            and r.get("horizon_min") == horizon and r.get("status") == "ok"]
    print(f"报告窗口 {horizon} 分钟，可用样本 {len(rows)}")
    if not rows:
        print("（无可用样本：min5 无该标的数据，或事件早于 15 天保留窗口；"
              "当天缺收盘 bar 时先加 --refresh 再跑）")
        return None

    baseline = print_baseline(rows, horizon, args.cost)
    trading_days, _by_date = print_coverage(rows, len(events), args.cost)
    bucket_tables = print_bucket_tables(rows, args.min_n, args.cost, src.groups())
    sufficiency = print_sufficiency(rows, len(events), trading_days,
                                    bucket_tables, src)

    return {
        "label": src.label,
        "path": src.path.name,
        "note": src.note,
        "horizon_min": horizon,
        "events": len(events),
        "samples": len(rows),
        "trading_days": trading_days,
        "sufficiency": sufficiency,
        "label_stats": stats,
        "baseline": baseline,
        "buckets": bucket_tables,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="盘中信号统一回测（做T/日内顶底/盘中提醒）")
    ap.add_argument("--source", default="all", choices=["all", *SOURCES.keys()],
                    help="只回测某一类事件，默认 all")
    ap.add_argument("--horizon", type=int, default=30, choices=list(_ALL_HORIZONS),
                    help="报告用前向窗口（分钟），默认 30；15/30/60 标签都会持久化")
    ap.add_argument("--cost", type=float, default=0.2,
                    help="胜率门槛：方向收益≥该值算胜，默认 0.2%%")
    ap.add_argument("--min-n", type=int, default=3, help="分桶最少样本数，默认 3")
    ap.add_argument("--outcomes", default=str(OUTCOMES_PATH), help="收益标签缓存路径")
    ap.add_argument("--rebuild", action="store_true",
                    help="忽略已有标签缓存，重新计算（结果仍会写回缓存）")
    ap.add_argument("--no-persist", action="store_true", help="只回测，不写收益标签缓存")
    ap.add_argument("--refresh", action="store_true",
                    help="回测前先强制补拉今日事件标的的 5 分钟 K（补收盘最后一根 bar，需联网）")
    ap.add_argument("--json", action="store_true", help="额外提示 JSON 结果路径")
    args = ap.parse_args()

    selected = list(SOURCES.values()) if args.source == "all" \
        else [SOURCES[args.source]]

    all_events: Dict[str, List[dict]] = {}
    for src in selected:
        all_events[src.key] = load_events(src)
    if not any(all_events.values()):
        print("暂无信号事件：" + ", ".join(str(s.path) for s in selected))
        print("事件由监控线程/扫描脚本在信号触发时追加，需先运行监控开始积累。")
        return

    if args.refresh:
        refresh_today_bars(all_events)

    outcomes_path = Path(args.outcomes)
    stored = {} if args.rebuild else load_outcomes(outcomes_path)
    bars_cache: Dict[str, Optional[list]] = {}
    new_records: List[dict] = []

    # 1) 先补算四类来源的缺失标签（共享 K 线缓存与去重后的事件）
    label_stats: Dict[str, dict] = {}
    for src in selected:
        if not all_events[src.key]:
            continue
        label_stats[src.key] = compute_labels(
            src, all_events[src.key], stored, bars_cache, new_records)

    # 2) 落盘，再并入本次报告（同日重跑时以先写入的缓存为准）
    if new_records and not args.no_persist:
        try:
            outcomes_path.parent.mkdir(parents=True, exist_ok=True)
            with open(outcomes_path, "a", encoding="utf-8") as f:
                for rec in new_records:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:
            print(f"写收益标签缓存失败: {e}")
    merged: Dict[str, dict] = dict(stored)
    for rec in new_records:
        merged.setdefault(rec["key"], rec)

    # 3) 分别出报告（各类语义不同，不混算）
    results: Dict[str, dict] = {}
    for src in selected:
        if not all_events[src.key]:
            continue
        res = report_source(src, all_events[src.key], merged,
                            label_stats.get(src.key, {}), args)
        if res is not None:
            results[src.key] = res

    # ---- 跨类汇总
    if results:
        print(f"\n{'═' * 96}")
        print("  汇总：各类事件当前是否够样本")
        print(f"{'═' * 96}")
        print(f"  {'类别':<10}{'事件':>6}{'样本':>6}{'交易日':>7}{'胜率%':>8}"
              f"{'平均%':>8}  结论")
        for r in results.values():
            s = r["sufficiency"]
            base = r["baseline"]
            verdict = "✅ 可看因子" if s["sufficient"] else "❌ 样本不足"
            print(f"  {r['label']:<10}{r['events']:>6}{r['samples']:>6}"
                  f"{r['trading_days']:>7}{base.get('win_rate', 0):>8.1f}"
                  f"{base.get('avg_ret', 0):>8.3f}  {verdict}")

    try:
        result = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "horizon_min": args.horizon,
            "cost_pct": args.cost,
            "sources": results,
        }
        with open(OUT_PATH, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        if args.json:
            print(f"\n结果已写入 {OUT_PATH}")
    except Exception as e:
        print(f"\n写结果失败: {e}")


if __name__ == "__main__":
    main()
