"""
做T监控线程模块

负责监控持仓标的的支撑压力位，识别做T买入/卖出信号。
使用 5 分钟 K 线计算技术指标，确保日内信号敏感度。
"""
import threading
import time
import logging
import os
import re
import json
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Dict

from .data_pool import SharedDataPool, KLine
from .models import Quote, WatchItem, KlineData
from .technical import calc_support_resistance, TechnicalSummary, get_technical_summary, detect_stage
from .technical import calc_ma_alignment
from .technical import calc_bollinger_squeeze
from .technical import fetch_historical_kline
from .http_client import serverchan_client
from .regime import gate_position
from .key_level_state import (
    KeyLevelState,
    apply_key_level_to_stage,
    evaluate_key_level_state,
)
from .t0_factors import classify_axes, resonance_count as _resonance_count
from .utils import log as watch_log
from .intraday_top import (
    BOTTOM_LABEL,
    BOTTOM_RANK,
    LEVEL_L1,
    LEVEL_L2,
    LEVEL_L3,
    LEVEL_LABEL,
    LEVEL_RANK,
    INDEX_TARGETS,
    BottomState,
    TopContextWarning,
    TopState,
    build_context_warnings,
    evaluate_bottom_state,
    evaluate_top_state,
    is_high_beta,
    should_alert,
)
from .sector_proxy import proxy_etf, sector_for
from . import intraday_panel


log = logging.getLogger(__name__)


class T0Signal:
    """做T信号"""
    SIGNAL_BUY = 'buy'
    SIGNAL_SELL = 'sell'
    SIGNAL_NONE = 'none'

    def __init__(self, code: str, name: str, signal_type: str, reason: str,
                 price: float, support: float, resistance: float,
                 risk_reward: float = 0.0,
                 buy_price: float = 0.0, sell_price: float = 0.0,
                 bb_upper: float = 0.0, bb_middle: float = 0.0,
                 bb_lower: float = 0.0, bb_width: Optional[float] = None,
                 bb_signal: str = "", bb_squeeze: bool = False,
                 bb_squeeze_note: str = "",
                 vol_stagflation_count: int = 0, vol_absorption_count: int = 0,
                 prob: int = 0, buy_count: int = 0, sell_count: int = 0,
                 space_pct: float = 0.0, trend_direction: int = 0,
                 ma_align: str = "", sup_confluence: int = 0,
                 res_confluence: int = 0, conflict: bool = False,
                 resonance_count: int = 0,
                 resonance_axes: Optional[dict] = None):
        self.code = code
        self.name = name
        self.signal_type = signal_type
        self.reason = reason
        self.price = price
        self.support = support
        self.resistance = resistance
        self.risk_reward = risk_reward  # 盈亏比
        self.buy_price = buy_price      # 建议买入挂单价
        self.sell_price = sell_price    # 建议卖出挂单价
        # 布林带（基于 5 分钟 K 线，period=20）
        self.bb_upper = bb_upper
        self.bb_middle = bb_middle
        self.bb_lower = bb_lower
        self.bb_width = bb_width        # 带宽 %
        self.bb_signal = bb_signal      # 触及上轨/下轨/偏强/偏弱/中性
        self.bb_squeeze = bb_squeeze    # 是否挤压（相对历史分位）
        self.bb_squeeze_note = bb_squeeze_note
        self.vol_stagflation_count = vol_stagflation_count    # 今日分时放量滞涨 bar 数
        self.vol_absorption_count = vol_absorption_count      # 今日分时放量止跌 bar 数
        # 信号因子（落库/回测用；不是胜率）
        self.prob = prob                    # 条件满足度 %（满足条件数/总条件数）
        self.buy_count = buy_count          # 买入侧满足条件数
        self.sell_count = sell_count        # 卖出侧满足条件数
        self.space_pct = space_pct          # 信号方向的目标空间 %
        self.trend_direction = trend_direction  # 15min 趋势 +1/-1/0
        self.ma_align = ma_align            # 5min 均线排列
        self.sup_confluence = sup_confluence    # 支撑共振重数
        self.res_confluence = res_confluence    # 压力共振重数
        self.conflict = conflict            # 是否多空分歧
        self.resonance_count = resonance_count  # 独立维度共振数
        self.resonance_axes = resonance_axes or {}
        self.timestamp = time.time()

    @property
    def rr_quality(self) -> str:
        """盈亏比质量评级"""
        if self.risk_reward >= 2.5:
            return "优秀"
        elif self.risk_reward >= 1.8:
            return "良好"
        elif self.risk_reward >= 1.2:
            return "一般"
        else:
            return "偏低"

    @property
    def is_weak(self) -> bool:
        """是否为弱信号（盈亏比不足）"""
        return self.risk_reward < 1.2 and self.risk_reward > 0

    def is_valid(self, max_age: float = 300) -> bool:
        """判断信号是否有效（默认5分钟内）"""
        return time.time() - self.timestamp < max_age

    def __repr__(self):
        return (f"T0Signal(code={self.code}, type={self.signal_type}, "
                f"reason={self.reason}, RR={self.risk_reward:.1f})")


class PositionSignal:
    """加减仓信号（基于日K周期阶段 detect_stage + 关键位状态机修正）"""
    ACTION_ADD = 'add'          # 加仓
    ACTION_REDUCE = 'reduce'    # 减仓/卖出
    ACTION_HOLD = 'hold'        # 继续持有 / 暂缓卖出（冲过关键位或支撑稳住）
    ACTION_DEFER_ADD = 'defer_add'  # 暂缓加仓（没冲过 / 跌破支撑 / 等关键位确认）

    def __init__(self, code: str, name: str, action: str, stage: str,
                 confidence: int, reasons: list[str], price: float,
                 suggested_price: float = 0.0,
                 suggested_low: float = 0.0, suggested_high: float = 0.0,
                 regime: str = "", vol_stagflation: str = "", vol_stagflation_count: int = 0,
                 vol_absorption: str = "", vol_absorption_count: int = 0,
                 flow_path: str = "",
                 key_level_state: str = "", key_level_label: str = "",
                 key_level_detail: str = "", key_level_level: Optional[float] = None,
                 key_level_stance: str = "", key_level_override: bool = False,
                 action_label_override: str = ""):
        self.code = code
        self.name = name
        self.action = action
        self.stage = stage
        self.confidence = confidence
        self.reasons = reasons or []
        self.price = price
        self.suggested_price = suggested_price  # 建议挂单价（加仓=买入、减仓=卖出）
        self.suggested_low = suggested_low      # 挂单区间下沿（加仓=买入、减仓=卖出）
        self.suggested_high = suggested_high    # 挂单区间上沿
        self.regime = regime                    # 板块广度 regime（牛/熊/震荡），门控后附加
        self.vol_stagflation = vol_stagflation          # 分时放量滞涨汇总标签
        self.vol_stagflation_count = vol_stagflation_count  # 今日放量滞涨 bar 数
        self.vol_absorption = vol_absorption            # 分时放量止跌汇总标签
        self.vol_absorption_count = vol_absorption_count  # 今日放量止跌 bar 数
        self.flow_path = flow_path              # 分时资金路径方向标签（偏空·冲高派发 等，可空）
        # 关键位状态机（app/key_level_state.py）修正结果
        self.key_level_state = key_level_state          # breakout / resistance_rejection / ...
        self.key_level_label = key_level_label          # 中文标签
        self.key_level_detail = key_level_detail        # 价位细节
        self.key_level_level = key_level_level          # 关键位价格
        self.key_level_stance = key_level_stance        # hold/reduce/add_or_defer_sell/sell_or_defer_add/wait/none
        self.key_level_override = key_level_override    # 是否覆盖了阶段原始动作
        self._action_label_override = action_label_override
        self.timestamp = time.time()

    def is_valid(self, max_age: float = 900) -> bool:
        """判断信号是否有效（默认15分钟内）"""
        return time.time() - self.timestamp < max_age

    @property
    def confidence_label(self) -> str:
        """置信度标签"""
        return "高" if self.confidence >= 65 else ("中" if self.confidence >= 45 else "低")

    @property
    def action_label(self) -> str:
        """醒目标签：右侧加仓 / 左侧埋伏 / 左侧接刀 / 减仓 / 暂缓类（关键位驱动时可覆盖）"""
        if self._action_label_override:
            return self._action_label_override
        if self.action == self.ACTION_HOLD:
            return "🔵 继续持有/暂缓卖出"
        if self.action == self.ACTION_DEFER_ADD:
            return "🟠 暂缓加仓"
        if self.action == self.ACTION_REDUCE:
            return "🔴 减仓"
        if self.stage == "启动期":
            return "🟢 加仓(右侧)"
        if self.stage == "磨底期":
            return "🟡 加仓(左侧埋伏)"
        return "🟠 加仓(左侧接刀·高风险)"

    def __repr__(self):
        return f"PositionSignal(code={self.code}, action={self.action}, stage={self.stage})"


# 周期阶段 → 加减仓动作映射（主升浪/震荡市不发，其余发）
_STAGE_TO_ACTION = {
    "启动期": PositionSignal.ACTION_ADD,     # 放量突破启动，右侧加仓
    "磨底期": PositionSignal.ACTION_ADD,     # 缩量+超卖+抛压衰竭，左侧分批埋伏
    "下跌期": PositionSignal.ACTION_ADD,     # 仍在下跌，左侧接刀（高风险，轻仓试探）
    "赶顶期": PositionSignal.ACTION_REDUCE,  # 超买+乖离过大/放天量，止盈减仓
    "派发期": PositionSignal.ACTION_REDUCE,  # 跌破 MA20 + 高位回落，离场减仓
}


def _compute_suggested_prices(sr, price: float, quote: Quote) -> dict:
    """计算做T的买入/卖出挂单建议价格

    买入挂单价: 取下面最近的支撑/筹码峰/日内低点，上方留ATR/4缓冲（避免挂太低不成交）
    卖出挂单价: 取上面最近的压力/筹码峰/日内高点，下方留ATR/4缓冲（避免挂太高不成交）

    Returns:
        {"buy_price": float, "sell_price": float}
    """
    support = sr.support or price
    resistance = sr.resistance or price
    clusters = sr.volume_clusters or []
    atr = sr.atr or price * 0.005

    # ---- 买入挂单价（不高于现价，VWAP 作为上限参考） ----
    buy_refs = [support] + [c for c in clusters if c < price]
    if quote.low:
        buy_refs.append(quote.low)
    nearest_below = max(c for c in buy_refs if c < price) if any(c < price for c in buy_refs) else min(support, price)
    buy_p = nearest_below + atr / 4
    buy_p = min(buy_p, price)  # 不高于现价
    # 买入价若高于均价，说明偏贵，下调到均价附近（但不能低于原支撑位）
    if quote.avg_price and quote.avg_price > 0 and buy_p > quote.avg_price:
        buy_p = round(max(buy_p * 0.5 + quote.avg_price * 0.5, nearest_below), 3)

    # ---- 卖出挂单价（不低于现价，VWAP 作为下限参考） ----
    sell_refs = [resistance] + [c for c in clusters if c > price]
    if quote.high:
        sell_refs.append(quote.high)
    nearest_above = min(c for c in sell_refs if c > price) if any(c > price for c in sell_refs) else max(resistance, price)
    sell_p = nearest_above - atr / 4
    sell_p = max(sell_p, price)  # 不低于现价
    # 卖出价若低于均价，说明偏便宜，上调到均价附近（但不能高于原压力位）
    if quote.avg_price and quote.avg_price > 0 and sell_p < quote.avg_price:
        sell_p = round(min(sell_p * 0.5 + quote.avg_price * 0.5, nearest_above), 3)

    return {
        "buy_price": round(buy_p, 3),
        "sell_price": round(sell_p, 3),
    }


# ---------------------------------------------------------------- 分时量能走势

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_TIME_RE = re.compile(r"(\d{2}):(\d{2})")


def _bar_time(date_str: str) -> tuple[str, Optional[int]]:
    """从 bar.date 提取 (日期 'YYYY-MM-DD', 分钟数 int)。分钟数 = 小时*60+分钟，解析失败 None。"""
    d = _DATE_RE.search(date_str or "")
    day = d.group(1) if d else ""
    t = _TIME_RE.search(date_str or "")
    minutes = int(t.group(1)) * 60 + int(t.group(2)) if t else None
    return day, minutes


def _mean_vol(bars: list[KlineData]) -> Optional[float]:
    """bar 平均成交量（跳过 None/<=0）。"""
    vols = [b.volume for b in bars if b.volume is not None and b.volume > 0]
    return sum(vols) / len(vols) if vols else None


def _detect_stagflation_bars(
    today_bars: list[tuple[int, KlineData]],
    avg_vol: Optional[float],
    vol_ratio_min: float = 1.5,
    upper_shadow_min: float = 0.4,
    pct_threshold: float = 0.3,
) -> list[tuple[str, str, float]]:
    """扫描今日 5 分钟 bar，找出「放量却涨不动」的单根 bar（放量滞涨 = 顶部派发）。

    命中条件（同时满足）：
    1. 放量：bar 成交量 ≥ 今日均量 × vol_ratio_min（默认 1.5 倍）
    2. 冲高回落：上影线占比 ≥ upper_shadow_min 且上影长于下影（抛压主导），
       收盘涨幅 ≤ pct_threshold%（冲上去没守住，默认 0.3）

    与放量止跌（下影主导）互补、不重叠。返回 [(时间'HH:MM', '冲高回落', 量比), ...]。
    """
    if not avg_vol or avg_vol <= 0:
        return []
    hits: list[tuple[str, str, float]] = []
    for m, b in today_bars:
        if None in (b.open, b.close, b.high, b.low):
            continue
        if not b.volume or b.volume <= 0 or b.high <= b.low:
            continue
        vr = b.volume / avg_vol
        if vr < vol_ratio_min:
            continue
        o, c, h, l = b.open, b.close, b.high, b.low
        pct = (c - o) / o * 100.0
        upper = (h - max(o, c)) / (h - l)
        lower = (min(o, c) - l) / (h - l)
        if upper >= upper_shadow_min and upper > lower and pct <= pct_threshold:
            hhmm = f"{m // 60:02d}:{m % 60:02d}"
            hits.append((hhmm, "冲高回落", round(vr, 2)))
    return hits


def _detect_support_bars(
    today_bars: list[tuple[int, KlineData]],
    avg_vol: Optional[float],
    vol_ratio_min: float = 1.5,
    lower_shadow_min: float = 0.4,
    pct_threshold: float = 0.3,
) -> list[tuple[str, str, float]]:
    """扫描今日 5 分钟 bar，找出「放量却跌不动」的单根 bar（放量止跌 = 底部承接）。

    与放量滞涨（顶部派发）镜像。命中条件（同时满足）：
    1. 放量：bar 成交量 ≥ 今日均量 × vol_ratio_min（默认 1.5 倍）
    2. 下探回升：下影线占比 ≥ lower_shadow_min 且下影长于上影（承接主导），
       收盘跌幅 ≤ pct_threshold%（砸下去没跌成，默认 0.3）

    返回 [(时间'HH:MM', '下探回升', 量比), ...]，按时间升序；量用比值，不受单位影响。
    """
    if not avg_vol or avg_vol <= 0:
        return []
    hits: list[tuple[str, str, float]] = []
    for m, b in today_bars:
        if None in (b.open, b.close, b.high, b.low):
            continue
        if not b.volume or b.volume <= 0 or b.high <= b.low:
            continue
        vr = b.volume / avg_vol
        if vr < vol_ratio_min:
            continue
        o, c, h, l = b.open, b.close, b.high, b.low
        pct = (c - o) / o * 100.0
        lower = (min(o, c) - l) / (h - l)
        upper = (h - max(o, c)) / (h - l)
        if lower >= lower_shadow_min and lower > upper and pct >= -pct_threshold:
            hhmm = f"{m // 60:02d}:{m % 60:02d}"
            hits.append((hhmm, "下探回升", round(vr, 2)))
    return hits


