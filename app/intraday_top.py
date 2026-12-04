"""日内顶部雷达（Intraday Top Radar）。

对**高 β 指数 / 高 β 持仓**做「冲高后衰竭」的三层识别，解决「日内相对高点
能不能提前发现」的问题：

    L1 预警：某根 5 分钟 bar 创出日内新高，但收盘落在 bar 区间下半区
            （长上影或阴线，常伴随「缩量新高」），且下一根不再创新高
            → 顶部**预警**，不是卖出指令。
    L2 确认：L1 之后连续 2 根 5 分钟收盘跌破当日累计 VWAP，且距高点
            已回撤 ≥0.3% → 顶部**确认**，高 β 持仓考虑减仓 / 不做多。
    L3 加速：收盘跌破早盘（10:30 前）低点 → 下跌**加速**，清仓级风险提示。

设计约束（来自 20 个交易日回测，见 `backtest_summary()` / skill --backtest）：

- 只对高 β 小盘 / 成长有效（创业板、中证1000、科创50、300/688 个股、
  成长主题 ETF）。上证50 / 红利 / 银行等权重品种信号是噪音，只作环境参照。
- L1 一定会有假阳性（上涨日也可能触发），所以 L1 只推「预警」，L2 才推
  「确认」。本模块不改变原有 T0 买卖信号，只做独立的风险雷达。
- 所有计算只用到「当前及之前已完成」的 5 分钟 bar，不引入未来函数，
  盯盘线程与回测共用同一套 `evaluate_top_state()`。

本模块纯计算、零网络，便于单元测试与回测。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .models import KlineData
from .sector_proxy import proxy_etf, sector_for

# ============================================================
# 常量
# ============================================================

LEVEL_L1 = "L1"
LEVEL_L2 = "L2"
LEVEL_L3 = "L3"

LEVEL_RANK = {"": 0, LEVEL_L1: 1, LEVEL_L2: 2, LEVEL_L3: 3}
LEVEL_LABEL = {
    LEVEL_L1: "L1 预警·冲高受阻",
    LEVEL_L2: "L2 确认·跌破VWAP",
    LEVEL_L3: "L3 加速·跌破早盘低点",
}
LEVEL_ACTION = {
    LEVEL_L1: "顶部预警：不追高、高β持仓停止加仓，观察是否跌破 VWAP",
    LEVEL_L2: "顶部确认：高β持仓考虑减仓/止盈，做T只做支撑不追多",
    LEVEL_L3: "下跌加速：高β持仓优先降仓，勿抄底接飞刀",
}

# 默认基准指数：(代码, 市场, 名称, 是否可用于顶部信号)
# 上证50 仅作「权重是否护盘」的环境参照，不单独发顶部信号。
INDEX_TARGETS = [
    ("399006", "SZ", "创业板指", True),
    ("000852", "SH", "中证1000", True),
    ("000688", "SH", "科创50", True),
    ("000016", "SH", "上证50", False),
]

# 主题 ETF / 板块关键词：名字命中即视为高 β（权重/红利/债/货币不在此列）
HIGH_BETA_KEYWORDS = (
    "创业板", "科创", "芯片", "半导体", "科技", "游戏", "机器人",
    "创新药", "新能源", "光伏", "军工", "人工智能", "云计算",
    "通信", "消费电子", "证券", "券商", "北证", "中证500", "500ETF",
)

# 明确只作环境参照、不参与顶部信号的指数
CONTEXT_ONLY_CODES = {"000016", "000300", "000510", "000922"}

# 明确属于高β、可直接发顶部信号的指数（宽基小盘/成长）
APPLICABLE_INDEX_CODES = {"399006", "000852", "000688", "399001", "399005", "399673", "000905"}


# ============================================================
# 数据结构
# ============================================================

@dataclass
class TopLevelHit:
    """某一层信号首次触发的时点"""
    level: str
    time: str          # 触发 bar 的结束时间 HH:MM
    price: float       # 触发时收盘价
    bar_high: float = 0.0
    note: str = ""


@dataclass
class TopState:
    """单个标的当日顶部雷达状态"""
    code: str
    name: str
    applicable: bool                 # 是否高β、可发信号（False=仅环境参照）
    level: str                       # 当前最高层：L1/L2/L3/""（无）
    price: float                     # 最新收盘（5min）
    time: str                        # 最新 bar 时间 HH:MM
    day_high: float = 0.0
    high_time: str = ""
    high_bar_time: str = ""
    prev_close: Optional[float] = None
    gap_pct: Optional[float] = None  # 相对昨收的开盘缺口 %
    retrace_pct: float = 0.0         # 最新价距日内高点 %
    vwap: float = 0.0
    vol_shrink: bool = False         # 见顶 bar 是否缩量新高
    l1: Optional[TopLevelHit] = None
    l2: Optional[TopLevelHit] = None
    l3: Optional[TopLevelHit] = None
    reasons: list[str] = field(default_factory=list)
    bar_count: int = 0

    @property
    def level_label(self) -> str:
        return LEVEL_LABEL.get(self.level, "无信号")

    @property
    def action(self) -> str:
        return LEVEL_ACTION.get(self.level, "")

    @property
    def is_context_only(self) -> bool:
        return not self.applicable

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "applicable": self.applicable,
            "level": self.level,
            "level_label": self.level_label,
            "price": round(self.price, 4),
            "time": self.time,
            "day_high": round(self.day_high, 4),
            "high_time": self.high_time,
            "high_bar_time": self.high_bar_time,
            "prev_close": round(self.prev_close, 4) if self.prev_close else None,
            "gap_pct": round(self.gap_pct, 2) if self.gap_pct is not None else None,
            "retrace_pct": round(self.retrace_pct, 2),
            "vwap": round(self.vwap, 4),
            "vol_shrink": self.vol_shrink,
            "l1": _hit_dict(self.l1),
            "l2": _hit_dict(self.l2),
            "l3": _hit_dict(self.l3),
            "reasons": list(self.reasons),
            "bar_count": self.bar_count,
        }


# ============================================================
# 上游传导（大盘/行业顶部 → 持仓背景预警）
# ============================================================

# 可用于向下传导的大盘风格指数
MARKET_PROPAGATION_CODES = ("399006", "000852", "000688")


@dataclass
class TopContextWarning:
    """某只持仓受到的上游顶部传导（背景标注，不是个股自身信号）。"""
    code: str
    name: str
    own_level: str                 # 自身已触发的层级（""=未触发）
    market_level: str              # 大盘风格指数层级（""=无）
    market_name: str               # 具体指数名
    sector: Optional[str]          # 行业键
    sector_level: str              # 行业代理 ETF 层级（""=无）
    sector_proxy: str              # 代理 ETF 名称/代码
    retrace_pct: float = 0.0       # 自身距高（有自身 state 时）

    @property
    def upstream_level(self) -> str:
        return max(
            (self.market_level, self.sector_level),
            key=lambda lv: LEVEL_RANK.get(lv, 0),
        )

    @property
    def summary(self) -> str:
        parts = []
        if self.market_level:
            parts.append(f"大盘{self.market_level}({self.market_name})")
        if self.sector_level:
            parts.append(f"行业{self.sector_level}({self.sector})")
        return " + ".join(parts)

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "own_level": self.own_level,
            "market_level": self.market_level,
            "market_name": self.market_name,
            "sector": self.sector,
            "sector_level": self.sector_level,
            "sector_proxy": self.sector_proxy,
            "upstream_level": self.upstream_level,
            "summary": self.summary,
            "retrace_pct": round(self.retrace_pct, 2),
        }


def market_index_for(code: str, name: str = "") -> str:
    """按品种风格选择最相关的大盘指数（科创→科创50，创业板→创业板指，其余→中证1000）。"""
    code = str(code or "")
    name = name or ""
    if code.startswith(("688", "689")) or "科创" in name:
        return "000688"
    if code.startswith(("300", "301")) or "创业板" in name:
        return "399006"
    return "000852"


def build_context_warnings(
    states: dict[str, TopState],
    holdings: list[tuple[str, str]],
    min_level: str = LEVEL_L2,
) -> list[TopContextWarning]:
    """计算「上游顶部 → 持仓」的背景预警。

    Args:
        states: {code: TopState}，需含大盘指数与行业代理 ETF 的状态
        holdings: [(code, name)] 待检查的持仓（建议只传高β）
        min_level: 上游至少达到该层级才传导（默认 L2）

    Returns:
        仅包含「上游层级高于自身层级」的持仓；自身已同级的视为已处理，不重复提示。
    """
    out: list[TopContextWarning] = []
    for code, name in holdings:
        if not is_high_beta(code, name):
            continue
        own = states.get(code)
        own_level = own.level if own else ""
        own_rank = LEVEL_RANK.get(own_level, 0)

        # 大盘层
        midx = market_index_for(code, name)
        mstate = states.get(midx)
        market_level = mstate.level if mstate and LEVEL_RANK.get(mstate.level, 0) >= LEVEL_RANK.get(min_level, 0) else ""
        if LEVEL_RANK.get(market_level, 0) <= own_rank:
            market_level = ""
        market_name = mstate.name if mstate else midx

        # 行业层
        sector = sector_for(code, name)
        sector_level = ""
        sector_proxy = ""
        if sector:
            proxy = proxy_etf(sector)
            if proxy:
                pcode, _pm, pname = proxy
                if pcode != code:
                    pstate = states.get(pcode)
                    if pstate and LEVEL_RANK.get(pstate.level, 0) >= LEVEL_RANK.get(min_level, 0):
                        if LEVEL_RANK.get(pstate.level, 0) > own_rank:
                            sector_level = pstate.level
                            sector_proxy = f"{pname}({pcode})"

        if not market_level and not sector_level:
            continue
        out.append(TopContextWarning(
            code=code,
            name=name,
            own_level=own_level,
            market_level=market_level,
            market_name=market_name,
            sector=sector,
            sector_level=sector_level,
            sector_proxy=sector_proxy,
            retrace_pct=own.retrace_pct if own else 0.0,
        ))

    out.sort(key=lambda w: (-LEVEL_RANK.get(w.upstream_level, 0), w.retrace_pct))
    return out


def _hit_dict(hit: Optional[TopLevelHit]) -> Optional[dict]:
    if hit is None:
        return None
    return {
        "time": hit.time,
        "price": round(hit.price, 4),
        "bar_high": round(hit.bar_high, 4),
        "note": hit.note,
    }


# ============================================================
# 工具函数
# ============================================================

def bar_minutes(ts: str) -> Optional[int]:
    """把 'YYYY-MM-DD HH:MM:SS' 转成当天分钟数；解析失败返回 None。"""
    try:
        return int(ts[11:13]) * 60 + int(ts[14:16])
    except (TypeError, ValueError, IndexError):
        return None


def _hm(ts: str) -> str:
    return ts[11:16] if len(ts) >= 16 else ts


def split_last_day(bars: list[KlineData]) -> tuple[list[KlineData], list[KlineData]]:
    """把 K 线切成（最后交易日, 之前交易日），均按时间升序。"""
    if not bars:
        return [], []
    days = sorted({b.date[:10] for b in bars if b.date})
    if not days:
        return [], []
    last = days[-1]
    today = [b for b in bars if b.date[:10] == last]
    prev = [b for b in bars if b.date[:10] < last]
    return today, prev


def is_high_beta(code: str, name: str = "") -> bool:
    """是否为适合顶部雷达的高 β 标的。

    - 上证50/沪深300/红利等权重指数或 ETF：False（只作环境参照）
    - 创业板/科创板/北交所代码段：True
    - 名称命中成长主题关键词：True
    """
    code = str(code or "")
    if code in CONTEXT_ONLY_CODES:
        return False
    if code in APPLICABLE_INDEX_CODES:
        return True
    if code.startswith(("300", "301", "688", "689", "920")):
        return True
    # 权重/红利/债/货币 ETF 明确排除
    n = name or ""
    if any(k in n for k in ("上证50", "沪深300", "红利", "银行", "债", "货币", "国债")):
        return False
    return any(k in n for k in HIGH_BETA_KEYWORDS)


def _is_weak_close_bar(b: KlineData) -> tuple[bool, float, float, float]:
    """判断一根 5min bar 是否「创新高却收弱」。

    返回 (是否命中, 收盘位置, 上影占比, bar涨跌幅%)。
    命中条件：收盘位于 bar 区间下 40%，且（上影 ≥40% 或 收阴 ≥0.15%）。
    缩量由调用方结合前几根 bar 另算。
    """
    if None in (b.open, b.high, b.low, b.close) or b.high <= b.low:
        return False, 1.0, 0.0, 0.0
    rng = b.high - b.low
    pos = (b.close - b.low) / rng
    upper = (b.high - max(b.open, b.close)) / rng
    pct = (b.close / b.open - 1) * 100 if b.open else 0.0
    hit = pos <= 0.40 and (upper >= 0.40 or pct <= -0.15)
    return hit, pos, upper, pct


# ============================================================
# 核心：单标的状态机
# ============================================================

def evaluate_top_state(
    code: str,
    name: str,
    bars: list[KlineData],
    applicable: Optional[bool] = None,
    min_bars: int = 5,
) -> Optional[TopState]:
    """用 5 分钟 K 线计算某标的当日顶部雷达状态。

    Args:
        code/name: 标的标识
        bars: 5 分钟 K 线（可含前一交易日，升序）；只用最后一个交易日
        applicable: 是否高β可发信号；None 时调用 is_high_beta 自动判断
        min_bars: 当日最少 bar 数，不足返回 None

    Returns:
        TopState（level 可能为 ""）；
        当日 bar 不足 min_bars 或无有效价格时返回 None。
    """
    today, prev = split_last_day(bars)
    if len(today) < min_bars:
        return None

    valid = [b for b in today if None not in (b.open, b.high, b.low, b.close)]
    if len(valid) < min_bars:
        return None

    prev_close = None
    if prev:
        pc = next((b.close for b in reversed(prev) if b.close), None)
        prev_close = pc

    applicable = is_high_beta(code, name) if applicable is None else applicable

    run_hi = -1.0
    run_hi_time = ""
    cand_idx: Optional[int] = None
    cand_bar: Optional[KlineData] = None
    cand_pos = 0.0
    cand_up = 0.0
    cand_pct = 0.0
    cand_shrink = False
    l1: Optional[TopLevelHit] = None
    l2: Optional[TopLevelHit] = None
    l3: Optional[TopLevelHit] = None
    l1_idx: Optional[int] = None

    cum_pv = 0.0
    cum_v = 0.0
    vwaps: list[float] = []

    for i, b in enumerate(today):
        if b.volume and b.volume > 0:
            cum_pv += ((b.high + b.low + b.close) / 3.0) * b.volume
            cum_v += b.volume
        vwaps.append(cum_pv / cum_v if cum_v else b.close)

        prev_hi = run_hi
        if b.high > run_hi:
            run_hi = b.high
            run_hi_time = _hm(b.date)

        # ---- 新高作废：之前判断的顶部被向上突破 → 清空，重新武装 ----
        if cand_bar is not None and b.high > cand_bar.high * 1.001:
            cand_idx = None
            cand_bar = None
            cand_shrink = False
            l1 = l2 = l3 = None
            l1_idx = None

        m = bar_minutes(b.date)
        # 09:35 起纳入（开盘第一根若「冲高即回落」也算，长电这类开盘即高点的票靠它）
        if m is not None and m >= 575 and b.high >= prev_hi:
            hit, pos, upper, pct = _is_weak_close_bar(b)
            if hit:
                # 缩量新高：本根量能低于前 3 根最大值（量价背离加分）
                shrink = False
                if i >= 3:
                    prior = [x.volume for x in today[i - 3:i] if x.volume]
                    if prior:
                        shrink = bool(b.volume and b.volume < max(prior))
                cand_idx = i
                cand_bar = b
                cand_pos, cand_up, cand_pct, cand_shrink = pos, upper, pct, shrink

        # ---- L1：下一根不再创新高 ----
        if cand_bar is not None and cand_idx is not None and i == cand_idx + 1 and l1 is None:
            if b.high < cand_bar.high:
                note = "冲高受阻：5min 创日内新高后收在区间下沿"
                if cand_shrink:
                    note += "，且缩量新高（量价背离）"
                l1 = TopLevelHit(
                    level=LEVEL_L1,
                    time=_hm(b.date),
                    price=b.close,
                    bar_high=cand_bar.high,
                    note=note,
                )
                l1_idx = i

        # ---- L2：L1 之后连续 2 根收在 VWAP 下方 + 距高点回撤 ≥0.3% ----
        if (l1 is not None and l2 is None and cand_bar is not None
                and l1_idx is not None and i > l1_idx and i >= 1):
            if (today[i - 1].close is not None and today[i - 1].close < vwaps[i - 1]
                    and b.close is not None and b.close < vwaps[i]
                    and b.close < cand_bar.high * 0.997
                    and b.close <= l1.price):
                l2 = TopLevelHit(
                    level=LEVEL_L2,
                    time=_hm(b.date),
                    price=b.close,
                    bar_high=cand_bar.high,
                    note=f"连续2根5min收在VWAP({vwaps[i]:.2f})下方，距高点回撤"
                         f"{abs((b.close / cand_bar.high - 1) * 100):.2f}%",
                )

        # ---- L3：跌破早盘（≤10:30）低点 ----
        # 至少 4 根 bar（09:50 后）才谈「早盘低点」，避免开盘第一根回落就误报加速
        if l2 is not None and l3 is None and i >= 3:
            am_lows = [
                x.low for x in today[:i]
                if (bar_minutes(x.date) or 0) <= 630 and x.low is not None
            ]
            if len(am_lows) >= 3 and b.close is not None and b.close < min(am_lows):
                l3 = TopLevelHit(
                    level=LEVEL_L3,
                    time=_hm(b.date),
                    price=b.close,
                    bar_high=cand_bar.high if cand_bar else 0.0,
                    note=f"跌破早盘低点{min(am_lows):.2f}，下跌加速",
                )

    last = today[-1]
    level = LEVEL_L3 if l3 else (LEVEL_L2 if l2 else (LEVEL_L1 if l1 else ""))
    vwap = vwaps[-1] if vwaps else 0.0
    day_high = run_hi if run_hi > 0 else (last.high or 0.0)
    retrace = (last.close / day_high - 1) * 100 if day_high else 0.0
    gap = None
    if prev_close and today and today[0].open:
        gap = (today[0].open / prev_close - 1) * 100

    reasons: list[str] = []
    if l1:
        reasons.append(l1.note)
    if l2:
        reasons.append(l2.note)
    if l3:
        reasons.append(l3.note)

    # 量价/趋势辅助描述
    if level and last.close is not None and vwap:
        reasons.append(
            f"现价{last.close:.3f} {'低于' if last.close < vwap else '高于'}VWAP{vwap:.3f}，"
            f"距日内高点{retrace:+.2f}%"
        )

    return TopState(
        code=code,
        name=name,
        applicable=applicable,
        level=level,
        price=last.close or 0.0,
        time=_hm(last.date),
        day_high=day_high,
        high_time=run_hi_time,
        high_bar_time=run_hi_time,
        prev_close=prev_close,
        gap_pct=gap,
        retrace_pct=retrace,
        vwap=vwap,
        vol_shrink=cand_shrink,
        l1=l1,
        l2=l2,
        l3=l3,
        reasons=reasons,
        bar_count=len(today),
    )


# ============================================================
# 镜像：日内底部雷达（B1 预警 / B2 确认 / B3 启动）
# ============================================================

BOTTOM_LEVEL_B1 = "B1"
BOTTOM_LEVEL_B2 = "B2"
BOTTOM_LEVEL_B3 = "B3"

BOTTOM_RANK = {"": 0, BOTTOM_LEVEL_B1: 1, BOTTOM_LEVEL_B2: 2, BOTTOM_LEVEL_B3: 3}
BOTTOM_LABEL = {
    BOTTOM_LEVEL_B1: "B1 预警·探底回升",
    BOTTOM_LEVEL_B2: "B2 确认·站上VWAP",
    BOTTOM_LEVEL_B3: "B3 启动·突破早盘高点",
}
BOTTOM_ACTION = {
    BOTTOM_LEVEL_B1: "底部预警：停止杀跌，观察能否站上 VWAP",
    BOTTOM_LEVEL_B2: "底部确认：高β持仓可试仓/做T低吸，止损放信号低点",
    BOTTOM_LEVEL_B3: "底部启动：右侧确认，可顺势加仓，回踩不破 VWAP 有效",
}


@dataclass
class BottomLevelHit:
    level: str
    time: str
    price: float
    bar_low: float = 0.0
    note: str = ""


@dataclass
class BottomState:
    code: str
    name: str
    applicable: bool
    level: str
    price: float
    time: str
    day_low: float = 0.0
    low_time: str = ""
    prev_close: Optional[float] = None
    gap_pct: Optional[float] = None
    rebound_pct: float = 0.0        # 现价距日内低点 %
    vwap: float = 0.0
    vol_shrink: bool = False        # 见底 bar 是否缩量新低
    b1: Optional[BottomLevelHit] = None
    b2: Optional[BottomLevelHit] = None
    b3: Optional[BottomLevelHit] = None
    upside_pct: Optional[float] = None   # 到最近结构性压力位的空间 %
    overhead: Optional[float] = None     # 该压力位价格
    downside_pct: Optional[float] = None # 到信号低点的止损距离 %
    rr: Optional[float] = None           # 向上空间 / 向下止损
    space_ok: bool = False               # 空间是否够大（≥阈值且 RR≥1.5）
    reasons: list[str] = field(default_factory=list)
    bar_count: int = 0

    @property
    def level_label(self) -> str:
        return BOTTOM_LABEL.get(self.level, "无信号")

    @property
    def action(self) -> str:
        return BOTTOM_ACTION.get(self.level, "")

    @property
    def space_large(self) -> bool:
        """潜在空间是否够大（不看是否已确认，供 B1 阶段提示）。"""
        if self.upside_pct is None or not self.rr:
            return False
        min_space, min_rr = _space_thresholds(self.code)
        return self.upside_pct >= min_space and self.rr >= min_rr

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "applicable": self.applicable,
            "level": self.level,
            "level_label": self.level_label,
            "price": round(self.price, 4),
            "time": self.time,
            "day_low": round(self.day_low, 4),
            "low_time": self.low_time,
            "prev_close": round(self.prev_close, 4) if self.prev_close else None,
            "gap_pct": round(self.gap_pct, 2) if self.gap_pct is not None else None,
            "rebound_pct": round(self.rebound_pct, 2),
            "vwap": round(self.vwap, 4),
            "vol_shrink": self.vol_shrink,
            "b1": _bhit_dict(self.b1),
            "b2": _bhit_dict(self.b2),
            "b3": _bhit_dict(self.b3),
            "upside_pct": round(self.upside_pct, 2) if self.upside_pct is not None else None,
            "overhead": round(self.overhead, 4) if self.overhead else None,
            "downside_pct": round(self.downside_pct, 2) if self.downside_pct is not None else None,
            "rr": round(self.rr, 2) if self.rr is not None else None,
            "space_ok": self.space_ok,
            "reasons": list(self.reasons),
            "bar_count": self.bar_count,
        }


def _bhit_dict(hit: Optional[BottomLevelHit]) -> Optional[dict]:
    if hit is None:
        return None
    return {
        "time": hit.time,
        "price": round(hit.price, 4),
        "bar_low": round(hit.bar_low, 4),
        "note": hit.note,
    }


def _is_strong_close_bar(b: KlineData) -> tuple[bool, float, float, float]:
    """镜像「创新高却收弱」：创新低却收强（长下影/阳线）。

    命中条件：收盘位于 bar 区间上 40%，且（下影 ≥40% 或 收阳 ≥0.15%）。
    """
    if None in (b.open, b.high, b.low, b.close) or b.high <= b.low:
        return False, 0.0, 0.0, 0.0
    rng = b.high - b.low
    pos = (b.close - b.low) / rng
    lower = (min(b.open, b.close) - b.low) / rng
    pct = (b.close / b.open - 1) * 100 if b.open else 0.0
    hit = pos >= 0.60 and (lower >= 0.40 or pct >= 0.15)
    return hit, pos, lower, pct


def _space_thresholds(code: str) -> tuple[float, float]:
    """底部信号的「向上空间」门槛：(最小空间%, 最小盈亏比)。ETF 放宽空间要求。"""
    is_etf = str(code).startswith(("51", "56", "58", "15", "16", "18"))
    return (0.8, 1.5) if is_etf else (1.5, 1.5)


def _overhead_target(today: list[KlineData], idx: int, price: float,
                     prev_close: Optional[float], day_open: Optional[float]) -> Optional[float]:
    """最近的结构性压力位：昨收 / 今开 / 早盘高点 / 日内高点（取现价上方最近者）。"""
    m_high = None
    for b in today[:idx]:
        if (bar_minutes(b.date) or 0) <= 630 and b.high is not None:
            m_high = b.high if m_high is None else max(m_high, b.high)
    day_high = max((b.high for b in today[:idx + 1] if b.high is not None), default=None)
    cands = [c for c in (prev_close, day_open, m_high, day_high) if c is not None]
    above = [c for c in cands if c > price * 1.001]
    return min(above) if above else None


def evaluate_bottom_state(
    code: str,
    name: str,
    bars: list[KlineData],
    applicable: Optional[bool] = None,
    min_bars: int = 5,
) -> Optional[BottomState]:
    """用 5 分钟 K 线计算某标的当日「探底回升」状态（镜像顶部雷达）。

    状态机：
        B1 预警：5min 创日内新低却收在区间上沿（长下影/阳线，常伴缩量新低），
                且下一根不再创新低。
        B2 确认：B1 后连续 2 根收盘站上 VWAP，且现价较信号低点反弹 ≥0.3%、
                价格不低于 B1 触发价。
        B3 启动：收盘突破早盘（10:30 前）高点。

    另算「向上空间」：到昨收/今开/早盘高点/日内高点中最近压力位的空间，
    以及到信号低点的止损距离与盈亏比，用于判断「拉升初期向上空间是否够大」。
    """
    today, prev = split_last_day(bars)
    if len(today) < min_bars:
        return None
    valid = [b for b in today if None not in (b.open, b.high, b.low, b.close)]
    if len(valid) < min_bars:
        return None

    prev_close = None
    if prev:
        prev_close = next((b.close for b in reversed(prev) if b.close), None)
    applicable = is_high_beta(code, name) if applicable is None else applicable

    run_lo = float("inf")
    run_lo_time = ""
    cand_idx: Optional[int] = None
    cand_bar: Optional[KlineData] = None
    cand_shrink = False
    b1: Optional[BottomLevelHit] = None
    b2: Optional[BottomLevelHit] = None
    b3: Optional[BottomLevelHit] = None
    b1_idx: Optional[int] = None

    cum_pv = 0.0
    cum_v = 0.0
    vwaps: list[float] = []

    for i, b in enumerate(today):
        if b.volume and b.volume > 0:
            cum_pv += ((b.high + b.low + b.close) / 3.0) * b.volume
            cum_v += b.volume
        vwaps.append(cum_pv / cum_v if cum_v else b.close)

        prev_lo = run_lo
        if b.low < run_lo:
            run_lo = b.low
            run_lo_time = _hm(b.date)

        # 新低作废：之前判断的底部被向下突破 → 清空，重新武装
        if cand_bar is not None and b.low < cand_bar.low * 0.999:
            cand_idx = None
            cand_bar = None
            cand_shrink = False
            b1 = b2 = b3 = None
            b1_idx = None

        # B1 失败：触发后收盘又跌回 B1 触发价下方 0.2% → 反弹证伪，清空
        if b1 is not None and b.close is not None and b.close < b1.price * 0.998:
            cand_idx = None
            cand_bar = None
            cand_shrink = False
            b1 = b2 = b3 = None
            b1_idx = None

        m = bar_minutes(b.date)
        if m is not None and m >= 575 and b.low <= prev_lo:
            hit, pos, lower, pct = _is_strong_close_bar(b)
            if hit:
                shrink = False
                if i >= 3:
                    prior = [x.volume for x in today[i - 3:i] if x.volume]
                    if prior:
                        shrink = bool(b.volume and b.volume < max(prior))
                cand_idx = i
                cand_bar = b
                cand_shrink = shrink

        # B1：下一根不再创新低
        if cand_bar is not None and cand_idx is not None and i == cand_idx + 1 and b1 is None:
            if b.low > cand_bar.low:
                note = "探底回升：5min 创日内新低后收在区间上沿"
                if cand_shrink:
                    note += "，且缩量新低（抛压衰竭）"
                b1 = BottomLevelHit(
                    level=BOTTOM_LEVEL_B1,
                    time=_hm(b.date),
                    price=b.close,
                    bar_low=cand_bar.low,
                    note=note,
                )
                b1_idx = i

        # B2：B1 后连续 2 根站上 VWAP + 较低点反弹 ≥0.3% + 不低于 B1 价
        if (b1 is not None and b2 is None and cand_bar is not None
                and b1_idx is not None and i > b1_idx and i >= 1):
            if (today[i - 1].close is not None and today[i - 1].close > vwaps[i - 1]
                    and b.close is not None and b.close > vwaps[i]
                    and b.close > cand_bar.low * 1.003
                    and b.close >= b1.price):
                b2 = BottomLevelHit(
                    level=BOTTOM_LEVEL_B2,
                    time=_hm(b.date),
                    price=b.close,
                    bar_low=cand_bar.low,
                    note=f"连续2根5min站上VWAP({vwaps[i]:.3f})，较日内低点反弹"
                         f"{(b.close / cand_bar.low - 1) * 100:.2f}%",
                )

        # B3：突破早盘（≤10:30）高点
        if b2 is not None and b3 is None and i >= 3:
            am_highs = [
                x.high for x in today[:i]
                if (bar_minutes(x.date) or 0) <= 630 and x.high is not None
            ]
            if len(am_highs) >= 3 and b.close is not None and b.close > max(am_highs):
                b3 = BottomLevelHit(
                    level=BOTTOM_LEVEL_B3,
                    time=_hm(b.date),
                    price=b.close,
                    bar_low=cand_bar.low if cand_bar else 0.0,
                    note=f"突破早盘高点{max(am_highs):.3f}，底部启动确认",
                )

    last = today[-1]
    level = BOTTOM_LEVEL_B3 if b3 else (BOTTOM_LEVEL_B2 if b2 else (BOTTOM_LEVEL_B1 if b1 else ""))
    vwap = vwaps[-1] if vwaps else 0.0
    day_low = run_lo if run_lo < float("inf") else (last.low or 0.0)
    rebound = (last.close / day_low - 1) * 100 if day_low else 0.0
    gap = None
    if prev_close and today and today[0].open:
        gap = (today[0].open / prev_close - 1) * 100

    # 向上空间 / 止损 / 盈亏比（只在有底部信号时计算）
    upside = overhead = downside = rr = None
    space_ok = False
    if level and last.close:
        overhead = _overhead_target(today, len(today) - 1, last.close, prev_close,
                                    today[0].open if today else None)
        if overhead:
            upside = (overhead / last.close - 1) * 100
        # 止损：信号低点/日内低点再留 0.2%(ETF)/0.3%(个股) 缓冲，避免把止损贴太近
        stop_low = min(cand_bar.low, day_low) if cand_bar is not None else day_low
        if stop_low and stop_low < last.close:
            buffer = 0.002 if str(code).startswith(("51", "56", "58", "15", "16", "18")) else 0.003
            stop = stop_low * (1 - buffer)
            downside = (last.close - stop) / last.close * 100
        if upside is not None and downside is not None:
            downside = max(downside, 0.2)  # 止损距离下限，避免 RR 被极小分母放大
            rr = upside / downside
            min_space, min_rr = _space_thresholds(code)
            # 只有 B2/B3（确认后）才谈「空间够大」；B1 只提示潜在空间
            space_ok = (BOTTOM_RANK.get(level, 0) >= 2
                        and upside >= min_space and rr >= min_rr)

    reasons: list[str] = []
    if b1:
        reasons.append(b1.note)
    if b2:
        reasons.append(b2.note)
    if b3:
        reasons.append(b3.note)
    if level and upside is not None:
        reasons.append(
            f"向上空间{upside:+.2f}%（至{overhead:.3f}）"
            + (f"，止损空间{downside:.2f}%，盈亏比{rr:.1f}x" if downside and rr else "")
        )

    return BottomState(
        code=code,
        name=name,
        applicable=applicable,
        level=level,
        price=last.close or 0.0,
        time=_hm(last.date),
        day_low=day_low,
        low_time=run_lo_time,
        prev_close=prev_close,
        gap_pct=gap,
        rebound_pct=rebound,
        vwap=vwap,
        vol_shrink=cand_shrink,
        b1=b1,
        b2=b2,
        b3=b3,
        upside_pct=upside,
        overhead=overhead,
        downside_pct=downside,
        rr=rr,
        space_ok=space_ok,
        reasons=reasons,
        bar_count=len(today),
    )


# ============================================================
# 组合/回测辅助
# ============================================================

def should_alert(prev_level: str, new_level: str) -> bool:
    """等级是否升级（L1→L2→L3 才值得立即推送）。"""
    return LEVEL_RANK.get(new_level, 0) > LEVEL_RANK.get(prev_level, 0)


def backtest_bottom_summary(bars_by_day: dict[str, list[KlineData]]) -> dict:
    """镜像回测：B1/B2/B3 触发后「触发→收盘」的收益（收涨为胜）。

    额外统计 B2 中 `space_ok=True`（向上空间/盈亏比达标）的子集，验证
    「拉升初期空间大」是否真的对应更好的后续表现。
    """
    out: dict[str, dict] = {}
    total_days = sum(1 for d in bars_by_day if len(bars_by_day[d]) >= 8)
    for lv in (BOTTOM_LEVEL_B1, BOTTOM_LEVEL_B2, BOTTOM_LEVEL_B3):
        rets: list[float] = []
        space_rets: list[float] = []
        for day in sorted(bars_by_day):
            today = bars_by_day[day]
            if len(today) < 8:
                continue
            st = evaluate_bottom_state("_", "_", today, applicable=True)
            if st is None:
                continue
            hit = {"B1": st.b1, "B2": st.b2, "B3": st.b3}[lv]
            if not hit:
                continue
            close = today[-1].close
            if not close or not hit.price:
                continue
            ret = (close / hit.price - 1) * 100
            rets.append(ret)
            if lv == BOTTOM_LEVEL_B2 and st.space_ok:
                space_rets.append(ret)
        if rets:
            out[lv] = {
                "n": len(rets),
                "hit_rate": len(rets) / total_days if total_days else 0.0,
                "win_rate": sum(1 for r in rets if r > 0) / len(rets),
                "avg_ret": sum(rets) / len(rets),
                "space_n": len(space_rets),
                "space_avg_ret": (sum(space_rets) / len(space_rets)) if space_rets else None,
            }
    return out


def backtest_summary(bars_by_day: dict[str, list[KlineData]]) -> dict:
    """对单个标的按日回测 L1/L2/L3 触发后的「触发→收盘」收益。

    Args:
        bars_by_day: {交易日: 当日 5min bars}

    Returns:
        {"L1": {...}, "L2": {...}, "L3": {...}}，每层含
        n / hit_rate（有信号天数占比）/ win_rate（信号后收跌占比）/ avg_ret。
        基线对照由 skill 侧按「同一时刻→收盘」另算，避免把 regime 漂移
        误当成信号 alpha。
    """
    out: dict[str, dict] = {}
    total_days = sum(1 for d in bars_by_day if len(bars_by_day[d]) >= 8)
    for lv in (LEVEL_L1, LEVEL_L2, LEVEL_L3):
        rets: list[float] = []
        for day in sorted(bars_by_day):
            today = bars_by_day[day]
            if len(today) < 8:
                continue
            st = evaluate_top_state("_", "_", today, applicable=True)
            if st is None:
                continue
            hit = {"L1": st.l1, "L2": st.l2, "L3": st.l3}[lv]
            if not hit:
                continue
            close = today[-1].close
            if not close or not hit.price:
                continue
            rets.append((close / hit.price - 1) * 100)
        if rets:
            out[lv] = {
                "n": len(rets),
                "hit_rate": len(rets) / total_days if total_days else 0.0,
                "win_rate": sum(1 for r in rets if r < 0) / len(rets),
                "avg_ret": sum(rets) / len(rets),
            }
    return out
