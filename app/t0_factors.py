"""做T信号因子提取（信号事件落库 + 事后回测用）。

这里**不做评分**，只把 T0MonitorThread 生成信号时已经算出的各类条件，按若干
相对独立的维度（共振轴）归类，供：

- 事件落库（state/t0_signal_events.jsonl）记录「多重信号共振」程度；
- 回测脚本按因子分组统计前向收益，验证哪些维度真的有效；
- 样本足够后再据此定权重，而不是现在拍脑袋给一个「确定性分数」。

维度设计原则：同一维度内的条件高度相关（都来自同一个判断逻辑），跨维度才算
「共振」。例如「接近支撑」和「筹码峰支撑」同属 key_level，合计仍只算 1 个轴。
"""
from __future__ import annotations

from typing import Dict, Iterable, Optional

# 共振轴 → (中文标签, 关键词)
# 关键词匹配的是 _check_buy_conditions / _check_sell_conditions 生成的原因文本，
# 文本由本仓库固定生成，改动原因文案时需同步维护这里。
AXIS_LABELS: Dict[str, str] = {
    "key_level": "关键位",
    "momentum": "动能",
    "trend": "趋势",
    "volume_price": "量价",
    "order_book": "盘口资金",
    "bollinger": "布林",
    "intraday": "日内结构",
}

_AXIS_KEYWORDS: Dict[str, tuple[str, ...]] = {
    "key_level": ("支撑", "压力", "筹码峰"),
    "momentum": ("RSI", "KDJ", "乖离"),
    "trend": ("均线多头", "均线空头", "多头回调", "空头反弹",
              "MA20>MA60", "MA20<MA60"),
    "volume_price": ("缩量", "地量", "放量", "天量", "滞涨", "止跌"),
    "order_book": ("委比", "外盘/内盘", "内盘/外盘", "主力流入", "主力流出",
                   "机构吸筹", "机构出逃", "背离"),
    "bollinger": ("BB挤压",),
    "intraday": ("日内低位", "日内高位", "低于开盘", "高于开盘",
                 "高振幅", "跳空回补"),
}

AXIS_TOTAL = len(AXIS_LABELS)


def classify_axes(reasons: Iterable[str],
                  signal_type: str,
                  *,
                  trend_direction: int = 0,
                  ma_align: str = "",
                  bb_signal: str = "",
                  bb_squeeze: bool = False,
                  vol_stagflation_count: int = 0,
                  vol_absorption_count: int = 0) -> Dict[str, bool]:
    """把一条做T信号的条件归到各共振轴，返回 {轴: 是否确认}。

    Args:
        reasons: 该方向（买入或卖出）的全部触发原因文本
        signal_type: "buy" / "sell"
        trend_direction: 15 分钟跨日趋势 +1 多 / -1 空 / 0 缠绕
        ma_align: 5 分钟均线排列文本
        bb_signal: 布林位置（触及上轨/下轨/偏强/偏弱/中性）
        bb_squeeze: 是否布林挤压
        vol_stagflation_count: 今日放量滞涨 bar 数
        vol_absorption_count: 今日放量止跌 bar 数
    """
    text = " ".join(str(r) for r in (reasons or []))
    is_buy = signal_type == "buy"

    axes: Dict[str, bool] = {
        axis: any(kw in text for kw in kws)
        for axis, kws in _AXIS_KEYWORDS.items()
    }

    # 趋势轴：15min 趋势与信号同向，或 5min 均线排列同向
    if trend_direction == (1 if is_buy else -1):
        axes["trend"] = True
    if ma_align:
        if is_buy and ma_align in ("多头排列", "多头回调"):
            axes["trend"] = True
        elif not is_buy and ma_align in ("空头排列", "空头反弹"):
            axes["trend"] = True

    # 布林轴：方向对应的轨道（挤压时同理）
    band = "下轨" if is_buy else "上轨"
    if band in (bb_signal or ""):
        axes["bollinger"] = True
    if bb_squeeze and band in (bb_signal or ""):
        axes["bollinger"] = True

    # 量价轴：分时放量止跌（买）/ 放量滞涨（卖）单根 bar 确认
    if is_buy and vol_absorption_count >= 2:
        axes["volume_price"] = True
    if (not is_buy) and vol_stagflation_count >= 2:
        axes["volume_price"] = True

    return axes


def resonance_count(axes: Optional[Dict[str, bool]]) -> int:
    """共振轴确认数量（0 ~ AXIS_TOTAL）。"""
    if not axes:
        return 0
    return sum(1 for v in axes.values() if v)


def axes_label(axes: Optional[Dict[str, bool]]) -> str:
    """把确认的共振轴拼成可读文本，如「关键位/量价/盘口资金」。"""
    if not axes:
        return "—"
    names = [AXIS_LABELS.get(k, k) for k, v in axes.items() if v]
    return "/".join(names) if names else "—"