def analyze_intraday_volume(min_klines: Optional[List[KlineData]]) -> dict:
    """盘中分时量能走势分析（5 分钟 K 线）。

    输入 5 分钟 K 线（可能含今日+前日，按时间升序），自动筛出「最后一根 bar 所在交易日」
    的今日 bar，切分早盘/午盘/尾盘，输出三个维度：

    - 量能趋势 trend：早盘 vs 午盘均量对比（持续放量 / 持续缩量 / 量能平稳）
    - 量价配合 vol_price：上涨 bar 均量 vs 下跌 bar 均量（上涨放量下跌缩量=健康 /
      上涨缩量下跌放量=出货/抛压，即「价涨量能跟不上」）
    - 尾盘异动 tail：最后 30 分钟量能 vs 全天均量（放量拉升 / 放量跳水 / 缩量 / 未到尾盘）
    - 放量滞涨 stagflation：单根 bar 放量却涨不动（冲高回落长上影，抛压主导），
      派发或上方抛压重（区别于「上涨缩量」看涨段量缩，这里看单根 bar 的量价背离）
    - 放量止跌 absorption：单根 bar 放量却跌不动（下探回升长下影，承接主导），
      底部承接 / 抛压被消化，与放量滞涨镜像

    返回 dict；bar 不足时 ok=False 并给 note。量能用比值，不受 volume 单位影响。
    """
    if not min_klines:
        return {"ok": False, "note": "无 5 分钟 K 线数据"}

    parsed = []
    for b in min_klines:
        day, minutes = _bar_time(b.date)
        if day and minutes is not None:
            parsed.append((day, minutes, b))
    if not parsed:
        return {"ok": False, "note": "5 分钟 K 线时间戳无法解析"}

    today = parsed[-1][0]  # 升序最后一根 = 最新交易日
    today_bars = [(m, b) for d, m, b in parsed if d == today]
    if len(today_bars) < 3:
        return {"ok": False, "note": f"今日 bar 不足（仅 {len(today_bars)} 根）"}

    # 切分时段（A股交易时段分钟数）：早盘 9:30-11:30，午盘 13:00-15:00，尾盘 14:30-15:00
    am = [b for m, b in today_bars if 570 <= m <= 690]
    pm = [b for m, b in today_bars if 780 <= m <= 900]
    tail = [b for m, b in today_bars if m >= 870]

    out: dict = {"ok": True, "n_bars": len(today_bars),
                 "trend": "数据不足", "trend_ratio": None,
                 "vol_price": "数据不足", "up_vol_ratio": None,
                 "tail": "数据不足", "tail_ratio": None,
                 "stagflation": "数据不足", "stagflation_count": 0,
                 "absorption": "数据不足", "absorption_count": 0}

    # ---- 量能趋势：早盘 vs 午盘 ----
    am_vol, pm_vol = _mean_vol(am), _mean_vol(pm)
    if am_vol and pm_vol:
        ratio = pm_vol / am_vol
        out["trend_ratio"] = round(ratio, 2)
        if ratio >= 1.2:
            out["trend"] = "持续放量（午后放量）"
        elif ratio <= 0.8:
            out["trend"] = "持续缩量（午后缩量）"
        else:
            out["trend"] = "量能平稳"
    elif am_vol and not pm_vol:
        out["trend"] = "盘中（仅早盘，午盘未走完）"
    elif pm_vol and not am_vol:
        out["trend"] = "盘中（仅午盘）"

    # ---- 量价配合：上涨 bar 均量 vs 下跌 bar 均量（bar 内 close vs open）----
    up_bars, down_bars = [], []
    for _, b in today_bars:
        if b.close is None or b.open is None:
            continue
        if b.close > b.open:
            up_bars.append(b)
        elif b.close < b.open:
            down_bars.append(b)
    up_vol, down_vol = _mean_vol(up_bars), _mean_vol(down_bars)
    if up_vol and down_vol:
        ratio = up_vol / down_vol
        out["up_vol_ratio"] = round(ratio, 2)
        if ratio >= 1.2:
            out["vol_price"] = "上涨放量、下跌缩量（健康，价量配合）"
        elif ratio <= 0.8:
            out["vol_price"] = "上涨缩量、下跌放量（出货/抛压，追高无力）"
        else:
            out["vol_price"] = "量价中性"
    elif up_vol and not down_vol:
        out["vol_price"] = "单边上涨（无量下跌参考）"
    elif down_vol and not up_vol:
        out["vol_price"] = "单边下跌（无量上涨参考）"

    # ---- 尾盘异动：最后 30 分钟 vs 全天 ----
    tail_vol, all_vol = _mean_vol(tail), _mean_vol([b for _, b in today_bars])
    if len(tail) >= 2 and tail_vol and all_vol:
        ratio = tail_vol / all_vol
        out["tail_ratio"] = round(ratio, 2)
        if ratio >= 1.5:
            # 尾盘方向：最后一根 close vs 尾盘第一根 open
            first_open = tail[0].open
            last_close = tail[-1].close
            if None not in (first_open, last_close):
                out["tail"] = "尾盘放量拉升" if last_close > first_open else "尾盘放量跳水"
            else:
                out["tail"] = "尾盘放量"
        elif ratio <= 0.7:
            out["tail"] = "尾盘缩量"
        else:
            out["tail"] = "尾盘平稳"
    elif len(tail) < 2:
        out["tail"] = "未到尾盘"

    # ---- 放量滞涨：单根 bar 放量却涨不动（冲高回落长上影 / 十字星平盘）----
    avg_vol = _mean_vol([b for _, b in today_bars])
    stag_bars = _detect_stagflation_bars(today_bars, avg_vol)
    out["stagflation_count"] = len(stag_bars)
    if stag_bars:
        last_t, last_label, last_vr = stag_bars[-1]
        out["stagflation"] = f"{last_label} {last_t}（量比{last_vr}）"
    else:
        out["stagflation"] = "无明显放量滞涨"

    # ---- 放量止跌：单根 bar 放量却跌不动（下探回升长下影 / 十字星平盘），底部承接 ----
    supp_bars = _detect_support_bars(today_bars, avg_vol)
    out["absorption_count"] = len(supp_bars)
    if supp_bars:
        last_t, last_label, last_vr = supp_bars[-1]
        out["absorption"] = f"{last_label} {last_t}（量比{last_vr}）"
    else:
        out["absorption"] = "无明显放量止跌"

    return out


def evaluate_t0_measure(quote: Quote, min_klines: List[KlineData]) -> dict:
    """做 T 可行性评估（简单三门槛：非单边 / 振幅够 / 区间够）。

    与 analyze_intraday 的单股做 T 测算同一套逻辑，供 scan_t0 批量扫描复用。
    注意：判「单边 vs 震荡」直接用 5 分钟均线排列，不能用 detect_market_regime——
    它的 bb_width<5% 阈值按日K校准，喂 5 分钟K线时几乎恒判「窄幅震荡」，导致 ✅ 误杀。

    Returns:
        {"suitable": bool, "reasons": [str], "support": float|None,
         "resistance": float|None, "atr": float|None, "amp": float|None,
         "pos": float|None, "ma_align": str, "min_amp": float,
         "buy_price": float, "sell_price": float}
    """
    sr = calc_support_resistance(min_klines, lookback=40)
    tech = get_technical_summary(quote, min_klines)
    price = quote.price or quote.pre_close or 0

    is_etf = quote.type and "ETF" in quote.type
    min_amp = 0.8 if is_etf else 1.5
    amp = pos = None
    if quote.high and quote.low and quote.pre_close and quote.high > quote.low:
        amp = (quote.high - quote.low) / quote.pre_close * 100
        pos = (price - quote.low) / (quote.high - quote.low) * 100

    ma_align = tech.ma_alignment
    is_trend = ma_align in ("多头排列", "空头排列")

    reasons: list[str] = []
    if price <= 0:
        reasons.append("无有效现价")
    if is_trend:
        reasons.append(f"单边行情({ma_align})，做 T 易踏空/套牢")
    elif ma_align == "数据不足":
        reasons.append("5 分钟均线数据不足，无法判断单边/震荡，暂不建议做 T")
    if amp is None or amp < min_amp:
        if amp is None:
            reasons.append(f"日内振幅不足(无高低价，门槛 {min_amp}%)")
        else:
            reasons.append(f"日内振幅不足({amp:.2f}% < {min_amp}%)，无利润空间")
    if sr.support is None or sr.resistance is None:
        reasons.append("无有效支撑/压力位")
    elif price > 0:
        width_pct = (sr.resistance - sr.support) / price * 100
        if width_pct < 0.8:
            reasons.append(f"支撑压力区间过窄({width_pct:.2f}% < 0.8%)，无利润空间")

    # ---- 分时量能维度（硬门槛：量价背离 / 放量滞涨 → 不适合做T）----
    vol_info = analyze_intraday_volume(min_klines)
    if vol_info["ok"] and vol_info["vol_price"] == "上涨缩量、下跌放量（出货/抛压，追高无力）":
        reasons.append("量价背离：上涨缩量/下跌放量，追高易被套")
    if vol_info["ok"] and (vol_info.get("stagflation_count") or 0) >= 2:
        reasons.append(f"放量滞涨 {vol_info['stagflation_count']} 根：放量却涨不动，上方抛压重，做T易被套")

    suggested = (_compute_suggested_prices(sr, price, quote) if price > 0
                 else {"buy_price": 0.0, "sell_price": 0.0})

    return {
        "suitable": not reasons,
        "reasons": reasons,
        "support": sr.support,
        "resistance": sr.resistance,
        "atr": sr.atr,
        "amp": round(amp, 2) if amp is not None else None,
        "pos": round(pos, 0) if pos is not None else None,
        "ma_align": ma_align,
        "min_amp": min_amp,
        "buy_price": suggested["buy_price"],
        "sell_price": suggested["sell_price"],
        "vol_trend": vol_info.get("trend", "数据不足"),
        "vol_price": vol_info.get("vol_price", "数据不足"),
        "vol_tail": vol_info.get("tail", "数据不足"),
        "vol_stagflation": vol_info.get("stagflation", "数据不足"),
        "vol_stagflation_count": vol_info.get("stagflation_count", 0) or 0,
        "vol_absorption": vol_info.get("absorption", "数据不足"),
        "vol_absorption_count": vol_info.get("absorption_count", 0) or 0,
    }


def suggested_position_price(klines: List[KlineData], price: float, action: str) -> float:
    """根据日K支撑压力位计算加减仓建议挂单价。

    加仓 → 加仓挂单价：下方最近支撑 + ATR/4 缓冲（不高于现价）
    减仓 → 减仓挂单价：上方最近压力 − ATR/4 缓冲（不低于现价）
    """
    try:
        sr = calc_support_resistance(klines, lookback=20, price=price)
    except Exception:
        sr = None

    atr = (sr.atr if sr and sr.atr else price * 0.01)
    if action == PositionSignal.ACTION_ADD:
        if sr and sr.support:
            suggested = sr.support + atr / 4
            return round(min(suggested, price), 3)
        return round(price * 0.99, 3)  # 无支撑，现价下方 1% 低吸
    # 减仓
    if sr and sr.resistance:
        suggested = sr.resistance - atr / 4
        return round(max(suggested, price), 3)
    return round(price * 1.01, 3)  # 无压力，现价上方 1% 高抛


def suggested_position_range(klines: List[KlineData], price: float, action: str) -> tuple[float, float]:
    """根据日K支撑压力位计算加减仓建议挂单区间 (low, high)。

    加仓 → 买入区间：下方支撑 ~ 支撑+ATR/2（不高于现价），支撑上方分批低吸
    减仓 → 卖出区间：压力-ATR/2 ~ 上方压力（不低于现价），压力下方分批高抛
    无支撑/压力时用现价 ±1~2% 兜底。返回的 (low, high) 已 round 到 3 位。
    """
    try:
        sr = calc_support_resistance(klines, lookback=20, price=price)
    except Exception:
        sr = None
    atr = (sr.atr if sr and sr.atr else price * 0.01)

    if action == PositionSignal.ACTION_ADD:
        support = (sr.support if sr and sr.support else price * 0.98)
        low = round(support, 3)
        high = round(min(support + atr / 2, price), 3)
        if high <= low:  # 区间异常（支撑贴近现价）时退回 [low, price]
            high = round(price, 3)
        return low, high
    # 减仓
    resistance = (sr.resistance if sr and sr.resistance else price * 1.02)
    low = round(max(price, resistance - atr / 2), 3)
    high = round(resistance, 3)
    if low >= high:  # 区间异常（压力贴近现价）时退回 [price, high]
        low = round(price, 3)
    return low, high


