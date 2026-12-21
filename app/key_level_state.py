"""关键位状态机：把「冲过/没冲过、稳住/没稳住」翻译成持仓动作倾向。

背景：``technical.analyze_key_level_behavior`` 只回答「有没有出现某类关键位行为」，
回看 15 根 K 线（信号会滞留多日），且只进评分/提醒、不直接给仓位动作。本模块在
同样的「关键位动态」思路下收紧为可执行的日K级状态机：

  - 只用最近 ``FRESH_BARS`` 根已完成 K 线 + 当日 bar 判断测试/确认，避免陈旧信号
    驱动仓位；
  - 「正在测试但未选方向」单独成态（wait），不提前判减仓/加仓；
  - 「顺利冲过 / 稳住」要求越过 ATR 缓冲、且出现回踩确认/反弹确认，避免影线或
    盘中假突破误判；
  - 同一窗口同时出现压力受阻与支撑确认 → 区间震荡（conflict），不发出方向动作；
  - 关键位结果不另起一套仓位信号，而是叠加/修正 ``detect_stage`` 的阶段动作：
    一致时加置信度，冲突时改为「继续持有 / 暂缓卖出 / 暂缓加仓」等暂缓类动作。

状态 → 动作倾向（stance）：
  breakout / breakout_retest       → hold               （顺利冲过 → 继续持有）
  resistance_rejection             → reduce             （没冲过 → 减仓）
  support_hold                     → add_or_defer_sell  （支撑稳住 → 可加/暂缓卖）
  support_breakdown                → sell_or_defer_add  （没稳住 → 卖出/暂缓加）
  breakout_pending / testing_* /
  breakdown_pending / conflict     → wait               （等确认，不提前动作）
  neutral                          → none               （远离关键位，无约束）
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Optional

from .models import KlineData
from .technical import calc_support_resistance, _calc_pivot_points


# ---- 状态枚举 ----
STATE_BREAKOUT = "breakout"
STATE_BREAKOUT_RETEST = "breakout_retest"
STATE_BREAKOUT_PENDING = "breakout_pending"
STATE_RESISTANCE_REJECTION = "resistance_rejection"
STATE_TESTING_RESISTANCE = "testing_resistance"
STATE_SUPPORT_HOLD = "support_hold"
STATE_SUPPORT_BREAKDOWN = "support_breakdown"
STATE_BREAKDOWN_PENDING = "breakdown_pending"
STATE_TESTING_SUPPORT = "testing_support"
STATE_CONFLICT = "conflict"
STATE_NEUTRAL = "neutral"

# ---- 动作倾向（stance）----
STANCE_HOLD = "hold"
STANCE_REDUCE = "reduce"
STANCE_ADD_OR_DEFER_SELL = "add_or_defer_sell"
STANCE_SELL_OR_DEFER_ADD = "sell_or_defer_add"
STANCE_WAIT = "wait"
STANCE_NONE = "none"

STATE_LABELS = {
    STATE_BREAKOUT: "冲过压力·继续持有",
    STATE_BREAKOUT_RETEST: "突破回踩确认·继续持有",
    STATE_BREAKOUT_PENDING: "越过压力未稳·待确认",
    STATE_RESISTANCE_REJECTION: "压力受阻·没冲过",
    STATE_TESTING_RESISTANCE: "测试压力·等方向",
    STATE_SUPPORT_HOLD: "支撑稳住·可加/暂缓卖",
    STATE_SUPPORT_BREAKDOWN: "跌破支撑·卖出/暂缓加",
    STATE_BREAKDOWN_PENDING: "支撑暂破·未确认",
    STATE_TESTING_SUPPORT: "测试支撑·等确认",
    STATE_CONFLICT: "区间震荡·等选择",
    STATE_NEUTRAL: "远离关键位",
}

_STATE_TO_STANCE = {
    STATE_BREAKOUT: STANCE_HOLD,
    STATE_BREAKOUT_RETEST: STANCE_HOLD,
    STATE_RESISTANCE_REJECTION: STANCE_REDUCE,
    STATE_SUPPORT_HOLD: STANCE_ADD_OR_DEFER_SELL,
    STATE_SUPPORT_BREAKDOWN: STANCE_SELL_OR_DEFER_ADD,
    STATE_BREAKOUT_PENDING: STANCE_WAIT,
    STATE_TESTING_RESISTANCE: STANCE_WAIT,
    STATE_BREAKDOWN_PENDING: STANCE_WAIT,
    STATE_TESTING_SUPPORT: STANCE_WAIT,
    STATE_CONFLICT: STANCE_WAIT,
    STATE_NEUTRAL: STANCE_NONE,
}

# ---- 阈值（与 analyze_key_level_behavior 同口径，单位 ATR）----
FRESH_BARS = 3            # 只认最近 N 根已完成 K 线 + 当日 bar 的测试
PROXIMITY_ATR = 0.8       # 「触及」关键位的接近带
MEANINGFUL_ATR = 0.4      # 受阻回落 / 支撑反弹的最小幅度
BUF_BREAK_ATR = 0.2       # 突破压力需超过的缓冲（防盘中假突破）
BUF_BREAKDOWN_ATR = 0.3   # 跌破支撑需超过的缓冲（与旧逻辑 30% ATR 对齐）
RETEST_ATR = 0.6          # 突破后回踩确认的容忍带
TEST_ZONE_ATR = 0.5       # 距关键位 ≤ 此距离视作「正在测试」
LOOKBACK = 20


@dataclass
class KeyLevelState:
    """关键位状态判定结果（纯数据，无副作用）。"""
    state: str = STATE_NEUTRAL
    stance: str = STANCE_NONE
    label: str = STATE_LABELS[STATE_NEUTRAL]
    detail: str = ""
    level: Optional[float] = None
    level_type: str = ""              # "resistance" / "support" / ""
    support: Optional[float] = None
    resistance: Optional[float] = None
    atr: Optional[float] = None
    distance_pct: Optional[float] = None  # 现价距关键位的距离 %
    test_date: str = ""               # 触发测试的 K 线日期
    valid: bool = True
    reasons: list[str] = field(default_factory=list)


@dataclass
class KeyLevelAdjustment:
    """关键位状态叠加到阶段动作后的结果。"""
    action: Optional[str] = None      # add / reduce / hold / defer_add / None
    confidence: int = 0
    label_override: str = ""          # 非空时覆盖 PositionSignal.action_label
    override: bool = False            # 是否改变了阶段引擎的原始动作
    notes: list[str] = field(default_factory=list)


def _lvl(v: Optional[float]) -> str:
    return f"{v:.3f}" if v is not None else "--"


def _pct(a: float, b: float) -> float:
    return abs(a - b) / b * 100 if b else 0.0


def evaluate_key_level_state(
    klines: list[KlineData],
    price: float,
    support: Optional[float] = None,
    resistance: Optional[float] = None,
    atr: Optional[float] = None,
    *,
    fresh_bars: int = FRESH_BARS,
    lookback: int = LOOKBACK,
) -> KeyLevelState:
    """判定当前价格相对关键位的状态（冲过/没冲过/稳住/没稳住/测试中）。

    Args:
        klines: 日 K 线（升序；若最后一根是当日 bar 会自动拆出，仅用于测试判断，
                不参与关键位计算，避免当日未完成 bar 制造假支撑/压力）。
        price: 现价（实时价或收盘价）。
        support / resistance / atr: 可选，显式给出关键位（测试/外部已算过时复用）；
                默认用「摆动点 + 枢轴点 + 近 20 日高低点」取现价上下最近位
                （**不含成交密集区**，避免筹码簇贴着现价导致恒判「测试中」）。
    """
    kl = KeyLevelState()
    if not klines or price is None or price <= 0:
        kl.valid = False
        kl.reasons.append("无K线或现价无效，无法判定关键位")
        return kl

    price = float(price)
    today_str = datetime.date.today().isoformat()
    hist = list(klines)
    today_bar: Optional[KlineData] = None
    last_date = str(getattr(klines[-1], "date", "") or "")[:10]
    if last_date == today_str and len(klines) >= 2:
        today_bar = klines[-1]
        hist = list(klines[:-1])

    if len(hist) < 10:
        kl.valid = False
        kl.reasons.append(f"已完成K线仅 {len(hist)} 根（需 ≥10），无法判定关键位")
        return kl

    sr = calc_support_resistance(hist, lookback=lookback)
    if atr is None or atr <= 0:
        atr = sr.atr if sr.atr else price * 0.02
    if not atr or atr <= 0:
        atr = price * 0.02

    # ---- 结构性关键位（摆动点 + 枢轴点 + 近 N 日高低点）----
    if support is None or resistance is None:
        # 枢轴点用最后一根**已完成** bar（即昨天）的 HLC 自行计算：
        # calc_support_resistance 内部取 window[-2]（假设最后一根是当天），
        # 而这里传入的 hist 已剔除当日 bar，直接复用会错位到前天。
        pivot_supports: list[float] = []
        pivot_resistances: list[float] = []
        last_completed = hist[-1]
        if last_completed.high and last_completed.low and last_completed.close:
            ps, pr = _calc_pivot_points(last_completed.high, last_completed.low, last_completed.close)
            pivot_supports = [round(x, 3) for x in ps]
            pivot_resistances = [round(x, 3) for x in pr]
        cands_sup = [float(x) for x in (list(sr.swing_supports or []) + pivot_supports)
                     if x and x > 0]
        cands_res = [float(x) for x in (list(sr.swing_resistances or []) + pivot_resistances)
                     if x and x > 0]
        window = hist[-lookback:]
        highs = [k.high for k in window if k.high]
        lows = [k.low for k in window if k.low]
        if highs:
            cands_res.append(float(max(highs)))
        if lows:
            cands_sup.append(float(min(lows)))
        if support is None and cands_sup:
            below = [s for s in cands_sup if s < price]
            support = max(below) if below else min(cands_sup)
        if resistance is None and cands_res:
            above = [r for r in cands_res if r > price]
            resistance = min(above) if above else max(cands_res)

    support = float(support) if support and support > 0 else None
    resistance = float(resistance) if resistance and resistance > 0 else None
    atr = float(atr)

    kl.support = round(support, 3) if support else None
    kl.resistance = round(resistance, 3) if resistance else None
    kl.atr = round(atr, 4)

    proximity = PROXIMITY_ATR * atr
    meaningful = MEANINGFUL_ATR * atr
    buf_break = max(BUF_BREAK_ATR * atr, price * 0.001)
    buf_breakdown = BUF_BREAKDOWN_ATR * atr
    retest_zone = RETEST_ATR * atr
    test_zone = TEST_ZONE_ATR * atr

    # 阈值上限：窄幅区间 / 高波标的里 0.8 ATR 可能大于「支撑~压力」一半，
    # 会把两边同时罩住导致恒判「测试/冲突」→ 用区间宽与价格百分比封顶。
    range_w = (resistance - support) if (support is not None and resistance is not None
                                         and resistance > support) else None
    if range_w and range_w > 0:
        proximity = min(proximity, 0.4 * range_w)
        test_zone = min(test_zone, 0.25 * range_w)
        retest_zone = min(retest_zone, 0.5 * range_w)
    proximity = min(proximity, price * 0.02)
    test_zone = min(test_zone, price * 0.015)

    test_bars = list(hist[-fresh_bars:]) + ([today_bar] if today_bar is not None else [])

    def _set(state: str, detail: str, *, level: Optional[float] = None,
             level_type: str = "", test_date: str = "") -> KeyLevelState:
        kl.state = state
        kl.stance = _STATE_TO_STANCE.get(state, STANCE_NONE)
        kl.label = STATE_LABELS.get(state, state)
        kl.detail = detail
        kl.level = round(level, 3) if level is not None else None
        kl.level_type = level_type
        kl.test_date = test_date
        if level is not None and level > 0:
            kl.distance_pct = round(abs(price - level) / level * 100, 2)
        kl.reasons = [f"关键位[{kl.label}] {detail}"]
        return kl

    if support is None and resistance is None:
        return _set(STATE_NEUTRAL, "无可用支撑/压力位")

    # ---- 1) 跌破支撑（没稳住）----
    if support is not None and price < support:
        drop = support - price
        if drop > buf_breakdown:
            return _set(
                STATE_SUPPORT_BREAKDOWN,
                f"现价{price:.3f}跌破支撑{support:.3f}（-{_pct(price, support):.1f}%，"
                f"超缓冲{buf_breakdown:.3f}）→ 没稳住",
                level=support, level_type="support",
            )
        return _set(
            STATE_BREAKDOWN_PENDING,
            f"现价{price:.3f}略破支撑{support:.3f}（-{_pct(price, support):.2f}%，"
            f"未超缓冲{buf_breakdown:.3f}）→ 待确认是否守住",
            level=support, level_type="support",
        )

    # ---- 2) 冲过压力（顺利冲过 / 刚越过未稳 / 突破回踩确认）----
    if resistance is not None and price > resistance:
        if price > resistance + buf_break:
            retest = None
            for i, k in enumerate(test_bars):
                if k.high is not None and k.high > resistance:
                    for k2 in test_bars[i + 1:]:
                        if k2.low is not None and abs(k2.low - resistance) <= retest_zone:
                            retest = (k, k2)
                            break
                    if retest:
                        break
            if retest:
                bk, rt = retest
                rt_date = str(rt.date or "")[:10]
                return _set(
                    STATE_BREAKOUT_RETEST,
                    f"突破压力{resistance:.3f}后在{rt_date}回踩低点{rt.low:.3f}不破，"
                    f"现价{price:.3f}站稳上方 → 突破确认",
                    level=resistance, level_type="resistance", test_date=rt_date,
                )
            return _set(
                STATE_BREAKOUT,
                f"现价{price:.3f}站上压力{resistance:.3f}（+{_pct(price, resistance):.1f}%，"
                f"超缓冲{buf_break:.3f}）→ 顺利冲过",
                level=resistance, level_type="resistance",
            )
        return _set(
            STATE_BREAKOUT_PENDING,
            f"现价{price:.3f}刚越过压力{resistance:.3f}（+{_pct(price, resistance):.2f}%，"
            f"未超缓冲{buf_break:.3f}）→ 待站稳",
            level=resistance, level_type="resistance",
        )

    # ---- 3) 现价在支撑与压力之间：近 FRESH_BARS 的测试事件 ----
    rej = None
    if resistance is not None and price < resistance:
        for k in reversed(test_bars):
            h = k.high
            if h is None:
                continue
            # 贴压力带内冲高回落；或冲高越过多条 ATR 后跌回（假突破，也算没冲过）
            if (resistance - proximity) <= h and (h - price) >= meaningful:
                rej = (k, float(h))
                break

    conf = None
    if support is not None and price > support:
        for k in reversed(test_bars):
            lo = k.low
            if lo is None:
                continue
            # 只在支撑附近的 proximity 带内认「回踩确认」，避免深跌行情里把远低于
            # 支撑的历史低点误判成支撑守住
            if abs(lo - support) <= proximity and (price - lo) >= meaningful:
                conf = (k, float(lo))
                break

    if rej and conf and resistance is not None and support is not None:
        rk, rh = rej
        ck, cl = conf
        return _set(
            STATE_CONFLICT,
            f"近{fresh_bars}日同时出现压力受阻（{str(rk.date or '')[:10]} 高{rh:.3f}→回落）"
            f"与支撑确认（{str(ck.date or '')[:10]} 低{cl:.3f}→反弹），区间{support:.3f}~{resistance:.3f}震荡",
            level=resistance, level_type="resistance",
        )

    if rej:
        rk, rh = rej
        rdate = str(rk.date or "")[:10]
        if rh > resistance + proximity:
            detail = (f"{rdate}冲高{rh:.3f}远越压力{resistance:.3f}后跌回{price:.3f}"
                      f"（-{(rh - price) / rh * 100:.1f}%）→ 假突破没站稳")
        elif rh > resistance:
            detail = (f"{rdate}冲高{rh:.3f}越过压力{resistance:.3f}后跌回{price:.3f}"
                      f"（-{(rh - price) / rh * 100:.1f}%）→ 没站稳/没冲过")
        else:
            detail = (f"{rdate}冲高{rh:.3f}至压力{resistance:.3f}后回落至{price:.3f}"
                      f"（-{(rh - price) / rh * 100:.1f}%）→ 没冲过")
        return _set(
            STATE_RESISTANCE_REJECTION, detail,
            level=resistance, level_type="resistance", test_date=rdate,
        )

    if conf:
        ck, cl = conf
        cdate = str(ck.date or "")[:10]
        return _set(
            STATE_SUPPORT_HOLD,
            f"{cdate}回踩低点{cl:.3f}至支撑{support:.3f}后反弹至{price:.3f}"
            f"（+{(price - cl) / cl * 100:.1f}%）→ 稳住",
            level=support, level_type="support", test_date=cdate,
        )

    # ---- 4) 未出现测试事件：看是否贴近关键位（测试中）----
    if resistance is not None and price < resistance and (resistance - price) <= test_zone:
        return _set(
            STATE_TESTING_RESISTANCE,
            f"现价{price:.3f}距压力{resistance:.3f}仅{_pct(price, resistance):.2f}%"
            f"（{(resistance - price) / atr:.1f} ATR）→ 测试压力，等能否冲过",
            level=resistance, level_type="resistance",
        )
    if support is not None and price > support and (price - support) <= test_zone:
        return _set(
            STATE_TESTING_SUPPORT,
            f"现价{price:.3f}距支撑{support:.3f}仅{_pct(price, support):.2f}%"
            f"（{(price - support) / atr:.1f} ATR）→ 测试支撑，等能否守住",
            level=support, level_type="support",
        )

    # ---- 5) 远离关键位 ----
    parts = []
    if support is not None:
        parts.append(f"支撑{support:.3f}（-{_pct(price, support):.2f}%）")
    if resistance is not None:
        parts.append(f"压力{resistance:.3f}（+{_pct(price, resistance):.2f}%）")
    return _set(STATE_NEUTRAL, "现价远离关键位：" + " / ".join(parts))


def apply_key_level_to_stage(
    stage_action: Optional[str],
    stage: str,
    kl: KeyLevelState,
    *,
    base_confidence: int = 50,
    regime: str = "",
) -> KeyLevelAdjustment:
    """把关键位状态叠加到阶段动作上，返回最终动作 + 置信度 + 理由。

    Args:
        stage_action: detect_stage 给出的动作 'add' / 'reduce' / None（主升浪/震荡市，
                      或信号被 regime 门控抑制）。
        stage: detect_stage 阶段名（仅用于文案判断，如「主升浪」）。
        kl: evaluate_key_level_state 的结果。
        base_confidence: 阶段信号置信度。
        regime: 板块广度 regime（牛市/熊市/震荡，可空）。

    规则表（阶段动作 × 关键位状态）：
      add × 冲过压力        → add（+5 置信）
      add × 压力受阻        → defer_add（暂缓加仓，-10）
      add × 支撑稳住        → add（+5；熊市不加码）
      add × 跌破支撑        → defer_add（暂缓加仓，-15；提示反抽卖出/止损）
      add × 测试中/未确认   → defer_add（等关键位确认，-5）
      reduce × 冲过压力      → hold（继续持有，暂缓卖出）
      reduce × 支撑稳住      → hold（暂缓卖出，跌破支撑再减）
      reduce × 压力受阻      → reduce（+5 确认）
      reduce × 跌破支撑      → reduce（+10，卖出/减仓更坚决）
      无阶段动作 × 跌破支撑  → reduce（卖出/减仓）
      无阶段动作 × 压力受阻  → reduce（减仓）
      无阶段动作 × 支撑稳住  → 主升浪 + 非熊市 → add（回踩加仓）；其余无信号
    """
    state = kl.state
    lv = _lvl(kl.level)
    st = kl.stance
    notes: list[str] = []
    override = False
    label = ""
    action = stage_action
    conf = int(base_confidence or 50)
    is_bear = (regime == "熊市")

    if not kl.valid or state == STATE_NEUTRAL:
        return KeyLevelAdjustment(action=action, confidence=conf, notes=notes)

    # ---------- 无阶段动作（主升浪/震荡市/被门控）----------
    if stage_action is None:
        if st == STANCE_HOLD:
            # 冲过关键位 → 继续持有；默认本就是持有，不另发信号
            return KeyLevelAdjustment(action=None, confidence=0, notes=notes)
        if state == STATE_SUPPORT_HOLD:
            if stage == "主升浪" and not is_bear:
                notes.append(
                    f"关键位：回踩支撑{lv}稳住（{kl.detail}）→ 主升浪回踩不破，可小仓加/至少继续持有；"
                    f"跌破{lv}止损"
                )
                return KeyLevelAdjustment(
                    action="add", confidence=55, label_override="🟢 加仓(回踩支撑)",
                    override=True, notes=notes,
                )
            if is_bear:
                notes.append(f"关键位：支撑{lv}企稳但板块为熊市 → 不新增加仓")
            return KeyLevelAdjustment(action=None, confidence=0, notes=notes)
        if state == STATE_RESISTANCE_REJECTION:
            notes.append(
                f"关键位：压力{lv}受阻回落（{kl.detail}）→ 没冲过，减仓；"
                f"重新站上{lv}再考虑持有"
            )
            return KeyLevelAdjustment(
                action="reduce", confidence=55, label_override="🔴 减仓(压力受阻)",
                override=True, notes=notes,
            )
        if state == STATE_SUPPORT_BREAKDOWN:
            notes.append(
                f"关键位：跌破支撑{lv}（{kl.detail}）→ 没稳住，卖出/减仓，止损参考{lv}"
            )
            return KeyLevelAdjustment(
                action="reduce", confidence=65, label_override="🔴 卖出/减仓(跌破支撑)",
                override=True, notes=notes,
            )
        return KeyLevelAdjustment(action=None, confidence=0, notes=notes)

    # ---------- 阶段动作 = add ----------
    if stage_action == "add":
        if state in (STATE_BREAKOUT, STATE_BREAKOUT_RETEST):
            conf = min(95, conf + 5)
            notes.append(
                f"关键位：{kl.label}（{kl.detail}）→ 继续持有，跌回{lv}下方再防守"
            )
        elif state == STATE_RESISTANCE_REJECTION:
            action = "defer_add"; override = True; conf = max(35, conf - 10)
            label = "🟠 暂缓加仓(压力受阻)"
            notes.append(
                f"关键位：压力{lv}受阻回落（{kl.detail}）→ 没冲过，暂缓加仓；"
                f"已持仓反抽不过{lv}可减"
            )
        elif state == STATE_SUPPORT_HOLD:
            if is_bear:
                notes.append(
                    f"关键位：回踩支撑{lv}稳住（{kl.detail}），但板块熊市 → 不加码，仅按原信号轻仓"
                )
            else:
                conf = min(95, conf + 5)
                notes.append(
                    f"关键位：回踩支撑{lv}稳住（{kl.detail}）→ 加仓确认度提升，跌破{lv}止损"
                )
        elif state == STATE_SUPPORT_BREAKDOWN:
            action = "defer_add"; override = True; conf = max(35, conf - 15)
            label = "🟠 暂缓加仓(跌破支撑)"
            notes.append(
                f"关键位：跌破支撑{lv}（{kl.detail}）→ 没稳住，暂缓加仓；"
                f"已持仓反抽不过{lv}应卖出/止损"
            )
        elif state in (STATE_TESTING_RESISTANCE, STATE_BREAKOUT_PENDING):
            action = "defer_add"; override = True; conf = max(35, conf - 5)
            label = "🟠 暂缓加仓(等冲过压力)"
            notes.append(
                f"关键位：{kl.label}（压力{lv}）→ 等站稳{lv}上方再加；冲不过{lv}则减仓"
            )
        elif state in (STATE_TESTING_SUPPORT, STATE_BREAKDOWN_PENDING):
            action = "defer_add"; override = True; conf = max(35, conf - 5)
            label = "🟠 暂缓加仓(等支撑确认)"
            notes.append(
                f"关键位：{kl.label}（支撑{lv}）→ 等守住{lv}并出现反弹再加；跌破{lv}则卖出"
            )
        elif state == STATE_CONFLICT:
            action = "defer_add"; override = True; conf = max(35, conf - 5)
            label = "🟠 暂缓加仓(区间未选方向)"
            notes.append(f"关键位：{kl.detail} → 区间震荡方向未明，暂缓加仓等选择方向")
        else:
            notes.append(f"关键位：{kl.label}（{kl.detail}）")
        return KeyLevelAdjustment(action=action, confidence=min(95, max(30, conf)),
                                  label_override=label, override=override, notes=notes)

    # ---------- 阶段动作 = reduce ----------
    if stage_action == "reduce":
        if st == STANCE_HOLD:
            action = "hold"; override = True; conf = max(45, conf - 5)
            label = ("🟢 继续持有(冲过关键位)" if state == STATE_BREAKOUT
                     else "🟢 继续持有(突破回踩确认)")
            notes.append(
                f"关键位：{kl.label}（{kl.detail}）→ 顺利冲过，继续持有/暂缓减仓；"
                f"跌回{lv}下方再执行减仓"
            )
        elif state == STATE_SUPPORT_HOLD:
            action = "hold"; override = True; conf = max(45, conf - 5)
            label = "🔵 暂缓卖出(支撑稳住)"
            notes.append(
                f"关键位：回踩支撑{lv}稳住（{kl.detail}）→ 暂缓卖出；跌破{lv}再执行减仓"
            )
        elif state == STATE_RESISTANCE_REJECTION:
            conf = min(95, conf + 5)
            label = "🔴 减仓(压力受阻)"
            notes.append(f"关键位：压力{lv}受阻回落（{kl.detail}）→ 没冲过，减仓确认")
        elif state == STATE_SUPPORT_BREAKDOWN:
            conf = min(95, conf + 10)
            label = "🔴 卖出/减仓(跌破支撑)"
            notes.append(f"关键位：跌破支撑{lv}（{kl.detail}）→ 没稳住，卖出/减仓更坚决")
        elif state in (STATE_TESTING_RESISTANCE, STATE_BREAKOUT_PENDING):
            notes.append(
                f"关键位：{kl.label}（压力{lv}）→ 冲过并站稳{lv}则暂缓减仓，冲不过则执行减仓"
            )
        elif state in (STATE_TESTING_SUPPORT, STATE_BREAKDOWN_PENDING):
            notes.append(
                f"关键位：{kl.label}（支撑{lv}）→ 跌破{lv}加速减仓，守住可暂缓减仓"
            )
        elif state == STATE_CONFLICT:
            notes.append(f"关键位：{kl.detail} → 区间震荡，按阶段信号执行/等方向选择")
        else:
            notes.append(f"关键位：{kl.label}（{kl.detail}）")
        return KeyLevelAdjustment(action=action, confidence=min(95, max(30, conf)),
                                  label_override=label, override=override, notes=notes)

    return KeyLevelAdjustment(action=action, confidence=conf, notes=notes)