def evaluate_position_signal(item: WatchItem, quote: Quote,
                             daily_klines: Optional[List[KlineData]],
                             min_klines: Optional[List[KlineData]] = None) -> Optional[PositionSignal]:
    """评估单个持仓的加减仓信号（基于日K周期阶段 detect_stage + 关键位状态机）。

    纯函数，供实时线程与 scan_position 批量扫描共用。
    可选传入 min_klines（5 分钟 K 线）做分时量价软提示——仅追加到 reasons，
    不改变 action/confidence（日K慢变量 + 分时快变量，时间尺度不同）。

    关键位状态机（app/key_level_state.py）在阶段动作之上做修正：
      - 阶段 reduce + 冲过压力 / 支撑稳住 → hold（继续持有 / 暂缓卖出）
      - 阶段 add + 压力受阻 / 跌破支撑 / 测试中 → defer_add（暂缓加仓）
      - 阶段无动作（主升浪/震荡市）+ 压力受阻 / 跌破支撑 → reduce
      - 阶段无动作（主升浪，非熊市）+ 支撑稳住 → add（回踩加仓）
    """
    price = quote.price or quote.pre_close or 0
    if price <= 0:
        return None
    if not daily_klines or len(daily_klines) < 20:
        return None

    try:
        stage_result = detect_stage(daily_klines)
    except Exception as e:
        log.debug(f"加减仓阶段判定失败 {item.code}: {e}")
        return None

    base_action = _STAGE_TO_ACTION.get(stage_result.stage)
    # 始终取 regime（即使阶段无动作，关键位派生信号也需要熊市门控）
    gate = gate_position(item.code, stage_result.stage, base_action or "")
    gate_note = ""
    if base_action and not gate["ok"]:
        log.info(f"regime 抑制 {item.code} {stage_result.stage}: {gate['note']}")
        gate_note = f"阶段[{stage_result.stage}]信号被regime抑制：{gate['note']}"
        base_action = None

    # 关键位状态机：日K结构性关键位 → 状态/倾向 → 叠加到阶段动作
    try:
        kl_state = evaluate_key_level_state(daily_klines, price)
    except Exception as e:
        log.debug(f"关键位状态判定失败 {item.code}: {e}")
        kl_state = KeyLevelState()
        kl_state.valid = False
    adj = apply_key_level_to_stage(
        base_action, stage_result.stage, kl_state,
        base_confidence=stage_result.confidence,
        regime=gate.get("regime", ""),
    )
    action = adj.action
    if not action:
        return None
    confidence = adj.confidence

    reasons = list(adj.notes) + list(stage_result.reasons or [])
    if gate_note:
        reasons.append(gate_note)
    # 左侧加仓信号补一句操作口径：区分「埋伏」与「接刀」，避免与 detect_stage 原文冲突
    if action == PositionSignal.ACTION_ADD:
        if stage_result.stage == "磨底期":
            reasons.insert(0, "左侧埋伏：缩量超卖抛压衰竭，分批、破位止损")
        elif stage_result.stage == "下跌期":
            reasons.insert(0, "左侧接刀：仍在下跌，仅轻仓试探、破位止损")

    is_add_side = action in (PositionSignal.ACTION_ADD, PositionSignal.ACTION_DEFER_ADD)
    is_reduce_side = action in (PositionSignal.ACTION_REDUCE, PositionSignal.ACTION_HOLD)
    is_hold = action == PositionSignal.ACTION_HOLD

    # 分时量价软提示（仅作时机参考，不改阶段判定）
    vol_stagflation = "数据不足"
    vol_stagflation_count = 0
    vol_absorption = "数据不足"
    vol_absorption_count = 0
    if min_klines:
        try:
            vol_info = analyze_intraday_volume(min_klines)
        except Exception:
            vol_info = {"ok": False, "vol_price": ""}
        vol_stagflation = vol_info.get("stagflation", "数据不足")
        vol_stagflation_count = vol_info.get("stagflation_count", 0) or 0
        vol_absorption = vol_info.get("absorption", "数据不足")
        vol_absorption_count = vol_info.get("absorption_count", 0) or 0
        if vol_info.get("ok") and vol_info.get("vol_price", "").startswith("上涨缩量、下跌放量"):
            if is_add_side:
                reasons.append("分时量价背离：价涨缩量/下跌放量，诱多嫌疑，暂缓加仓等放量确认")
            elif is_hold:
                reasons.append("分时量价背离：价涨缩量/下跌放量，若关键位失守则减仓")
            else:
                reasons.append("分时量价背离：价涨缩量/下跌放量，派发确认，减仓更坚决")
        if vol_info.get("ok") and vol_stagflation_count >= 2:
            if is_add_side:
                reasons.append("分时放量滞涨：放量却涨不动，上方抛压重，暂缓加仓等消化")
            elif is_hold:
                reasons.append("分时放量滞涨：放量却涨不动，上方抛压重，关注压力位能否突破")
            else:
                reasons.append("分时放量滞涨：放量却涨不动，派发确认，减仓更坚决")
        if vol_info.get("ok") and vol_absorption_count >= 2:
            if is_add_side:
                reasons.append("分时放量止跌：放量却跌不动，下方承接，加仓可更积极")
            elif is_hold:
                reasons.append("分时放量止跌：放量却跌不动，下方承接")
            else:
                reasons.append("分时放量止跌：下方承接、抛压被消化，暂缓减仓观察")

    # 分时资金路径软提示（本地 1 分钟资金流；仅追加 reasons，不改 stage/action/confidence）
    flow_path = ""
    try:
        from app import flow_shape as FS
        _series = FS.read_series(item.code)
        if _series:
            _shape = FS.compute_shape(_series, session=FS.guess_session(_series[-1]["ts"]))
            _sig = FS.classify_shape_signal(_shape, getattr(quote, "main_net_inflow", None))
            if _sig:
                flow_path = f"{_sig[0]}·{_sig[1]}"
                _detail = _sig[1]
                if is_add_side:
                    if _sig[0] == "偏空":
                        reasons.append(f"分时资金路径偏空：{_detail}，暂缓加仓/等资金转正")
                    elif _sig[0] == "偏多":
                        reasons.append(f"分时资金路径偏多：{_detail}，加仓确认度提升")
                    else:
                        reasons.append(f"分时资金路径：{_detail}")
                elif is_hold:
                    if _sig[0] == "偏多":
                        reasons.append(f"分时资金路径偏多：{_detail}，支撑企稳/暂缓卖出依据增强")
                    elif _sig[0] == "偏空":
                        reasons.append(f"分时资金路径偏空：{_detail}，若关键位失守应减仓")
                    else:
                        reasons.append(f"分时资金路径：{_detail}")
                else:
                    if _sig[0] == "偏多":
                        reasons.append(f"分时资金路径偏多：{_detail}，减仓可等反抽")
                    elif _sig[0] == "偏空":
                        reasons.append(f"分时资金路径偏空：{_detail}，减仓更坚决")
                    else:
                        reasons.append(f"分时资金路径：{_detail}")
    except Exception:
        pass

    # 建议挂单区间：仅 add/reduce 给执行挂单价；hold/defer_add 为暂缓类，靠 reasons 里的触发价
    if action in (PositionSignal.ACTION_ADD, PositionSignal.ACTION_REDUCE):
        suggested = suggested_position_price(daily_klines, price, action)
        suggested_low, suggested_high = suggested_position_range(daily_klines, price, action)
    else:
        suggested = 0.0
        suggested_low = suggested_high = 0.0

    return PositionSignal(
        code=item.code, name=item.name, action=action,
        stage=stage_result.stage, confidence=confidence,
        reasons=reasons, price=price, suggested_price=suggested,
        suggested_low=suggested_low, suggested_high=suggested_high,
        regime=gate.get("regime", ""),
        vol_stagflation=vol_stagflation, vol_stagflation_count=vol_stagflation_count,
        vol_absorption=vol_absorption, vol_absorption_count=vol_absorption_count,
        flow_path=flow_path,
        key_level_state=kl_state.state if kl_state.valid else "",
        key_level_label=kl_state.label if kl_state.valid else "",
        key_level_detail=kl_state.detail if kl_state.valid else "",
        key_level_level=kl_state.level if kl_state.valid else None,
        key_level_stance=kl_state.stance if kl_state.valid else "",
        key_level_override=adj.override,
        action_label_override=adj.label_override,
    )


def group_position_signals(signals: list[PositionSignal]):
    """按动作分组（每组按置信度降序）：返回 [(action, 标题, [PositionSignal])]。

    供盯盘线程打印/推送与 scan_position 批量扫描共用，保证分组口径一致。
    """
    def _sorted(action: str) -> list[PositionSignal]:
        out = [s for s in signals if s.action == action]
        out.sort(key=lambda s: s.confidence, reverse=True)
        return out

    return [
        (PositionSignal.ACTION_ADD, "🟢 加仓", _sorted(PositionSignal.ACTION_ADD)),
        (PositionSignal.ACTION_REDUCE, "🔴 减仓", _sorted(PositionSignal.ACTION_REDUCE)),
        (PositionSignal.ACTION_HOLD, "🔵 继续持有/暂缓卖出", _sorted(PositionSignal.ACTION_HOLD)),
        (PositionSignal.ACTION_DEFER_ADD, "🟠 暂缓加仓", _sorted(PositionSignal.ACTION_DEFER_ADD)),
    ]


def position_suggest_text(s: PositionSignal, *, bold: bool = False) -> str:
    """add/reduce 的执行挂单提示；hold/defer_add 为暂缓类，不给挂单价（触发价写在 reasons）。"""
    if s.action not in (PositionSignal.ACTION_ADD, PositionSignal.ACTION_REDUCE):
        return ""
    side = "加仓" if s.action == PositionSignal.ACTION_ADD else "减仓"
    if s.suggested_high > s.suggested_low > 0 and (s.suggested_high - s.suggested_low) >= 0.005:
        rng = f"{s.suggested_low:.2f}~{s.suggested_high:.2f}"
        if bold:
            return f"｜建议{side}挂单区间 **{rng}**"
        return f"  建议{side}挂单区间 {rng}"
    if s.suggested_price > 0:
        if bold:
            return f"｜建议{side}挂单价 **{s.suggested_price:.2f}**"
        return f"  建议{side}挂单价 {s.suggested_price:.2f}"
    return ""


class T0MonitorThread(threading.Thread):
    """
    做T监控线程

    定时扫描持仓标的，计算支撑压力位（基于5分钟K线），识别做T买入/卖出信号。
    """

    # 5分钟K线缓存刷新间隔（秒）
    KLINE_CACHE_TTL = 300
    # 日K缓存刷新间隔（秒）——加减仓用，日K慢变、无需频繁刷新
    DAILY_CACHE_TTL = 300
    # 15分钟K线缓存刷新间隔（秒）——趋势过滤用，15min一天仅16根、慢变，无需频繁刷新
    TREND_CACHE_TTL = 900

    def __init__(self,
                 watch_items: List[WatchItem],
                 data_pool: SharedDataPool,
                 interval: int = 30,
                 enable_sound: bool = True,
                 enable_push: bool = False,
                 sessions: Optional[dict] = None,
                 t0_enabled: bool = True,
                 position_enabled: bool = False,
                 position_push: bool = False,
                 position_interval: int = 300,
                 top_radar_enabled: bool = True,
                 top_radar_push: bool = False,
                 top_radar_interval: int = 60,
                 top_radar_extra_codes: Optional[List[str]] = None):
        """
        初始化做T监控线程

        Args:
            watch_items: 监控标的列表
            data_pool: 共享数据池（用于行情价格）
            interval: 扫描间隔（秒），默认30秒
            enable_sound: 是否启用声音提示
            enable_push: 是否启用微信推送（做T信号）
            sessions: 交易时段配置（用于收盘后停止扫描）
            t0_enabled: 是否启用做T信号扫描（False 时仅做加减仓扫描）
            position_enabled: 是否启用加减仓监控（持仓 + 日K周期阶段）
            position_push: 是否启用加减仓信号微信推送
            position_interval: 加减仓扫描节流间隔（秒），默认300秒
            top_radar_enabled: 是否启用日内顶部雷达
            top_radar_push: 顶部雷达是否推送微信
            top_radar_interval: 顶部雷达扫描节流间隔（秒），默认60秒
            top_radar_extra_codes: 额外纳入顶部雷达的代码（如自选高β股）
        """
        super().__init__(daemon=True, name="T0Monitor")
        self._watch_items = watch_items
        self._data_pool = data_pool
        self._interval = interval
        self._enable_sound = enable_sound
        self._enable_push = enable_push
        self._t0_enabled = t0_enabled
        self._sessions = sessions
        self._running = False
        self._last_signals: Dict[str, T0Signal] = {}
        self._last_signal_time: Dict[str, float] = {}   # 信号冷却计时
        # 信号事件落库节流：{(code, signal_type): last_event_ts}
        self._last_event_ts: Dict[tuple, float] = {}
        # 5分钟K线缓存：{code: (klines, fetch_time)}
        self._klines_cache: Dict[str, tuple[List[KlineData], float]] = {}
        # 15分钟K线缓存：{code: (klines, fetch_time)}——跨日趋势过滤用
        self._trend_cache: Dict[str, tuple[List[KlineData], float]] = {}
        # 加减仓：日K缓存 + 信号缓存 + 节流计时
        self._position_enabled = position_enabled
        self._position_push = position_push
        self._position_interval = max(30, int(position_interval))
        self._daily_cache: Dict[str, tuple[List[KlineData], float]] = {}
        self._last_position_signals: Dict[str, PositionSignal] = {}
        self._last_position_scan_ts = 0.0
        # 日内顶部雷达
        self._top_enabled = top_radar_enabled
        self._top_push = top_radar_push
        self._top_interval = max(30, int(top_radar_interval))
        self._top_extra_codes = [c for c in (top_radar_extra_codes or []) if c]
        self._top_cache: Dict[str, tuple[List[KlineData], float]] = {}
        # {code: (level, alert_ts, price)}，用于「只升级/冷却后才再报」
        self._top_last_alert: Dict[str, tuple[str, float, float]] = {}
        self._top_last_states: Dict[str, TopState] = {}
        # 日内底部雷达（镜像）
        self._bottom_last_alert: Dict[str, tuple[str, float, float]] = {}
        self._bottom_last_states: Dict[str, BottomState] = {}
        self._top_last_scan_ts = 0.0
        self._top_day = ""
        self._stop_event = threading.Event()
        # 候选面板缓冲：一轮扫描内所有候选（含未触发）先攒着，收尾一次批量落库
        self._panel_rows: List[dict] = []

    @property
    def running(self) -> bool:
        """返回线程是否正在运行"""
        return self._running

    def start(self):
        """启动线程"""
        log.info(f"做T监控线程启动（5min K线），扫描间隔: {self._interval}秒")
        self._running = True
        super().start()

    def stop(self):
        """停止线程"""
        log.info("做T监控线程停止中...")
        self._running = False
        self._stop_event.set()
        # 最多等一个扫描间隔+缓冲，避免残留扫描/推送
        self.join(timeout=self._interval + 5)

    def run(self):
        """线程主循环"""
        while self._running:
            try:
                self._scan()
            except Exception as e:
                log.error(f"做T监控扫描失败: {e}")

            # 用 Event.wait 替代 sleep：stop() 可立即打断，不残留一轮
            self._stop_event.wait(self._interval)

        log.info("做T监控线程已停止")

    def _get_t0_klines(self, item: WatchItem) -> Optional[List[KlineData]]:
        """获取做T用的5分钟K线（带缓存）

        每次刷新时带 0.3s 间隔避免触发频率限制。
        """
        now = time.time()
        cached = self._klines_cache.get(item.code)
        if cached and (now - cached[1]) < self.KLINE_CACHE_TTL:
            return cached[0]

        try:
            # 5分钟K线，取 80 根覆盖约 1.7 个交易日
            time.sleep(0.3)  # 降低请求频率，避免 Sina 456 限频
            klines = fetch_historical_kline(item.code, item.market, days=2, scale=5)
            if klines:
                self._klines_cache[item.code] = (klines, now)
                log.debug(f"T0 K线刷新: {item.code} ({len(klines)}根5min)")
                return klines
        except Exception as e:
            log.warning(f"T0 K线获取失败 {item.code}: {e}")

        # 返回旧缓存（即使过期也比没有好）
        if cached:
            return cached[0]
        return None

    def _get_trend_klines(self, item: WatchItem) -> Optional[List[KlineData]]:
        """获取做T用的15分钟K线（带缓存），供跨日趋势过滤。

        15min 一天仅 16 根，数据慢变，缓存 TTL 比 5min 更长；返回 120 根覆盖约
        7.5 个交易日，足够算 MA20/MA60 确认跨日方向。
        """
        now = time.time()
        cached = self._trend_cache.get(item.code)
        if cached and (now - cached[1]) < self.TREND_CACHE_TTL:
            return cached[0]

        try:
            time.sleep(0.3)  # 降低请求频率，避免 Sina 456 限频
            klines = fetch_historical_kline(item.code, item.market, days=5, scale=15)
            if klines:
                self._trend_cache[item.code] = (klines, now)
                log.debug(f"T0 15min趋势K线刷新: {item.code} ({len(klines)}根)")
                return klines
        except Exception as e:
            log.warning(f"T0 15min趋势K线获取失败 {item.code}: {e}")

        # 返回旧缓存（即使过期也比没有好）
        if cached:
            return cached[0]
        return None

    def _scan(self):
        """扫描所有标的，识别做T信号，一轮只发一次通知"""
        # 交易时段检查：收盘后停止扫描，避免用停更数据重复发信号
        if self._sessions:
            from app.helpers import is_trading_time
            from datetime import datetime as _dt
            in_trading, reason = is_trading_time(_dt.now(), self._sessions)
            if not in_trading:
                log.debug(f"T0 非交易时段({reason})，跳过扫描")
                self._flush_panel_rows()  # 收盘后把上一轮余下的候选补落库
                return

        if not self._data_pool.is_fresh(max_age=120):
            log.debug("数据池数据过期，跳过扫描")
            self._flush_panel_rows()
            return

        if self._t0_enabled:
            log.debug("开始做T信号扫描...")

            signals: list[T0Signal] = []

            for item in self._watch_items:
                quote = self._data_pool.get_quote(item.code)
                if quote is None:
                    continue

                # 使用5分钟K线（非共享池中的60分钟K线）
                # 每个标的首次获取带0.3s间隔
                t0_klines = self._get_t0_klines(item)
                if t0_klines is None:
                    continue

                signal = self._evaluate_signal(item, quote, t0_klines)

                if signal and signal.signal_type != T0Signal.SIGNAL_NONE:
                    signals.append(signal)

            if signals:
                self._handle_signals(signals)

        # 加减仓信号（持仓 + 日K周期阶段，节流扫描）
        if self._position_enabled:
            pos_signals = self._scan_position_signals()
            if pos_signals:
                self._handle_position_signals(pos_signals)
            self._record_flow_path_alerts()

        # 日内顶部/底部雷达（指数 + 高β持仓，节流扫描）
        if self._top_enabled:
            self._scan_intraday_reversal()

        # 每轮扫描后写信号快照，供盘中随时查询最新挂单价/支撑压力
        self._write_snapshot()
        self._flush_panel_rows()

    # ========================================================
    # 候选面板（长期落库：全量候选而非仅触发事件，供离线重放规则）
    # ========================================================

    def _record_t0_candidate(self, item: WatchItem, quote: Quote, cand: dict,
                             sig: Optional[T0Signal], reason: str):
        """把单个标的的本轮做T候选（含被过滤/未触发的）记进面板缓冲。"""
        try:
            ts = float(cand.get("ts") or time.time())
            dt = datetime.fromtimestamp(ts)
            feats = {k: v for k, v in cand.items()
                     if k not in ("code", "name", "ts")}
            feats["reject_reason"] = reason
            if sig is not None:
                feats["resonance_count"] = sig.resonance_count
                feats["resonance_axes"] = sig.resonance_axes
                feats["space_pct"] = sig.space_pct
                feats["conflict"] = sig.conflict
            self._panel_rows.append({
                "kind": "t0",
                "code": item.code,
                "name": item.name,
                "bar_key": intraday_panel.bar_key_of(ts),
                "date": dt.strftime("%Y-%m-%d"),
                "time": dt.strftime("%H:%M:%S"),
                "ts": ts,
                "price": cand.get("price"),
                "signal": sig.signal_type if sig is not None else "none",
                "label": reason,
                "applicable": None,
                "features": feats,
                "factor_version": intraday_panel.T0_FACTOR_VERSION,
            })
        except Exception:
            pass

    def _record_level_candidate(self, kind: str, st, date_str: str):
        """把顶部/底部雷达本轮状态（含 level 为空的无信号状态）记进面板缓冲。"""
        try:
            rec = st.to_dict()
            ts = time.time()
            bar_time = str(rec.get("time") or "")
            bar_key = (f"{date_str} {bar_time}" if bar_time
                       else intraday_panel.bar_key_of(ts))
            feats = {k: v for k, v in rec.items()
                     if k not in ("code", "name", "price")}
            self._panel_rows.append({
                "kind": kind,
                "code": st.code,
                "name": st.name,
                "bar_key": bar_key,
                "date": date_str,
                "time": datetime.now().strftime("%H:%M:%S"),
                "ts": ts,
                "price": st.price,
                "signal": st.level or "none",
                "label": rec.get("level_label") or "",
                "applicable": bool(st.applicable),
                "features": feats,
                "factor_version": (intraday_panel.TOP_FACTOR_VERSION
                                   if kind == "top" else intraday_panel.BOTTOM_FACTOR_VERSION),
            })
        except Exception:
            pass

    def _flush_panel_rows(self):
        """把本轮攒下的候选行一次性批量 upsert 进候选面板。"""
        rows, self._panel_rows = self._panel_rows, []
        if not rows:
            return
        try:
            intraday_panel.write_rows(rows)
        except Exception as e:
            log.debug(f"候选面板批量落库失败: {e}")

    def _write_snapshot(self):
        """把当前最新做T信号快照写到 state/t0_signals.json（覆盖写，供盘中查询）"""
        try:
            state_dir = Path(__file__).resolve().parent.parent / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            snap = {
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "signals": {},
            }
            for code, sig in self._last_signals.items():
                snap["signals"][code] = {
                    "name": sig.name,
                    "signal_type": sig.signal_type,
                    "price": round(sig.price, 3),
                    "buy_price": round(sig.buy_price, 3),
                    "sell_price": round(sig.sell_price, 3),
                    "support": round(sig.support, 3),
                    "resistance": round(sig.resistance, 3),
                    "risk_reward": sig.risk_reward,
                    "reason": sig.reason,
                    "bb_upper": round(sig.bb_upper, 3),
                    "bb_middle": round(sig.bb_middle, 3),
                    "bb_lower": round(sig.bb_lower, 3),
                    "bb_width": sig.bb_width,
                    "bb_signal": sig.bb_signal,
                    "bb_squeeze": sig.bb_squeeze,
                    "bb_squeeze_note": sig.bb_squeeze_note,
                    "vol_stagflation_count": sig.vol_stagflation_count,
                    "vol_absorption_count": sig.vol_absorption_count,
                    "prob": sig.prob,
                    "buy_count": sig.buy_count,
                    "sell_count": sig.sell_count,
                    "space_pct": sig.space_pct,
                    "trend_direction": sig.trend_direction,
                    "ma_align": sig.ma_align,
                    "sup_confluence": sig.sup_confluence,
                    "res_confluence": sig.res_confluence,
                    "conflict": sig.conflict,
                    "resonance_count": sig.resonance_count,
                    "resonance_axes": sig.resonance_axes,
                    "time": datetime.fromtimestamp(sig.timestamp).strftime("%H:%M:%S"),
                    "age_sec": int(time.time() - sig.timestamp),
                }
            with open(state_dir / "t0_signals.json", "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.warning(f"写做T信号快照失败: {e}")

    # ========================================================
    # 日内顶部雷达（指数 + 高β持仓）
    # ========================================================

    # 同一等级重复提醒的冷却（秒）；升级不受此限制。
    # L3 基本一天只报一次，避免下跌日下午每小时刷屏。
    TOP_COOLDOWN = {"L1": 1800, "L2": 3600, "L3": 14400}
    BOTTOM_COOLDOWN = {"B1": 1800, "B2": 3600, "B3": 14400}
    TOP_CACHE_TTL = 120

    def _top_targets(self) -> List[tuple]:
        """顶部雷达监控池：基准指数 + 高β持仓/自选 + 额外配置代码。"""
        targets: List[tuple] = []
        seen: set = set()

        for code, market, name, applicable in INDEX_TARGETS:
            targets.append((code, market, name, applicable))
            seen.add(code)

        for item in self._watch_items:
            if item.code in seen:
                continue
            # 港股/北交所缺可靠 5min 分钟源，跳过
            if getattr(item, "market", "") in ("HK", "BJ"):
                continue
            if not is_high_beta(item.code, item.name):
                continue
            targets.append((item.code, item.market, item.name, True))
            seen.add(item.code)
            self._add_sector_proxy(targets, seen, item.code, item.name)

        if self._top_extra_codes:
            from .helpers import _detect_market
            known = {i.code: i for i in self._watch_items}
            for code in self._top_extra_codes:
                if code in seen:
                    continue
                market = _detect_market(code, known[code].market if code in known else "")
                if market in ("HK", "BJ"):
                    continue
                name = known[code].name if code in known else code
                targets.append((code, market, name, is_high_beta(code, name)))
                seen.add(code)
                self._add_sector_proxy(targets, seen, code, name)
        return targets

    @staticmethod
    def _add_sector_proxy(targets: List[tuple], seen: set, code: str, name: str) -> None:
        """把持仓所属行业的代表 ETF 加入雷达池（用于行业级传导）。"""
        sector = sector_for(code, name)
        if not sector:
            return
        proxy = proxy_etf(sector)
        if not proxy:
            return
        pcode, pmarket, pname = proxy
        if pcode in seen:
            return
        targets.append((pcode, pmarket, pname, True))
        seen.add(pcode)

    def _get_top_klines(self, code: str, market: str) -> Optional[List[KlineData]]:
        """获取顶部雷达用的 5 分钟 K 线（带缓存）。"""
        now = time.time()
        cached = self._top_cache.get(code)
        if cached and (now - cached[1]) < self.TOP_CACHE_TTL:
            return cached[0]
        try:
            bars = fetch_historical_kline(code, market, days=2, scale=5)
            if bars:
                self._top_cache[code] = (bars, now)
                return bars
        except Exception as e:
            log.debug(f"顶部雷达K线获取失败 {code}: {e}")
        if cached:
            return cached[0]
        return None

    def _scan_intraday_reversal(self):
        """扫描指数与高β持仓的日内顶部/底部状态，只在新等级/冷却到期时提示。"""
        now = time.time()
        if now - self._top_last_scan_ts < self._top_interval:
            return
        self._top_last_scan_ts = now

        alerts: List[TopState] = []
        bottom_alerts: List[BottomState] = []
        today_str = datetime.now().strftime("%Y-%m-%d")
        for code, market, name, applicable in self._top_targets():
            bars = self._get_top_klines(code, market)
            if not bars:
                continue
            day = bars[-1].date[:10] if bars else ""
            # 只认当天数据：09:15~09:35 分钟源仍停留在昨日，避免把昨日
            # 顶部/底部当成今日信号推送
            if day != today_str:
                continue
            if self._top_day and day != self._top_day:
                self._top_last_alert.clear()
                self._top_last_states.clear()
                self._bottom_last_alert.clear()
                self._bottom_last_states.clear()
            self._top_day = day

            st = evaluate_top_state(code, name, bars, applicable=applicable)
            if st is not None:
                self._record_level_candidate("top", st, today_str)
                self._top_last_states[code] = st
                if st.level and st.applicable:
                    prev = self._top_last_alert.get(code)
                    cooldown = self.TOP_COOLDOWN.get(st.level, 1800)
                    if (prev is None
                            or should_alert(prev[0], st.level)
                            or (prev[0] == st.level and now - prev[1] >= cooldown)):
                        alerts.append(st)
                        self._top_last_alert[code] = (st.level, now, st.price)

            bst = evaluate_bottom_state(code, name, bars, applicable=applicable)
            if bst is not None:
                self._record_level_candidate("bottom", bst, today_str)
                self._bottom_last_states[code] = bst
                # B1 只在「潜在向上空间/盈亏比够大」时才推送，避免下跌日满地 B1 噪音；
                # 空间一般的 B1 仍留在快照/skill 里备查。
                if bst.level and bst.applicable and not (
                        bst.level == "B1" and not bst.space_large):
                    prev = self._bottom_last_alert.get(code)
                    cooldown = self.BOTTOM_COOLDOWN.get(bst.level, 1800)
                    upgraded = BOTTOM_RANK.get(bst.level, 0) > BOTTOM_RANK.get(prev[0], 0) if prev else True
                    if (prev is None or upgraded
                            or (prev[0] == bst.level and now - prev[1] >= cooldown)):
                        bottom_alerts.append(bst)
                        self._bottom_last_alert[code] = (bst.level, now, bst.price)

        # 上游（大盘/行业代理 ETF）→ 持仓的背景传导
        holdings = [
            (i.code, i.name) for i in self._watch_items
            if getattr(i, "market", "") not in ("HK", "BJ")
        ]
        context = build_context_warnings(self._top_last_states, holdings)

        if alerts:
            alerts.sort(key=lambda s: (-LEVEL_RANK.get(s.level, 0), s.retrace_pct))
            self._print_top_alerts(alerts, context)
            self._log_top_events(alerts, context)
            if self._top_push:
                self._push_top_alerts(alerts, context)

        if bottom_alerts:
            bottom_alerts.sort(
                key=lambda s: (-BOTTOM_RANK.get(s.level, 0), -(s.upside_pct or 0))
            )
            self._print_bottom_alerts(bottom_alerts)
            self._log_bottom_events(bottom_alerts)
            if self._top_push:
                self._push_bottom_alerts(bottom_alerts)

        self._write_top_snapshot(context)
        self._write_bottom_snapshot()

    def _flow_confirm(self, code: str, side: str) -> str:
        """分时资金流确认标签（顶部/底部），无数据返回 ""。"""
        try:
            from app import flow_shape as FS
            shape = FS.read_shape_for(code, session="intraday")
            if not shape:
                return ""
            return FS.confirmation_tag(shape, side)
        except Exception:
            return ""

    def _print_top_alerts(self, alerts: List[TopState],
                          context: Optional[List[TopContextWarning]] = None):
        """控制台醒目横幅：红底/黄框 + 逐标的触发链路 + 上游传导。"""
        from .presenter import Color

        now_str = datetime.now().strftime("%H:%M:%S")
        top_level = max((s.level for s in alerts), key=lambda lv: LEVEL_RANK.get(lv, 0))
        color = Color.RED if top_level == LEVEL_L3 else Color.YELLOW
        bar = "█" * 78

        print()
        print(f"{color}{bar}{Color.RESET}")
        print(f"{color}{Color.BOLD}  ⚡ 日内顶部雷达  {LEVEL_LABEL.get(top_level, top_level)}  "
              f"{now_str}{Color.RESET}")
        print(f"{color}{bar}{Color.RESET}")

        for st in alerts:
            icon = "🔴" if st.level == LEVEL_L3 else ("🟠" if st.level == LEVEL_L2 else "🟡")
            print(f"\n  {icon} {Color.BOLD}{st.name}({st.code}){Color.RESET}  "
                  f"{color}{LEVEL_LABEL.get(st.level, st.level)}{Color.RESET}")
            gap = f"  开盘缺口{st.gap_pct:+.2f}%" if st.gap_pct is not None else ""
            print(f"     现价 {st.price:.3f} | 日内高点 {st.day_high:.3f}@{st.high_time}"
                  f" | 距高 {st.retrace_pct:+.2f}%{gap}")
            _fc = self._flow_confirm(st.code, "top")
            if _fc:
                print(f"     {Color.DIM}资金确认: {_fc}{Color.RESET}")
            chain = [
                f"{hit.level} {hit.time}@{hit.price:.3f}"
                for hit in (st.l1, st.l2, st.l3) if hit
            ]
            if chain:
                print(f"     {' → '.join(chain)}")
            for r in st.reasons[:3]:
                print(f"     {Color.DIM}· {r}{Color.RESET}")
            if st.level == LEVEL_L2:
                print(f"     {Color.YELLOW}→ 高β持仓考虑减仓/止盈，做T不追多{Color.RESET}")
            elif st.level == LEVEL_L3:
                print(f"     {Color.RED}→ 下跌加速，优先降仓，勿抄底接飞刀{Color.RESET}")

        # 环境参照：权重是否护盘
        ctx = self._top_last_states.get("000016")
        if ctx and ctx.applicable is False:
            small = self._top_last_states.get("000852") or self._top_last_states.get("399006")
            if small:
                div = small.retrace_pct - ctx.retrace_pct
                note = "权重护盘、小票先崩（结构性风险）" if div < -0.5 else "大小盘同步走弱"
                print(f"\n  {Color.DIM}环境：上证50 距高{ctx.retrace_pct:+.2f}% vs "
                      f"{small.name} {small.retrace_pct:+.2f}% → {note}{Color.RESET}")

        # 上游传导：大盘/行业顶部 → 相关持仓（背景标注，不替代自身信号）
        if context:
            print(f"\n  {Color.CYAN}🌐 上游传导（背景标注，不替代个股自身信号）{Color.RESET}")
            for w in context[:12]:
                own = f"自身{w.own_level}" if w.own_level else "自身未触发"
                print(f"     {Color.CYAN}· {w.name}({w.code}){Color.RESET}  "
                      f"{Color.DIM}{own}  |  {w.summary}{Color.RESET}")
            if len(context) > 12:
                print(f"     {Color.DIM}… 另有 {len(context) - 12} 只{Color.RESET}")

        print(f"{color}{bar}{Color.RESET}")
        print(f"  {Color.DIM}L1=预警(勿追高)  L2=确认(考虑减仓)  L3=加速(优先降仓)"
              f" | 仅对高β品种有效，权重/红利不适用{Color.RESET}\n")

    def _push_top_alerts(self, alerts: List[TopState],
                         context: Optional[List[TopContextWarning]] = None):
        """推送日内顶部雷达到微信（Server酱）。"""
        sendkey = os.environ.get("SCT_SENDKEY")
        if not sendkey:
            log.debug("未配置 SCT_SENDKEY，跳过顶部雷达推送")
            return

        top_level = max((s.level for s in alerts), key=lambda lv: LEVEL_RANK.get(lv, 0))
        now_str = datetime.now().strftime("%m-%d %H:%M")
        names = " ".join(s.name for s in alerts[:3])
        title = f"⚡日内顶部 {LEVEL_LABEL.get(top_level, top_level)} | {names} | {now_str}"

        lines = [f"# ⚡ 日内顶部雷达（{LEVEL_LABEL.get(top_level, top_level)}）\n",
                 f"触发时间: {now_str}\n",
                 "| 标的 | 现价 | 日内高点 | 距高 | 触发链路 |",
                 "| --- | ---: | ---: | ---: | --- |"]
        for s in alerts:
            chain = " → ".join(
                f"{h.level} {h.time}" for h in (s.l1, s.l2, s.l3) if h
            ) or "--"
            lines.append(
                f"| {s.name}({s.code}) | {s.price:.3f} | {s.day_high:.3f}@{s.high_time} | "
                f"{s.retrace_pct:+.2f}% | {chain} |")
        lines.append("")
        for s in alerts:
            lines.append(f"**{s.name}**：{s.reasons[0] if s.reasons else ''}")

        if context:
            lines.append("")
            lines.append("## 🌐 上游传导（背景标注，不替代个股自身信号）")
            lines.append("")
            lines.append("| 持仓 | 自身 | 上游 |")
            lines.append("| --- | --- | --- |")
            for w in context[:12]:
                own = w.own_level or "未触发"
                lines.append(f"| {w.name}({w.code}) | {own} | {w.summary} |")
            if len(context) > 12:
                lines.append(f"| … | | 另有 {len(context) - 12} 只 |")

        lines.append("")
        lines.append("> L1=预警(勿追高) / L2=确认(高β持仓考虑减仓) / L3=加速(优先降仓)。"
                     "仅对创业板/中证1000/科创/高β主题有效，权重红利不适用。")
        content = "\n".join(lines)

        try:
            url = f"/{sendkey}.send"
            resp = serverchan_client.post(url, data={"title": title, "desp": content})
            if resp and resp.status_code == 200 and resp.json().get("code") == 0:
                log.info(f"日内顶部雷达推送成功: {len(alerts)}个信号")
            else:
                log.warning("日内顶部雷达推送失败")
        except Exception as e:
            log.error(f"日内顶部雷达推送异常: {e}")

    def _log_top_events(self, alerts: List[TopState],
                        context: Optional[List[TopContextWarning]] = None):
        """落库 state/intraday_top_events.jsonl，供回测/复盘。"""
        try:
            state_dir = Path(__file__).resolve().parent.parent / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            now = datetime.now()
            with open(state_dir / "intraday_top_events.jsonl", "a", encoding="utf-8") as f:
                for st in alerts:
                    rec = st.to_dict()
                    rec.update({
                        "event_ts": round(time.time(), 3),
                        "date": now.strftime("%Y-%m-%d"),
                        "event_time": now.strftime("%H:%M:%S"),
                        "flow_confirm": self._flow_confirm(st.code, "top"),
                    })
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            for st in alerts:
                # 同时落到 logs/watcher.log（watcher logger 才有文件 handler）
                watch_log.warning(
                    f"⚡ 日内顶部[{st.level_label}] {st.name}({st.code}) "
                    f"现价{st.price:.3f} 高点{st.day_high:.3f}@{st.high_time} "
                    f"距高{st.retrace_pct:+.2f}% | {st.reasons[0] if st.reasons else ''}"
                )
            if context:
                top = "；".join(f"{w.name}←{w.summary}" for w in context[:6])
                watch_log.warning(f"🌐 上游顶部传导 {len(context)} 只高β持仓：{top}")
        except Exception as e:
            log.warning(f"写日内顶部事件失败: {e}")

    def _write_top_snapshot(self, context: Optional[List[TopContextWarning]] = None):
        """写 state/intraday_top_signals.json（覆盖），供 skill 盘中查询。"""
        try:
            state_dir = Path(__file__).resolve().parent.parent / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            snap = {
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "states": {code: st.to_dict() for code, st in self._top_last_states.items()},
                "context": [w.to_dict() for w in (context or [])],
            }
            with open(state_dir / "intraday_top_signals.json", "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.debug(f"写日内顶部快照失败: {e}")

    # ---------- 日内底部雷达（镜像） ----------

    def _print_bottom_alerts(self, alerts: List[BottomState]):
        """控制台醒目横幅（绿色）：底部确认 + 向上空间/盈亏比。"""
        from .presenter import Color

        now_str = datetime.now().strftime("%H:%M:%S")
        top_level = max((s.level for s in alerts), key=lambda lv: BOTTOM_RANK.get(lv, 0))
        color = Color.GREEN if top_level != "B3" else f"{Color.BOLD}{Color.GREEN}"
        bar = "█" * 78

        print()
        print(f"{color}{bar}{Color.RESET}")
        print(f"{color}{Color.BOLD}  🌱 日内底部雷达  {BOTTOM_LABEL.get(top_level, top_level)}  "
              f"{now_str}{Color.RESET}")
        print(f"{color}{bar}{Color.RESET}")

        for st in alerts:
            icon = "💚" if st.level == "B3" else ("🟢" if st.level == "B2" else "🟡")
            print(f"\n  {icon} {Color.BOLD}{st.name}({st.code}){Color.RESET}  "
                  f"{color}{BOTTOM_LABEL.get(st.level, st.level)}{Color.RESET}")
            print(f"     现价 {st.price:.3f} | 日内低点 {st.day_low:.3f}@{st.low_time}"
                  f" | 反弹 {st.rebound_pct:+.2f}%")
            _fc = self._flow_confirm(st.code, "bottom")
            if _fc:
                print(f"     {Color.DIM}资金确认: {_fc}{Color.RESET}")
            chain = [
                f"{hit.level} {hit.time}@{hit.price:.3f}"
                for hit in (st.b1, st.b2, st.b3) if hit
            ]
            if chain:
                print(f"     {' → '.join(chain)}")
            for r in st.reasons[:3]:
                print(f"     {Color.DIM}· {r}{Color.RESET}")
            if st.upside_pct is not None:
                rr_txt = f" | 盈亏比 {st.rr:.1f}x" if st.rr else ""
                stop_txt = f" | 止损空间 {st.downside_pct:.2f}%" if st.downside_pct else ""
                if st.space_ok:
                    ok = f"{Color.GREEN}✅ 空间充足{Color.RESET}"
                elif st.level == "B1" and st.space_large:
                    ok = f"{Color.YELLOW}🟡 潜在空间充足（待确认）{Color.RESET}"
                else:
                    ok = f"{Color.DIM}空间一般{Color.RESET}"
                print(f"     向上空间 {st.upside_pct:+.2f}%（至 {st.overhead:.3f}）"
                      f"{stop_txt}{rr_txt}  {ok}")
            if st.level == "B2":
                print(f"     {Color.GREEN}→ 底部确认：可试仓/做T低吸，止损放信号低点{Color.RESET}")
            elif st.level == "B3":
                print(f"     {Color.GREEN}→ 底部启动：右侧确认，回踩不破 VWAP 可加{Color.RESET}")

        print(f"{color}{bar}{Color.RESET}")
        print(f"  {Color.DIM}B1=预警(停止杀跌)  B2=确认(试仓/低吸)  B3=启动(右侧加仓)"
              f" | 向上空间=到昨收/今开/早盘高点的最近压力{Color.RESET}\n")

    def _push_bottom_alerts(self, alerts: List[BottomState]):
        """推送日内底部雷达到微信（Server酱）。"""
        sendkey = os.environ.get("SCT_SENDKEY")
        if not sendkey:
            log.debug("未配置 SCT_SENDKEY，跳过底部雷达推送")
            return

        top_level = max((s.level for s in alerts), key=lambda lv: BOTTOM_RANK.get(lv, 0))
        now_str = datetime.now().strftime("%m-%d %H:%M")
        names = " ".join(s.name for s in alerts[:3])
        title = f"🌱日内底部 {BOTTOM_LABEL.get(top_level, top_level)} | {names} | {now_str}"

        lines = [f"# 🌱 日内底部雷达（{BOTTOM_LABEL.get(top_level, top_level)}）\n",
                 f"触发时间: {now_str}\n",
                 "| 标的 | 现价 | 日内低点 | 反弹 | 向上空间 | 盈亏比 | 链路 |",
                 "| --- | ---: | ---: | ---: | ---: | ---: | --- |"]
        for s in alerts:
            chain = " → ".join(f"{h.level} {h.time}" for h in (s.b1, s.b2, s.b3) if h) or "--"
            up = f"{s.upside_pct:+.2f}%" if s.upside_pct is not None else "--"
            rr = f"{s.rr:.1f}x" if s.rr else "--"
            lines.append(
                f"| {s.name}({s.code}) | {s.price:.3f} | {s.day_low:.3f}@{s.low_time} | "
                f"{s.rebound_pct:+.2f}% | {up} | {rr} | {chain} |")
        lines.append("")
        for s in alerts:
            if s.space_ok:
                flag = "✅空间充足"
            elif s.level == "B1" and s.space_large:
                flag = "🟡潜在空间充足(待确认)"
            else:
                flag = "空间一般"
            lines.append(f"**{s.name}**：{flag}；{s.reasons[0] if s.reasons else ''}")
        lines.append("")
        lines.append("> B1=预警(停止杀跌) / B2=确认(试仓/低吸，止损放信号低点) / "
                     "B3=启动(右侧加仓)。仅对高β品种有效。")
        content = "\n".join(lines)

        try:
            url = f"/{sendkey}.send"
            resp = serverchan_client.post(url, data={"title": title, "desp": content})
            if resp and resp.status_code == 200 and resp.json().get("code") == 0:
                log.info(f"日内底部雷达推送成功: {len(alerts)}个信号")
            else:
                log.warning("日内底部雷达推送失败")
        except Exception as e:
            log.error(f"日内底部雷达推送异常: {e}")

    def _log_bottom_events(self, alerts: List[BottomState]):
        """落库 state/intraday_bottom_events.jsonl + watcher.log。"""
        try:
            state_dir = Path(__file__).resolve().parent.parent / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            now = datetime.now()
            with open(state_dir / "intraday_bottom_events.jsonl", "a", encoding="utf-8") as f:
                for st in alerts:
                    rec = st.to_dict()
                    rec.update({
                        "event_ts": round(time.time(), 3),
                        "date": now.strftime("%Y-%m-%d"),
                        "event_time": now.strftime("%H:%M:%S"),
                        "flow_confirm": self._flow_confirm(st.code, "bottom"),
                    })
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            for st in alerts:
                up = f"{st.upside_pct:+.2f}%" if st.upside_pct is not None else "--"
                rr = f"{st.rr:.1f}x" if st.rr else "--"
                flag = (" ✅" if st.space_ok
                        else (" 🟡待确认" if st.level == "B1" and st.space_large else ""))
                watch_log.warning(
                    f"🌱 日内底部[{st.level_label}] {st.name}({st.code}) "
                    f"现价{st.price:.3f} 低点{st.day_low:.3f}@{st.low_time} "
                    f"反弹{st.rebound_pct:+.2f}% 空间{up} RR{rr}{flag}"
                    f" | {st.reasons[0] if st.reasons else ''}"
                )
        except Exception as e:
            log.warning(f"写日内底部事件失败: {e}")

    def _write_bottom_snapshot(self):
        """写 state/intraday_bottom_signals.json（覆盖），供 skill 盘中查询。"""
        try:
            state_dir = Path(__file__).resolve().parent.parent / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            snap = {
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "states": {code: st.to_dict() for code, st in self._bottom_last_states.items()},
            }
            with open(state_dir / "intraday_bottom_signals.json", "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.debug(f"写日内底部快照失败: {e}")

    def _log_signal_event(self, sig: T0Signal):
        """把新触发的做T信号追加到 state/t0_signal_events.jsonl。

        仅用于事后回测校准因子（不做实时评分）。同一方向 300 秒内只记一次，
        避免信号持续存在时每轮扫描都刷一条高度相关的样本。
        """
        try:
            key = (sig.code, sig.signal_type)
            now = time.time()
            if now - self._last_event_ts.get(key, 0) < 300:
                return
            self._last_event_ts[key] = now

            state_dir = Path(__file__).resolve().parent.parent / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            dt = datetime.fromtimestamp(sig.timestamp)
            rec = {
                "event_ts": round(sig.timestamp, 3),
                "date": dt.strftime("%Y-%m-%d"),
                "time": dt.strftime("%H:%M:%S"),
                "code": sig.code,
                "name": sig.name,
                "signal_type": sig.signal_type,
                "price": round(sig.price, 4),
                "buy_price": round(sig.buy_price, 4),
                "sell_price": round(sig.sell_price, 4),
                "support": round(sig.support, 4),
                "resistance": round(sig.resistance, 4),
                "risk_reward": sig.risk_reward,
                "space_pct": sig.space_pct,
                "prob": sig.prob,
                "buy_count": sig.buy_count,
                "sell_count": sig.sell_count,
                "trend_direction": sig.trend_direction,
                "ma_align": sig.ma_align,
                "sup_confluence": sig.sup_confluence,
                "res_confluence": sig.res_confluence,
                "conflict": sig.conflict,
                "resonance_count": sig.resonance_count,
                "resonance_axes": sig.resonance_axes,
                "bb_signal": sig.bb_signal,
                "bb_width": sig.bb_width,
                "bb_squeeze": sig.bb_squeeze,
                "vol_stagflation_count": sig.vol_stagflation_count,
                "vol_absorption_count": sig.vol_absorption_count,
                "reasons": sig.reason,
                "factor_version": 1,
            }
            with open(state_dir / "t0_signal_events.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:
            log.warning(f"写做T信号事件失败: {e}")

    def _evaluate_signal(self, item: WatchItem, quote: Quote,
                         t0_klines: List[KlineData]) -> Optional[T0Signal]:
        """评估单个标的的做T信号（基于5分钟K线）"""
        # 获取当前价格
        price = quote.price or quote.pre_close or 0
        now_ts = time.time()
        # 候选面板：不论最终是否触发，都把这轮算出的因子落一行（供离线重放规则）
        cand: dict = {
            "price": price,
            "ts": now_ts,
            "change_pct": getattr(quote, "change_pct", None),
            "amount": getattr(quote, "amount", None),
        }

        def _drop(reason: str):
            self._record_t0_candidate(item, quote, cand, None, reason)
            return None

        if price <= 0:
            return _drop("no_price")

        # 计算支撑压力位（传现价，取下方最近支撑/上方最近压力，避免最宽带失真）
        sr = calc_support_resistance(t0_klines, lookback=40, price=price)

        if sr.support is None or sr.resistance is None:
            return _drop("no_sr")
        cand.update({"support": sr.support, "resistance": sr.resistance, "atr": sr.atr})

        # 计算技术指标（基于5分钟K线）
        tech = get_technical_summary(quote, t0_klines)

        # 日内 BB 挤压（相对历史分位；短周期下绝对带宽 <5% 恒真，不能用绝对阈值）
        squeeze_info = calc_bollinger_squeeze(
            [k.close for k in t0_klines if k.close is not None]
        )
        bb_squeeze = bool(squeeze_info and squeeze_info["squeeze"])
        bb_squeeze_note = ""
        if squeeze_info:
            bb_squeeze_note = f"带宽{squeeze_info['width']:.1f}%/分位{squeeze_info['percentile']:.0f}%"
        cand.update({
            "bb_signal": tech.bb_signal or "",
            "bb_width": tech.bb_width,
            "bb_squeeze": bb_squeeze,
        })

        # 计算盈亏比：买入侧 reward=上方空间/risk=下方空间，卖出侧反过来。
        upside = sr.resistance - price   # 到压力的空间
        downside = price - sr.support    # 到支撑的空间
        if downside > 0:
            risk_reward = round(upside / downside, 2)   # 买入盈亏比
        else:
            risk_reward = 0.0  # 价格已跌破支撑
        if upside > 0:
            sell_risk_reward = round(downside / upside, 2)  # 卖出盈亏比
        else:
            sell_risk_reward = 0.0  # 价格已突破压力

        # 区间宽度至少需要覆盖交易成本 + 有利润空间
        range_width = sr.resistance - sr.support
        min_width = price * 0.008  # 至少 0.8%（覆盖双向成本 ~0.15% + 利润空间）
        cand.update({
            "risk_reward": risk_reward,
            "sell_risk_reward": sell_risk_reward,
            "range_width_pct": round(range_width / price * 100, 2) if price > 0 else None,
        })
        if range_width < min_width:
            return _drop("narrow_range")

        # 日内振幅检查：太小无利润空间，跳过
        intrabar = self._calc_intraday_bias(quote)
        if intrabar is None:
            return _drop("no_amplitude")
        if intrabar["amplitude_low"]:
            return _drop("low_amplitude")

        # 5分钟均线排列 → 单边/震荡。这里不能用 detect_market_regime 判「窄幅震荡」——
        # 它的 bb_width<5% 阈值按日K校准，喂 5 分钟K线时几乎恒判「窄幅震荡」，误杀全部信号。
        # 窄幅/无空间的过滤已由上面的 range_width 与 intrabar 振幅门槛覆盖。
        ma_align = tech.ma_alignment

        # 15分钟跨日趋势（日内波段持几小时，用 15min 确认跨日方向，过滤 5min 逆势噪音）
        trend_direction = 0  # +1 多头 / -1 空头 / 0 缠绕或数据不足
        trend_klines = self._get_trend_klines(item)
        if trend_klines:
            trend_ma = calc_ma_alignment(trend_klines)
            if trend_ma.alignment in ("多头排列", "多头回调"):
                trend_direction = 1
            elif trend_ma.alignment in ("空头排列", "空头反弹"):
                trend_direction = -1
        cand.update({"ma_align": ma_align, "trend_direction": trend_direction})

        # 计算建议挂单价格
        suggested = _compute_suggested_prices(sr, price, quote)

        # 判断买入信号
        buy_reasons = self._check_buy_conditions(quote, tech, sr, price, risk_reward, intrabar,
                                                 bb_squeeze=bb_squeeze, bb_squeeze_note=bb_squeeze_note)

        # 判断卖出信号
        sell_reasons = self._check_sell_conditions(quote, tech, sr, price, sell_risk_reward, intrabar,
                                                   bb_squeeze=bb_squeeze, bb_squeeze_note=bb_squeeze_note)

        # 分时放量滞涨/止跌（单根 bar 量价背离）：放量滞涨=上方抛压重→卖出理由，
        # 放量止跌=下方承接→买入理由。追加进条件，参与买卖方向比较。
        vol_info = analyze_intraday_volume(t0_klines)
        vol_stag_n = vol_absorption_n = 0
        if vol_info.get("ok"):
            vol_stag_n = vol_info.get("stagflation_count") or 0
            vol_absorption_n = vol_info.get("absorption_count") or 0
            if vol_stag_n >= 2:
                sell_reasons.append(f"分时放量滞涨{vol_stag_n}根(上方抛压重)")
            if vol_absorption_n >= 2:
                buy_reasons.append(f"分时放量止跌{vol_absorption_n}根(下方承接)")

        # 判断信号：选条件数更多的一方，附带概率和空间评估
        buy_count = len(buy_reasons)
        sell_count = len(sell_reasons)
        BUY_TOTAL = 13   # 买入总条件数
        SELL_TOTAL = 12  # 卖出总条件数
        cand.update({
            "buy_count": buy_count, "sell_count": sell_count,
            "vol_stagflation_count": vol_stag_n,
            "vol_absorption_count": vol_absorption_n,
        })

        # RR 门槛：根据支撑/压力强度动态调整
        # 强支撑（3重共振）→ 0.15, 中支撑（2重）→ 0.2, 弱支撑（单一）→ 0.3
        sup_info2 = self._find_nearby_strong_levels(price, sr, sr.atr or price * 0.02, is_buy=True)
        res_info2 = self._find_nearby_strong_levels(price, sr, sr.atr or price * 0.02, is_buy=False)
        sup_confluence = len([lv for lv, cnt, d in sup_info2.get("levels", []) if cnt >= 2])
        res_confluence = len([lv for lv, cnt, d in res_info2.get("levels", []) if cnt >= 2])
        MIN_RR_BUY = 0.15 if sup_confluence >= 2 else (0.2 if sup_confluence >= 1 else 0.3)
        MIN_RR_SELL = 0.15 if res_confluence >= 2 else (0.2 if res_confluence >= 1 else 0.3)

        # 市场状态自适应：5分钟均线排列判断单边趋势，趋势市调整 RR 阈值
        if ma_align == "多头排列":
            MIN_RR_BUY = max(0.10, MIN_RR_BUY - 0.05)  # 顺势买入门槛更低
            MIN_RR_SELL = min(0.40, MIN_RR_SELL + 0.10)  # 逆势卖出门槛更高
        elif ma_align == "空头排列":
            MIN_RR_BUY = min(0.40, MIN_RR_BUY + 0.10)
            MIN_RR_SELL = max(0.10, MIN_RR_SELL - 0.05)

        # 15分钟跨日趋势门控：顺势放松、逆势收紧（与 5min 逻辑对称）
        if trend_direction == 1:  # 15min 多头
            MIN_RR_BUY = max(0.10, MIN_RR_BUY - 0.05)  # 顺势做波段买入门槛更低
            MIN_RR_SELL = min(0.40, MIN_RR_SELL + 0.10)  # 逆大级别做空收紧
        elif trend_direction == -1:  # 15min 空头
            MIN_RR_BUY = min(0.40, MIN_RR_BUY + 0.10)  # 逆大级别抄底收紧
            MIN_RR_SELL = max(0.10, MIN_RR_SELL - 0.05)
        cand.update({
            "sup_confluence": sup_confluence, "res_confluence": res_confluence,
            "min_rr_buy": round(MIN_RR_BUY, 2), "min_rr_sell": round(MIN_RR_SELL, 2),
        })

        # 信号冷却：同一标的至少间隔 300 秒才允许翻转方向
        COOLDOWN_SEC = 300

        # 计算概率和空间（真实条件数略高于 BUY_TOTAL/SELL_TOTAL，clamp 到 100 防超）
        buy_prob = min(100, round(buy_count / BUY_TOTAL * 100)) if buy_count > 0 else 0
        sell_prob = min(100, round(sell_count / SELL_TOTAL * 100)) if sell_count > 0 else 0
        upside_pct = round((sr.resistance - price) / price * 100, 1) if price > 0 else 0
        downside_pct = round((price - sr.support) / price * 100, 1) if price > 0 else 0
        cand.update({
            "buy_prob": buy_prob, "sell_prob": sell_prob,
            "upside_pct": upside_pct, "downside_pct": downside_pct,
        })

        def _build_signal(reasons_list, sig_type, prob, space_pct, space_label, rr):
            reason = "; ".join(reasons_list)
            # 概率评估
            prob_label = "高" if prob >= 50 else ("中" if prob >= 30 else "低")
            prob_note = f"[概率{prob_label}({prob}%满足条件)]"
            # 空间评估
            if space_pct >= 3:
                space_note = f"[{space_label}空间大({space_pct}%)]"
            elif space_pct >= 1.5:
                space_note = f"[{space_label}空间中({space_pct}%)]"
            else:
                space_note = f"[{space_label}空间小({space_pct}%)]"
            # RR 过大警告：目标位太远，日内触及概率低
            rr_note = ""
            MAX_RR = 4.0
            if rr > MAX_RR:
                rr_note = f"[⚠️RR={rr:.1f}x目标偏远，日内触及概率低] "
            return f"{rr_note}{prob_note}{space_note} {reason}"

        # 冷却检查：同一标的短时间内不得翻转信号方向
        last_sig = self._last_signals.get(item.code)
        last_ts = self._last_signal_time.get(item.code, 0)
        in_cooldown = last_sig is not None and (now_ts - last_ts) < COOLDOWN_SEC

        def _mk_signal(sig_type: str, reason: str, rr: float,
                       reasons_list: List[str], conflict: bool = False) -> T0Signal:
            """构造做T信号，附加布林带信息与因子（供落库/回测）。"""
            is_buy = sig_type == T0Signal.SIGNAL_BUY
            axes = classify_axes(
                reasons_list, sig_type,
                trend_direction=trend_direction, ma_align=ma_align,
                bb_signal=tech.bb_signal or "", bb_squeeze=bb_squeeze,
                vol_stagflation_count=vol_stag_n,
                vol_absorption_count=vol_absorption_n,
            )
            return T0Signal(
                code=item.code, name=item.name, signal_type=sig_type,
                reason=reason, price=price, support=sr.support, resistance=sr.resistance,
                risk_reward=rr, buy_price=suggested["buy_price"], sell_price=suggested["sell_price"],
                bb_upper=tech.bb_upper or 0.0, bb_middle=tech.bb_middle or 0.0,
                bb_lower=tech.bb_lower or 0.0, bb_width=tech.bb_width,
                bb_signal=tech.bb_signal or "", bb_squeeze=bb_squeeze,
                bb_squeeze_note=bb_squeeze_note,
                vol_stagflation_count=vol_stag_n, vol_absorption_count=vol_absorption_n,
                prob=buy_prob if is_buy else sell_prob,
                buy_count=buy_count, sell_count=sell_count,
                space_pct=upside_pct if is_buy else downside_pct,
                trend_direction=trend_direction, ma_align=ma_align,
                sup_confluence=sup_confluence, res_confluence=res_confluence,
                conflict=conflict,
                resonance_count=_resonance_count(axes),
                resonance_axes=axes,
            )

        def _done(sig: T0Signal) -> T0Signal:
            """触发的信号也记进候选面板（含共振轴/空间等派生特征）。"""
            self._record_t0_candidate(item, quote, cand, sig, "signal")
            return sig

        if buy_count > sell_count and buy_reasons:
            # RR 过滤（动态门槛）
            if risk_reward < MIN_RR_BUY:
                log.debug(f"{item.name}: 买入条件{buy_count}个但RR={risk_reward}<{MIN_RR_BUY}(支撑{sup_confluence}重)，跳过")
                return _drop("rr_filter_buy")
            # 冷却过滤
            if in_cooldown and last_sig.signal_type == T0Signal.SIGNAL_SELL:
                log.info(f"{item.name}: 买入信号冷却中(上次为卖出，{now_ts-last_ts:.0f}秒前)")
                return _drop("cooldown")
            # 冲突标注
            conflict_note = ""
            if sell_count >= buy_count - 1 and sell_count >= 4:
                conflict_note = "⚠️多空分歧(买卖条件接近) "
            reason = conflict_note + _build_signal(buy_reasons, T0Signal.SIGNAL_BUY, buy_prob, upside_pct, "上涨", risk_reward)
            sig = _mk_signal(T0Signal.SIGNAL_BUY, reason, risk_reward, buy_reasons,
                             conflict=bool(conflict_note))
            self._last_signal_time[item.code] = now_ts
            return _done(sig)

        if sell_count > buy_count and sell_reasons:
            if sell_risk_reward < MIN_RR_SELL:
                log.debug(f"{item.name}: 卖出条件{sell_count}个但RR={sell_risk_reward}<{MIN_RR_SELL}(压力{res_confluence}重)，跳过")
                return _drop("rr_filter_sell")
            if in_cooldown and last_sig.signal_type == T0Signal.SIGNAL_BUY:
                log.info(f"{item.name}: 卖出信号冷却中(上次为买入，{now_ts-last_ts:.0f}秒前)")
                return _drop("cooldown")
            conflict_note = ""
            if buy_count >= sell_count - 1 and buy_count >= 4:
                conflict_note = "⚠️多空分歧(买卖条件接近) "
            reason = conflict_note + _build_signal(sell_reasons, T0Signal.SIGNAL_SELL, sell_prob, downside_pct, "下跌", sell_risk_reward)
            sig = _mk_signal(T0Signal.SIGNAL_SELL, reason, sell_risk_reward, sell_reasons,
                             conflict=bool(conflict_note))
            self._last_signal_time[item.code] = now_ts
            return _done(sig)

        # 条件数相等时，优先选有背离信号的（但也受RR限制）
        if buy_reasons and sell_reasons:
            buy_has_divergence = any("背离" in r for r in buy_reasons)
            sell_has_divergence = any("背离" in r for r in sell_reasons)
            if buy_has_divergence and not sell_has_divergence and risk_reward >= MIN_RR_BUY and not (in_cooldown and last_sig.signal_type == T0Signal.SIGNAL_SELL):
                reason = "⚠️多空分歧(背离偏多) " + _build_signal(buy_reasons, T0Signal.SIGNAL_BUY, buy_prob, upside_pct, "上涨", risk_reward)
                sig = _mk_signal(T0Signal.SIGNAL_BUY, reason, risk_reward, buy_reasons,
                                 conflict=True)
                self._last_signal_time[item.code] = now_ts
                return _done(sig)
            if sell_has_divergence and not buy_has_divergence and sell_risk_reward >= MIN_RR_SELL and not (in_cooldown and last_sig.signal_type == T0Signal.SIGNAL_BUY):
                reason = "⚠️多空分歧(背离偏空) " + _build_signal(sell_reasons, T0Signal.SIGNAL_SELL, sell_prob, downside_pct, "下跌", sell_risk_reward)
                sig = _mk_signal(T0Signal.SIGNAL_SELL, reason, sell_risk_reward, sell_reasons,
                                 conflict=True)
                self._last_signal_time[item.code] = now_ts
                return _done(sig)

        # 仅一侧有信号（也需要 RR 过滤）
        if buy_reasons and risk_reward >= MIN_RR_BUY and not (in_cooldown and last_sig.signal_type == T0Signal.SIGNAL_SELL):
            reason = _build_signal(buy_reasons, T0Signal.SIGNAL_BUY, buy_prob, upside_pct, "上涨", risk_reward)
            sig = _mk_signal(T0Signal.SIGNAL_BUY, reason, risk_reward, buy_reasons)
            self._last_signal_time[item.code] = now_ts
            return _done(sig)

        if sell_reasons and sell_risk_reward >= MIN_RR_SELL and not (in_cooldown and last_sig.signal_type == T0Signal.SIGNAL_BUY):
            reason = _build_signal(sell_reasons, T0Signal.SIGNAL_SELL, sell_prob, downside_pct, "下跌", sell_risk_reward)
            sig = _mk_signal(T0Signal.SIGNAL_SELL, reason, sell_risk_reward, sell_reasons)
            self._last_signal_time[item.code] = now_ts
            return _done(sig)

        return _drop("no_signal")

    # ---------------------------------------------------------------- 加减仓信号

    def _get_daily_klines(self, item: WatchItem) -> Optional[List[KlineData]]:
        """获取加减仓用的日K线（本地 duckdb + 远端补缺口，带缓存）"""
        now = time.time()
        cached = self._daily_cache.get(item.code)
        if cached and (now - cached[1]) < self.DAILY_CACHE_TTL:
            return cached[0]

        try:
            from .kline_local import fetch_daily_hybrid
            klines = fetch_daily_hybrid(item.code, item.market, days=60)
            if klines:
                self._daily_cache[item.code] = (klines, now)
                return klines
        except Exception as e:
            log.warning(f"加减仓日K获取失败 {item.code}: {e}")

        if cached:
            return cached[0]
        return None

    def _evaluate_position_signal(self, item: WatchItem, quote: Quote) -> Optional[PositionSignal]:
        """评估单个持仓的加减仓信号（基于日K周期阶段 detect_stage）"""
        klines = self._get_daily_klines(item)
        # 5 分钟 K 线 → 分时量价软提示（放量滞涨/止跌）；复用做T缓存的 K 线，不额外拉取
        min_klines = self._get_t0_klines(item)
        return evaluate_position_signal(item, quote, klines, min_klines)

    def _record_flow_path_alerts(self):
        """分时资金形态提醒（冲高派发/翻正回流）落 intraday_alerts.jsonl（与加减仓同节流）。"""
        now = time.time()
        if now - getattr(self, "_flow_path_last_ts", 0) < self._position_interval:
            return
        self._flow_path_last_ts = now
        items = [(i.code, i.name) for i in self._watch_items
                 if getattr(i, "market", "") not in ("HK", "BJ")]
        if not items:
            return
        quote_map = {}
        for code, _name in items:
            q = self._data_pool.get_quote(code)
            if q is not None:
                quote_map[code] = q
        try:
            from app.alert_journal import record_flow_path_alerts
            record_flow_path_alerts(items, quote_map=quote_map, dedup_sec=1800)
        except Exception as e:
            log.debug(f"写分时资金形态日志失败: {e}")

    def _scan_position_signals(self) -> list[PositionSignal]:
        """扫描持仓的加减仓信号（只对持仓，节流扫描）"""
        now = time.time()
        if now - self._last_position_scan_ts < self._position_interval:
            return []
        self._last_position_scan_ts = now

        signals: list[PositionSignal] = []
        for item in self._watch_items:
            # 加减仓只针对持仓（无持仓谈不上加/减）
            if getattr(item, "type", "") != "持仓":
                continue
            quote = self._data_pool.get_quote(item.code)
            if quote is None:
                continue
            sig = self._evaluate_position_signal(item, quote)
            if sig:
                signals.append(sig)
        return signals

    def _prune_position_signals(self, max_age: float = 1800):
        """清理过期的加减仓信号缓存"""
        now = time.time()
        stale = [c for c, s in self._last_position_signals.items() if now - s.timestamp > max_age]
        for c in stale:
            del self._last_position_signals[c]

    def _handle_position_signals(self, signals: list[PositionSignal]):
        """统一处理一轮扫描的加减仓信号，去重后发一次通知"""
        self._prune_position_signals(max_age=1800)

        new_signals: list[PositionSignal] = []
        for sig in signals:
            last = self._last_position_signals.get(sig.code)
            # 同一标的一段时间内不重复推送同一动作（加/减仓方向不变视为同一信号）
            if last and last.action == sig.action and last.is_valid(max_age=900):
                log.debug(f"跳过重复加减仓信号: {sig.code} {sig.action}")
                continue
            self._last_position_signals[sig.code] = sig
            new_signals.append(sig)

        if not new_signals:
            return

        # 加减仓信号落本地日志，避免只在控制台/推送里一闪而过
        try:
            from app.alert_journal import record_position_signals
            record_position_signals(new_signals, dedup_sec=1800)
        except Exception as e:
            log.debug(f"写加减仓信号日志失败: {e}")

        self._print_position_signals(new_signals)
        if self._position_push:
            self._push_position_signals(new_signals)

    def _print_position_signals(self, signals: list[PositionSignal]):
        """打印加减仓/关键位信号（醒目排版）"""
        now_str = datetime.now().strftime("%H:%M:%S")
        groups = group_position_signals(signals)
        counts = {a: len(g) for a, _label, g in groups}

        print(f"\n{'='*75}")
        print(f"  🚨 加减仓/关键位信号汇总（{now_str}）[日K周期阶段+关键位]")
        print(f"{'='*75}")
        for _action, _label, group in groups:
            for s in group:
                reasons = "；".join(s.reasons)
                sugg = position_suggest_text(s)
                kl_tag = f" 关键位[{s.key_level_label}]" if s.key_level_label else ""
                print(f"  {s.action_label}  {s.name}({s.code})  现价 {s.price:.2f}  "
                      f"阶段[{s.stage}]{kl_tag} 置信{s.confidence_label}({s.confidence}%){sugg}")
                if reasons:
                    print(f"      └─ {reasons}")
        print(f"{'='*75}\n")
        log.info("加减仓/关键位信号汇总: "
                 f"{counts.get(PositionSignal.ACTION_ADD, 0)}加仓, "
                 f"{counts.get(PositionSignal.ACTION_REDUCE, 0)}减仓, "
                 f"{counts.get(PositionSignal.ACTION_HOLD, 0)}暂缓卖出, "
                 f"{counts.get(PositionSignal.ACTION_DEFER_ADD, 0)}暂缓加仓")

    def _push_position_signals(self, signals: list[PositionSignal]):
        """推送加减仓/关键位信号到微信（醒目标题 + markdown 正文）"""
        sendkey = os.environ.get("SCT_SENDKEY")
        if not sendkey:
            log.debug("未配置 SCT_SENDKEY，跳过加减仓推送")
            return

        groups = group_position_signals(signals)
        now_str = datetime.now().strftime("%m-%d %H:%M")

        parts = []
        for action, _label, group in groups:
            if not group:
                continue
            emoji = {PositionSignal.ACTION_ADD: "🟢加仓",
                     PositionSignal.ACTION_REDUCE: "🔴减仓",
                     PositionSignal.ACTION_HOLD: "🔵暂缓卖",
                     PositionSignal.ACTION_DEFER_ADD: "🟠暂缓加"}.get(action, action)
            parts.append(f"{emoji}{len(group)}")
        title = f"🚨加减仓/关键位信号 {' '.join(parts)} | {now_str}"

        lines = ["# 🚨 加减仓/关键位信号（日K周期阶段+关键位）\n", f"扫描时间: {now_str}\n"]
        for action, label, group in groups:
            if not group:
                continue
            lines.append(f"## {label}\n")
            for s in group:
                reasons = "；".join(s.reasons)
                sugg = position_suggest_text(s, bold=True)
                kl_tag = f"｜关键位 **{s.key_level_label}**" if s.key_level_label else ""
                lines.append(f"- {s.action_label} **{s.name}({s.code})**  现价 {s.price:.2f}｜"
                             f"阶段 **{s.stage}**{kl_tag}｜置信 {s.confidence_label}({s.confidence}%){sugg}")
                if reasons:
                    lines.append(f"  > {reasons}")
            lines.append("")

        content = "\n".join(lines)

        try:
            # serverchan_client 已配置 base_url，用相对路径避免重复拼接域名
            url = f"/{sendkey}.send"
            resp = serverchan_client.post(url, data={"title": title, "desp": content})
            if resp and resp.status_code == 200 and resp.json().get("code") == 0:
                log.info(f"加减仓/关键位信号推送成功: {len(signals)}个信号")
            else:
                log.warning("加减仓信号推送失败")
        except Exception as e:
            log.error(f"加减仓信号推送异常: {e}")

    @staticmethod
    def _calc_buy_sell_ratio(bid_vol: Optional[float], ask_vol: Optional[float]) -> Optional[float]:
        """计算外盘/内盘比值（>1 表示主动买入占优）"""
        if bid_vol and ask_vol and ask_vol > 0:
            return round(bid_vol / ask_vol, 2)
        return None

    @staticmethod
    def _calc_intraday_bias(quote: Quote) -> Optional[dict]:
        """计算日内位置与振幅"""
        if not (quote.high and quote.low and quote.price and quote.pre_close):
            return None
        day_range = quote.high - quote.low
        if day_range <= 0:
            return None
        position = (quote.price - quote.low) / day_range * 100
        amplitude = day_range / quote.pre_close * 100
        is_etf = quote.type and "ETF" in quote.type
        min_amp = 0.8 if is_etf else 1.5
        return {
            "position": round(position, 1),
            "amplitude": round(amplitude, 2),
            "amplitude_low": amplitude < min_amp,
            "below_open": quote.open is not None and quote.price < quote.open,
            "above_open": quote.open is not None and quote.price > quote.open,
        }

    @staticmethod
    def _find_nearby_strong_levels(
        price: float, sr, atr: float, is_buy: bool
    ) -> dict:
        """查找附近较强的支撑/压力位（多级分析）

        收集 swing/pivot/cluster 三类来源的关键位，
        合并邻近的，统计每个级别的共振次数和距离。

        Returns:
            {"levels": [(价格, 共振数, 距离%), ...], "strongest": 价格, "confluence_note": 说明}
        """
        result: dict = {"levels": [], "strongest": None, "confluence_note": ""}
        if not price or price <= 0 or atr <= 0:
            return result

        zone = atr * 0.5

        if is_buy:
            # 找支撑位（< 现价）
            candidates = []
            for lv in (sr.swing_supports or []):
                if lv and lv < price * 0.995:
                    candidates.append((lv, "swing"))
            for lv in (sr.pivot_supports or []):
                if lv and lv < price * 0.995:
                    candidates.append((lv, "pivot"))
            for lv in (sr.volume_clusters or []):
                if lv and lv < price * 0.995:
                    candidates.append((lv, "cluster"))
        else:
            # 找压力位（> 现价）
            candidates = []
            for lv in (sr.swing_resistances or []):
                if lv and lv > price * 1.005:
                    candidates.append((lv, "swing"))
            for lv in (sr.pivot_resistances or []):
                if lv and lv > price * 1.005:
                    candidates.append((lv, "pivot"))
            for lv in (sr.volume_clusters or []):
                if lv and lv > price * 1.005:
                    candidates.append((lv, "cluster"))

        if not candidates:
            return result

        # 合并邻近价位
        candidates.sort(key=lambda x: x[0], reverse=is_buy)
        merged: list[tuple[float, int, float]] = []  # (价格, 共振数, 距离%)
        seen = set()
        for i, (lv1, _) in enumerate(candidates):
            if i in seen:
                continue
            count = 1
            for j in range(i + 1, len(candidates)):
                if j in seen:
                    continue
                if abs(candidates[j][0] - lv1) <= zone:
                    count += 1
                    seen.add(j)
            dist = abs(lv1 - price) / price * 100
            if dist <= 10:  # 只保留 10% 以内的
                merged.append((round(lv1, 3), count, round(dist, 1)))

        if merged:
            merged.sort(key=lambda x: (x[1], -x[2]), reverse=True)  # 共振数优先
            result["levels"] = merged[:5]
            result["strongest"] = merged[0][0]
            strongest_count = merged[0][1]
            if strongest_count >= 3:
                result["confluence_note"] = f"{strongest_count}重共振(强)"
            elif strongest_count >= 2:
                result["confluence_note"] = f"{strongest_count}重共振(中)"
            else:
                result["confluence_note"] = "单一来源"

        return result

    def _check_buy_conditions(self, quote: Quote, tech: TechnicalSummary,
                              sr, price: float, risk_reward: float,
                              intrabar: dict, bb_squeeze: bool = False,
                              bb_squeeze_note: str = "") -> List[str]:
        """检查买入条件（5分钟级别指标 + 内外盘/委比资金信号 + 日内振幅）"""
        reasons = []

        # 条件1：接近强支撑位（多级分析）
        atr_val = sr.atr or price * 0.02
        sup_info = self._find_nearby_strong_levels(price, sr, atr_val, is_buy=True)
        if sup_info["strongest"] is not None:
            strong = sup_info["strongest"]
            dist = (price - strong) / price * 100
            note = sup_info["confluence_note"]
            reasons.append(f"接近强支撑{strong:.3f}({note}，距{dist:.1f}%，下方买盘托底)")
            # 显示其他级别的支撑
            extra = [f"{lv:.3f}({cnt}重)" for lv, cnt, d in sup_info["levels"][1:3]]
            if extra:
                reasons.append(f"多级支撑: {', '.join(extra)}")
        elif sr.support and price <= sr.support * 1.01:
            dist = (price - sr.support) / sr.support * 100
            reasons.append(f"接近支撑位{sr.support:.3f}(仅距{dist:.1f}%)")

        # 条件2：RSI偏低（超卖区域，反弹概率高）
        if tech.rsi and tech.rsi < 35:
            reasons.append(f"RSI={tech.rsi:.0f}(超卖区域，短期超跌有反弹需求)")

        # 条件3：KDJ超卖（K值低位，做空动能衰竭）
        if tech.kdj_k and tech.kdj_k < 25:
            reasons.append(f"KDJ超卖(K={tech.kdj_k:.0f}，做空动能衰竭)")

        # 条件4：量能萎缩（缩量下跌=抛压减轻）/ 地量见底
        if quote.volume_ratio and quote.volume_ratio < 0.6:
            if quote.volume_ratio <= 0.25:
                reasons.append(f"地量(量比{quote.volume_ratio:.2f}，底部信号强)")
            else:
                reasons.append(f"缩量(量比{quote.volume_ratio:.2f}，抛压减轻)")

        # 条件5：MA20多头趋势（顺势做多胜率高）
        if tech.ma_alignment in ("多头排列", "多头回调"):
            reasons.append(f"均线{tech.ma_alignment}(顺势做多，胜率偏高)")

        # 条件6：委比多头（买单挂单占优，市场看多意愿强）
        if quote.bid_ask_ratio and quote.bid_ask_ratio > 25:
            reasons.append(f"委比+{quote.bid_ask_ratio:.0f}%(挂单看多意愿强)")

        # 条件7：外盘>内盘（主动买入量远超主动卖出量）
        bs_ratio = self._calc_buy_sell_ratio(quote.bid_volume, quote.ask_volume)
        if bs_ratio and bs_ratio > 1.4:
            reasons.append(f"外盘/内盘={bs_ratio}(主动买入是卖出的{bs_ratio}倍，买方积极)")

        # 条件8：MA20乖离（现价低于MA20，均值回归做多）
        if tech.ma20 and price < tech.ma20:
            deviation = (price - tech.ma20) / tech.ma20 * 100
            if deviation <= -1.5:
                reasons.append(f"MA20乖离{deviation:.1f}%(远离均线，均值回归动力强)")

        # 条件9：MA20趋势向上（5分钟级别，MA20≈100分钟均线 > MA60≈5小时均线）
        if tech.ma20 and tech.ma60 and tech.ma20 > tech.ma60:
            reasons.append("MA20>MA60(日内均线偏多，回调做多胜率高)")

        # 条件10：筹码峰支撑（现价接近下方密集成交区 + 多级支撑参考）
        clusters = sr.volume_clusters or []
        nearby_below = [c for c in clusters if c < price and price <= c * 1.02]
        if nearby_below:
            if sup_info["strongest"]:
                cluster_near_sup = any(
                    abs(c - sup_info["strongest"]) <= atr_val * 0.5 for c in nearby_below
                )
                if cluster_near_sup:
                    reasons.append(f"筹码峰+多级支撑共振({max(nearby_below):.3f}，买盘集中)")
                else:
                    reasons.append(f"筹码峰支撑{max(nearby_below):.3f}(密集成交区支撑)")
            else:
                reasons.append(f"筹码峰支撑{max(nearby_below):.3f}(密集成交区支撑)")

        # 条件11：日内低位（现价接近今日最低点，盈亏比好）
        if intrabar["position"] <= 30:
            reasons.append(f"日内低位(位置{intrabar['position']:.0f}%，盈亏比优)")

        # 条件12：低于开盘（日内偏弱接近支撑，可能反弹）
        if intrabar.get("below_open") and intrabar["position"] <= 50:
            reasons.append("低于开盘(弱转强)")

        # 条件13：振幅充裕（波动空间大，做T利润高）
        if intrabar["amplitude"] >= 2.5:
            reasons.append(f"高振幅({intrabar['amplitude']:.1f}%)")

        # 条件14：资金流向方向（优先使用明细数据）
        ff = quote.fund_flow
        if ff and ff.is_valid:
            if ff.is_institution_driven and ff.super_large_net is not None and ff.super_large_net > 0:
                reasons.append(f"机构吸筹(超大单+{ff.super_large_net/1e4:.0f}万)")
            elif ff.main_net is not None and ff.main_net > 0 and quote.amount and quote.amount > 0:
                if ff.main_net / quote.amount >= 0.05:
                    reasons.append(f"主力流入({ff.main_net/1e4:.0f}万)")
        elif quote.main_net_inflow is not None and quote.amount and quote.amount > 0:
            if quote.main_net_inflow > 0 and quote.main_net_inflow / quote.amount >= 0.05:
                reasons.append(f"主力流入({quote.main_net_inflow/1e4:.0f}万)")

        # 条件15：向下跳空回补（日内均值回归机会）
        if tech.has_gap and tech.gap_type == "向下跳空" and not tech.gap_filled_pct >= 100:
            reasons.append(f"跳空回补({tech.gap_detail})")

        # ---- 背离加分：接近支撑 + 外盘>内盘 = 隐藏吸筹 ----
        has_near_support = (sup_info["strongest"] is not None) or (sr.support and price <= sr.support * 1.01)
        has_divergence = has_near_support and bs_ratio and bs_ratio > 1.2
        if has_divergence and len(reasons) < 2:
            # 只要有"接近支撑"+外盘占优(>1.0)，即使其他条件不满足也触发
            reasons.append("⭐内盘背离(主动买)")
            return reasons  # 背离信号直接触发

        # 条件14/15：MA60乖离极值（中期顶/底）
        if tech.ma60 and price and tech.ma60 > 0:
            dev = (price - tech.ma60) / tech.ma60 * 100
            if dev <= -15:  # 买入侧：中期底部
                reasons.append(f"MA60乖离{dev:.0f}%(中期底部)")
            elif dev >= 20:  # 卖出侧：中期顶部
                reasons.append(f"MA60乖离+{dev:.0f}%(中期顶部)")
        # 条件15/16：BB挤压变盘（相对历史分位，短周期下绝对带宽 <5% 恒真）
        if bb_squeeze:
            if "下轨" in tech.bb_signal:
                reasons.append(f"BB挤压({bb_squeeze_note},下轨)")
            elif "上轨" in tech.bb_signal:
                reasons.append(f"BB挤压({bb_squeeze_note},上轨)")

        # RR过滤（RR越高越需更多信号，避免高RR假象）
        if risk_reward >= 2.0:
            min_conditions = 3
        elif risk_reward >= 1.5:
            min_conditions = 4
        elif risk_reward >= 1.2:
            min_conditions = 5
        else:
            min_conditions = 5  # RR差需强证据
        return reasons if len(reasons) >= min_conditions else []

    def _check_sell_conditions(self, quote: Quote, tech: TechnicalSummary,
                               sr, price: float, risk_reward: float,
                               intrabar: dict, bb_squeeze: bool = False,
                               bb_squeeze_note: str = "") -> List[str]:
        """检查卖出条件（5分钟级别指标 + 内外盘/委比资金信号 + 日内振幅）"""
        reasons = []

        # 条件1：接近强压力位（多级分析）
        atr_val2 = sr.atr or price * 0.02
        res_info = self._find_nearby_strong_levels(price, sr, atr_val2, is_buy=False)
        if res_info["strongest"] is not None:
            strong = res_info["strongest"]
            dist = (strong - price) / price * 100
            note = res_info["confluence_note"]
            reasons.append(f"接近强压力{strong:.3f}({note}，距{dist:.1f}%，上方阻力大)")
            extra = [f"{lv:.3f}({cnt}重)" for lv, cnt, d in res_info["levels"][1:3]]
            if extra:
                reasons.append(f"多级压力: {', '.join(extra)}")
        elif sr.resistance and price >= sr.resistance * 0.97:
            dist = (sr.resistance - price) / price * 100
            reasons.append(f"接近压力位{sr.resistance:.3f}(仅距{dist:.1f}%)")

        # 条件2：RSI偏高（超买区域，回调风险）
        if tech.rsi and tech.rsi > 65:
            reasons.append(f"RSI={tech.rsi:.0f}(偏高区域，短期超买有回调压力)")

        # 条件3：KDJ超买（K值高位，做多动能衰竭）
        if tech.kdj_k and tech.kdj_k > 75:
            reasons.append(f"KDJ超买(K={tech.kdj_k:.0f}，做多动能衰竭)")

        # 条件4：量能放大（高位放量可能是出货）/ 天量见顶
        if quote.volume_ratio and quote.volume_ratio > 1.3:
            if quote.volume_ratio >= 3.0:
                reasons.append(f"天量(量比{quote.volume_ratio:.1f}，顶部信号强)")
            else:
                reasons.append(f"放量(量比{quote.volume_ratio:.2f}，高位放量需警惕出货)")

        # 条件5：MA20偏空（顺势做空或观望）
        if tech.ma_alignment in ("空头排列", "空头反弹", "缠绕"):
            reasons.append(f"均线{tech.ma_alignment}(趋势偏空，不宜做多)")

        # 条件6：委比空头（卖单挂单占优，市场看空意愿强）
        if quote.bid_ask_ratio and quote.bid_ask_ratio < -25:
            reasons.append(f"委比{quote.bid_ask_ratio:.0f}%(挂单看空意愿强)")

        # 条件7：内盘>外盘（主动卖出量远超主动买入量）
        bs_ratio = self._calc_buy_sell_ratio(quote.bid_volume, quote.ask_volume)
        if bs_ratio and bs_ratio < 1 / 1.4:  # 等价于 ask/bid > 1.4
            reasons.append(f"内盘/外盘={1/bs_ratio:.1f}(主动卖出是买入的{1/bs_ratio:.1f}倍，卖方主导)")

        # 条件8：MA20乖离（现价高于MA20，均值回归压力）
        if tech.ma20 and price > tech.ma20:
            deviation = (price - tech.ma20) / tech.ma20 * 100
            if deviation >= 1.5:
                reasons.append(f"MA20乖离+{deviation:.1f}%(远离均线，均值回归压力大)")

        # 条件9：MA20趋势向下（5分钟级别，MA20≈100分钟均线 < MA60≈5小时均线）
        if tech.ma20 and tech.ma60 and tech.ma20 < tech.ma60:
            reasons.append("MA20<MA60(日内均线偏空)")

        # 条件10：筹码峰压力（现价接近上方密集成交区 + 多级压力参考）
        clusters = sr.volume_clusters or []
        nearby_above = [c for c in clusters if c > price and c * 0.98 <= price]
        if nearby_above:
            # 检查是否与多级压力共振
            if res_info["strongest"]:
                cluster_near_strongest = any(
                    abs(c - res_info["strongest"]) <= atr_val2 * 0.5 for c in nearby_above
                )
                if cluster_near_strongest:
                    reasons.append(f"筹码峰+多级压力共振({min(nearby_above):.3f}，抛压集中)")
                else:
                    reasons.append(f"筹码峰压力{min(nearby_above):.3f}(密集成交区套牢盘)")
            else:
                reasons.append(f"筹码峰压力{min(nearby_above):.3f}(密集成交区套牢盘)")

        # 条件11：日内高位（现价接近今日最高点）
        if intrabar["position"] >= 70:
            reasons.append(f"日内高位({intrabar['position']:.0f}%)")

        # 条件12：高于开盘（日内偏强接近压力，可能回落）
        if intrabar.get("above_open") and intrabar["position"] >= 50:
            reasons.append("高于开盘(强转弱)")

        # 条件13：振幅充裕（波动空间大，做T利润高）
        if intrabar["amplitude"] >= 2.0:
            reasons.append(f"高振幅({intrabar['amplitude']:.1f}%)")

        # 条件14：资金流向方向（优先使用明细数据）
        ff = quote.fund_flow
        if ff and ff.is_valid:
            if ff.is_distribution and ff.super_large_net is not None and ff.super_large_net < 0:
                reasons.append(f"机构出逃(超大单{ff.super_large_net/1e4:.0f}万)")
            elif ff.main_net is not None and ff.main_net < 0 and quote.amount and quote.amount > 0:
                if abs(ff.main_net) / quote.amount >= 0.05:
                    reasons.append(f"主力流出({abs(ff.main_net)/1e4:.0f}万)")
        elif quote.main_net_inflow is not None and quote.amount and quote.amount > 0:
            if quote.main_net_inflow < 0 and abs(quote.main_net_inflow) / quote.amount >= 0.05:
                reasons.append(f"主力流出({abs(quote.main_net_inflow)/1e4:.0f}万)")

        # 条件15：向上跳空回补（日内均值回归机会）
        if tech.has_gap and tech.gap_type == "向上跳空" and not tech.gap_filled_pct >= 100:
            reasons.append(f"跳空回补({tech.gap_detail})")

        # ---- 背离加分：接近压力 + 内盘>外盘 = 隐藏出货 ----
        has_near_resistance = (res_info["strongest"] is not None) or (sr.resistance and price >= sr.resistance * 0.97)
        has_divergence = has_near_resistance and bs_ratio and bs_ratio < 1.0
        if has_divergence and len(reasons) < 2:
            reasons.append("⭐外盘背离(主动卖)")
            return reasons  # 背离信号直接触发

        # 条件14/15：MA60乖离极值（中期顶/底）
        if tech.ma60 and price and tech.ma60 > 0:
            dev = (price - tech.ma60) / tech.ma60 * 100
            if dev <= -15:  # 买入侧：中期底部
                reasons.append(f"MA60乖离{dev:.0f}%(中期底部)")
            elif dev >= 20:  # 卖出侧：中期顶部
                reasons.append(f"MA60乖离+{dev:.0f}%(中期顶部)")
        # 条件15/16：BB挤压变盘（相对历史分位，短周期下绝对带宽 <5% 恒真）
        if bb_squeeze:
            if "下轨" in tech.bb_signal:
                reasons.append(f"BB挤压({bb_squeeze_note},下轨)")
            elif "上轨" in tech.bb_signal:
                reasons.append(f"BB挤压({bb_squeeze_note},上轨)")

        # RR过滤（RR越高越需更多信号，避免高RR假象）
        if risk_reward >= 2.0:
            min_conditions = 3
        elif risk_reward >= 1.5:
            min_conditions = 4
        elif risk_reward >= 1.2:
            min_conditions = 5
        else:
            min_conditions = 5  # RR差需强证据
        return reasons if len(reasons) >= min_conditions else []

    def _handle_signals(self, signals: list[T0Signal]):
        """统一处理一轮扫描的所有信号，去重后只发一次通知"""
        # 定期清理过期信号
        self._prune_stale_signals(max_age=600)

        new_signals: list[T0Signal] = []
        for signal in signals:
            last_signal = self._last_signals.get(signal.code)
            if (last_signal
                and last_signal.signal_type == signal.signal_type
                and last_signal.is_valid(max_age=120)
                and abs(signal.price - last_signal.price) / last_signal.price < 0.005):
                log.debug(f"跳过重复信号: {signal.code} {signal.signal_type} "
                          f"(上次@{last_signal.price:.3f}, 本次@{signal.price:.3f})")
                continue
            self._last_signals[signal.code] = signal
            new_signals.append(signal)
            self._log_signal_event(signal)

        if not new_signals:
            return

        self._print_signals(new_signals)

        if self._enable_push:
            self._push_signals(new_signals)

    def _prune_stale_signals(self, max_age: float = 600):
        """清理过期的信号缓存"""
        now = time.time()
        stale_codes = [
            code for code, sig in self._last_signals.items()
            if now - sig.timestamp > max_age
        ]
        for code in stale_codes:
            del self._last_signals[code]
        if stale_codes:
            log.debug(f"清理了 {len(stale_codes)} 个过期做T信号缓存")

    @staticmethod
    def _format_signal_table(signals: list[T0Signal], signal_type: str, label: str) -> str:
        """将信号列表格式化为表格字符串"""
        filtered = [s for s in signals if s.signal_type == signal_type]
        if not filtered:
            return ""

        name_w = max(len(f"{s.name}({s.code})") for s in filtered) + 2
        price_w = 8
        suggest_w = 8
        ref_w = 10
        rr_w = 8
        reason_w = 48

        sep = f"  {'─' * (name_w + price_w + suggest_w + ref_w + rr_w + reason_w + 11)}"

        rows = [sep, f"  {label}"]
        header = (f"  │ {'标的':<{name_w-2}} │ {'现价':>{price_w-2}} │ "
                  f"{'挂单':>{suggest_w-2}} │ {'支撑/压力':>{ref_w-4}} │ "
                  f"{'RR':>{rr_w-2}} │ 触发条件")
        rows.append(header)
        rows.append(sep)

        for s in filtered:
            ref_label = "支撑" if signal_type == T0Signal.SIGNAL_BUY else "压力"
            ref_val = s.support if signal_type == T0Signal.SIGNAL_BUY else s.resistance
            suggest_val = s.buy_price if signal_type == T0Signal.SIGNAL_BUY else s.sell_price
            name_col = f"{s.name}({s.code})"
            rr_str = f"{s.risk_reward:.1f}x" if s.risk_reward > 0 else "--"
            if s.risk_reward >= 2.0:
                rr_str = f"⭐{rr_str}"
            elif s.risk_reward < 1.2 and s.risk_reward > 0:
                rr_str = f"⚠️{rr_str}"
            suggest_str = f"{suggest_val:.3f}" if suggest_val > 0 else "--"
            rows.append(
                f"  │ {name_col:<{name_w-2}} │ {s.price:>{price_w-2}.3f} │ "
                f"{suggest_str:>{suggest_w-2}} │ "
                f"{ref_label}{ref_val:>{ref_w-4}.2f} │ "
                f"{rr_str:>{rr_w-2}} │ {s.reason}"
            )
        rows.append(sep)
        return "\n".join(rows)

    def _print_signals(self, signals: list[T0Signal]):
        """统一打印所有信号（表格格式）"""
        now_str = datetime.now().strftime("%H:%M:%S")
        print(f"\n{'='*75}")
        print(f"  做T信号汇总（{now_str}）[5min K线]")
        print(f"{'='*75}")

        table = self._format_signal_table(signals, T0Signal.SIGNAL_BUY, "🟢 买入信号")
        if table:
            print(f"\n{table}")

        table = self._format_signal_table(signals, T0Signal.SIGNAL_SELL, "🔴 卖出信号")
        if table:
            print(f"\n{table}")

        # 汇总统计
        buys = [s for s in signals if s.signal_type == T0Signal.SIGNAL_BUY]
        sells = [s for s in signals if s.signal_type == T0Signal.SIGNAL_SELL]
        weak = [s for s in signals if s.is_weak]
        summary_parts = [f"{len(buys)}个买入, {len(sells)}个卖出"]
        if weak:
            summary_parts.append(f"{len(weak)}个RR偏低(⚠️)")
        print(f"  {' | '.join(summary_parts)}")
        print(f"{'='*75}\n")

        log.info(f"做T信号汇总: {len(buys)}个买入(5min), {len(sells)}个卖出(5min)")

    def _push_signals(self, signals: list[T0Signal]):
        """统一推送做T信号到微信"""
        sendkey = os.environ.get("SCT_SENDKEY")
        if not sendkey:
            log.debug("未配置 SCT_SENDKEY，跳过推送")
            return

        buys = [s for s in signals if s.signal_type == T0Signal.SIGNAL_BUY]
        sells = [s for s in signals if s.signal_type == T0Signal.SIGNAL_SELL]
        now_str = datetime.now().strftime("%m-%d %H:%M")

        parts = []
        if buys:
            parts.append(f"🟢买入{len(buys)}")
        if sells:
            parts.append(f"🔴卖出{len(sells)}")
        title = f"做T信号 {' '.join(parts)} | {now_str}"

        lines = [f"# 做T信号汇总（5min K线）\n", f"扫描时间: {now_str}\n"]

        if buys:
            lines.append("## 🟢 买入信号\n")
            lines.append("| 标的 | 现价 | 挂单买入 | 支撑位 | 盈亏比 | 触发条件 |")
            lines.append("| --- | ---: | ---: | ---: | ---: | --- |")
            for s in buys:
                rr_str = f"{s.risk_reward:.1f}x ({s.rr_quality})"
                buy_str = f"{s.buy_price:.3f}" if s.buy_price > 0 else "--"
                lines.append(
                    f"| {s.name}({s.code}) | {s.price:.3f} | {buy_str} | "
                    f"{s.support:.3f} | {rr_str} | {s.reason} |")
            lines.append("")

        if sells:
            lines.append("## 🔴 卖出信号\n")
            lines.append("| 标的 | 现价 | 挂单卖出 | 压力位 | 盈亏比 | 触发条件 |")
            lines.append("| --- | ---: | ---: | ---: | ---: | --- |")
            for s in sells:
                rr_str = f"{s.risk_reward:.1f}x ({s.rr_quality})"
                sell_str = f"{s.sell_price:.3f}" if s.sell_price > 0 else "--"
                lines.append(
                    f"| {s.name}({s.code}) | {s.price:.3f} | {sell_str} | "
                    f"{s.resistance:.2f} | {rr_str} | {s.reason} |")
            lines.append("")

        weak_signals = [s for s in signals if s.is_weak]
        if weak_signals:
            lines.append(f"> ⚠️ {len(weak_signals)} 个信号盈亏比偏低(<1.2x)，请谨慎操作\n")

        content = "\n".join(lines)

        try:
            # serverchan_client 已配置 base_url，用相对路径避免重复拼接域名
            url = f"/{sendkey}.send"
            resp = serverchan_client.post(url, data={"title": title, "desp": content})

            if resp and resp.status_code == 200 and resp.json().get("code") == 0:
                log.info(f"做T信号推送成功: {len(signals)}个信号")
            else:
                log.warning("做T信号推送失败")

        except Exception as e:
            log.error(f"做T信号推送异常: {e}")
