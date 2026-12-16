"""
输出呈现 —— 控制台彩色输出 + Markdown 简报
"""

from __future__ import annotations
from datetime import datetime, timedelta
from pathlib import Path

from app.models import Quote, Alert, AnalysisStats, INDEX_TYPE
from app.utils import log, format_volume, format_amount

# ============================================================
# ANSI 颜色常量
# ============================================================

class Color:
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    CYAN = "\033[96m"
    PURPLE = "\033[95m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"


# ============================================================
# 控制台输出
# ============================================================

def print_header() -> None:
    """打印扫描头部"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n{'=' * 70}")
    print(f"{Color.BOLD}{Color.CYAN}  📈 盯盘雷达  {now}{Color.RESET}")
    print(f"{'=' * 70}")


def _format_flow_signal(q: Quote) -> str:
    """生成资金信号标签（紧凑，用于控制台表格）"""
    ff = q.fund_flow
    if ff and ff.is_valid and ff.main_net is not None:
        # 优先检测拆单（更隐蔽、更有价值的信号），显示小单占比
        from app.analyzer import detect_split_order
        split = detect_split_order(ff, q.amount or 0, q.change_pct)
        if split:
            small_pct = ff.small_pct if ff.small_pct is not None else (
                (ff.small_net / q.amount * 100) if (ff.small_net is not None and q.amount) else 0.0)
            if "吸筹" in split:
                return f"{Color.YELLOW}拆单吸筹{abs(small_pct):.0f}%{Color.RESET}"
            return f"{Color.GREEN}拆单出货{abs(small_pct):.0f}%{Color.RESET}"
        # 有资金明细时精准判断
        if ff.is_institution_driven:
            return f"{Color.CYAN}机构吸筹{Color.RESET}"
        elif ff.is_distribution:
            return f"{Color.PURPLE}机构出货{Color.RESET}"
        elif ff.is_retail_driven:
            return f"{Color.YELLOW}散户推升{Color.RESET}"
        elif ff.main_net > 0 and q.amount and q.amount > 0 and ff.main_net / q.amount >= 0.05:
            return f"{Color.RED}主力流入{Color.RESET}"
        elif ff.main_net < 0 and q.amount and q.amount > 0 and abs(ff.main_net) / q.amount >= 0.05:
            return f"{Color.GREEN}主力流出{Color.RESET}"
        else:
            return "  ·中性  "
    # 没资金明细时用 main_net_inflow
    if q.main_net_inflow is not None and q.amount and q.amount > 0:
        pct = q.main_net_inflow / q.amount
        if pct >= 0.1:
            return f"{Color.RED}主力流入{Color.RESET}"
        elif pct <= -0.1:
            return f"{Color.GREEN}主力流出{Color.RESET}"
        elif pct >= 0.05:
            return "  偏多  "
        elif pct <= -0.05:
            return "  偏空  "
    return f"{Color.DIM}  ----  {Color.RESET}"


def _format_compact_flow(value: Optional[float]) -> str:
    """紧凑格式化金额（控制台表格用）"""
    if value is None:
        return f"{Color.DIM}  ---  {Color.RESET}"
    abs_v = abs(value)
    sign = "+" if value >= 0 else "-"
    if abs_v >= 1e8:
        return f"{sign}{abs_v/1e8:.2f}亿"
    elif abs_v >= 1e6:
        return f"{sign}{abs_v/1e4:.0f}万"
    elif abs_v >= 1e4:
        return f"{sign}{abs_v/1e4:.1f}万"
    else:
        return f"{sign}{abs_v:.0f}元"


def print_quotes_table(quotes: list[Quote]) -> None:
    """打印实时行情表格"""
    if not quotes:
        print(f"{Color.YELLOW}  暂无数据{Color.RESET}")
        return

    header = (
        f"{'代码':>8} {'名称':<12} {'最新价':>8} {'均价':>8} "
        f"{'涨跌幅':>8} {'主力净流入':>10} {'总体':>10} {'资金信号':<14} "
        f"{'量比':>6} {'换手率':>8} {'委比':>7} {'委差':>7} {'振幅':>7}"
    )
    print(f"\n{Color.CYAN}{Color.BOLD}{header}{Color.RESET}")
    print(f"{Color.DIM}{'-' * 128}{Color.RESET}")

    for q in quotes:
        price = f"{q.price:.3f}" if q.price is not None else f"{Color.DIM}--{Color.RESET}"

        if q.change_pct is not None:
            cp = f"{q.change_pct:+.2f}%"
            ca = f"{q.change_amt:+.3f}" if q.change_amt is not None else "--"
            if q.change_pct > 0:
                cp = f"{Color.RED}{cp}{Color.RESET}"
                ca = f"{Color.RED}{ca}{Color.RESET}"
            elif q.change_pct < 0:
                cp = f"{Color.GREEN}{cp}{Color.RESET}"
                ca = f"{Color.GREEN}{ca}{Color.RESET}"
        else:
            cp = f"{Color.DIM}--{Color.RESET}"
            ca = f"{Color.DIM}--{Color.RESET}"

        vol_str = format_volume(q.volume)
        amt_str = format_amount(q.amount)

        amp_str = f"{q.amplitude:.2f}%" if q.amplitude is not None else f"{Color.DIM}--{Color.RESET}"
        if q.amplitude is not None and q.amplitude >= 5:
            amp_str = f"{Color.YELLOW}{amp_str}{Color.RESET}"

        # 量比
        if q.volume_ratio is not None:
            vr_str = f"{q.volume_ratio:.2f}"
            if q.volume_ratio >= 1.5:
                vr_str = f"{Color.RED}{vr_str}{Color.RESET}"
            elif q.volume_ratio <= 0.5:
                vr_str = f"{Color.GREEN}{vr_str}{Color.RESET}"
        else:
            vr_str = f"{Color.DIM}--{Color.RESET}"

        # 主力净流入（优先用 fund_flow.main_net，回退到 main_net_inflow）
        flow_val: Optional[float] = None
        if q.fund_flow is not None and q.fund_flow.main_net is not None:
            flow_val = q.fund_flow.main_net
        elif q.main_net_inflow is not None:
            flow_val = q.main_net_inflow

        if flow_val is not None:
            flow_str = _format_compact_flow(flow_val)
            if flow_val > 0:
                flow_str = f"{Color.RED}{flow_str}{Color.RESET}"
            elif flow_val < 0:
                flow_str = f"{Color.GREEN}{flow_str}{Color.RESET}"
            # 非东财口径数据源标注：妙想(东财口径)/新浪实时/腾讯分笔 与东财逐笔口径可能不一致
            if q.fund_flow is not None and q.fund_flow.source == "miaoxiang":
                flow_str += f"{Color.YELLOW}〔妙〕{Color.RESET}"
            elif q.fund_flow is not None and q.fund_flow.source == "sina_rt":
                flow_str += f"{Color.YELLOW}〔新〕{Color.RESET}"
            elif q.fund_flow is not None and q.fund_flow.source == "tencent_tick":
                flow_str += f"{Color.YELLOW}〔腾〕{Color.RESET}"
        else:
            flow_str = f"{Color.DIM}  ---  {Color.RESET}"

        # 总体净流入（超大+大+中+小，东财四档齐全时才有）
        total_net_val = q.fund_flow.total_net if (q.fund_flow and q.fund_flow.total_net is not None) else None
        if total_net_val is not None:
            total_str = _format_compact_flow(total_net_val)
            if total_net_val > 0:
                total_str = f"{Color.RED}{total_str}{Color.RESET}"
            elif total_net_val < 0:
                total_str = f"{Color.GREEN}{total_str}{Color.RESET}"
        else:
            total_str = f"{Color.DIM}  ---  {Color.RESET}"

        # 资金信号
        sig_str = _format_flow_signal(q)

        # 委比
        if q.bid_ask_ratio is not None:
            bar_str = f"{q.bid_ask_ratio:+.1f}%"
            if q.bid_ask_ratio > 30:
                bar_str = f"{Color.RED}{bar_str}{Color.RESET}"
            elif q.bid_ask_ratio < -30:
                bar_str = f"{Color.GREEN}{bar_str}{Color.RESET}"
        else:
            bar_str = f"{Color.DIM}--{Color.RESET}"

        # 委差（委买-委卖，手）：正=委买挂单占优，负=委卖占优
        if q.bid_ask_diff is not None:
            bar_diff_str = f"{q.bid_ask_diff:+.0f}"
            if q.bid_ask_diff > 0:
                bar_diff_str = f"{Color.RED}{bar_diff_str}{Color.RESET}"
            elif q.bid_ask_diff < 0:
                bar_diff_str = f"{Color.GREEN}{bar_diff_str}{Color.RESET}"
        else:
            bar_diff_str = f"{Color.DIM}--{Color.RESET}"

        # 换手率
        if q.turnover_rate is not None:
            tr_str = f"{q.turnover_rate:.2f}%"
            if q.turnover_rate >= 10:
                tr_str = f"{Color.YELLOW}{tr_str}{Color.RESET}"
        else:
            tr_str = f"{Color.DIM}--{Color.RESET}"

        # 均价（黄线）：现价与均价对比着色
        if q.avg_price is not None and q.avg_price > 0:
            avg_str = f"{q.avg_price:.3f}"
            if q.price and q.price > q.avg_price * 1.01:
                avg_str = f"{Color.RED}{avg_str}{Color.RESET}"  # 现价高于均价=偏强
            elif q.price and q.price < q.avg_price * 0.99:
                avg_str = f"{Color.GREEN}{avg_str}{Color.RESET}"  # 现价低于均价=偏弱
        else:
            avg_str = f"{Color.DIM}--{Color.RESET}"

        line = (
            f"{q.code:>8} {q.name:<12} {price:>8} {avg_str:>8} {cp:>8} "
            f"{flow_str:>10} {total_str:>10} {sig_str:<14} "
            f"{vr_str:>6} {tr_str:>8} {bar_str:>7} {bar_diff_str:>7} {amp_str:>7}"
        )
        print(f"  {line}")


def print_flagged_fundflow(quotes: list[Quote], flagged_codes: set[str],
                           prev_fund_flow: Optional[dict] = None) -> None:
    """打印标记持仓（show_flow=1）的当天资金流 5 档明细，独立成表。

    每档以「数值(增量)」呈现：括号内为该档较上次快照的增量，仅当数据源
    （东财/妙想）一致时才可比，否则显示 --。另附量比、换手率。

    Args:
        quotes: 行情列表
        flagged_codes: 标记持仓的代码集合
        prev_fund_flow: 上次快照 {code: {main, super_large, large, medium, small, source}}，
            用于算增量；源（东财/妙想）口径不一致时不跨源比较。
    """
    if not flagged_codes:
        return

    flagged = [q for q in quotes if q.code in flagged_codes]
    if not flagged:
        return

    prev_fund_flow = prev_fund_flow or {}

    print(f"\n{Color.BOLD}{Color.CYAN}═══ 重点持仓资金流（5 档 · 括号内=较上次增量 · 🔺/🔻=主力转向） ═══{Color.RESET}")
    header = (
        f"{'代码':>8} {'名称':<12} {'来源':>5} "
        f"{'主力净流入(增量)':<18} {'超大单(增量)':<18} {'大单(增量)':<18} "
        f"{'中单(增量)':<18} {'小单(增量)':<18} "
        f"{'量比':>6} {'换手率':>8}"
    )
    print(f"{Color.DIM}{header}{Color.RESET}")
    print(f"{Color.DIM}{'-' * 134}{Color.RESET}")

    def _plain(v: Optional[float]) -> str:
        """非 None 时返回无 ANSI 的紧凑金额（None 用占位符）。"""
        if v is None:
            return "  ---  "
        return _format_compact_flow(v)

    def _tier(v: Optional[float], d: Optional[float]) -> str:
        """单档「数值(增量)」单元格：先按纯文本定宽，再上色，保证列对齐。"""
        v_text = _plain(v).rjust(8)
        d_text = ("--" if d is None else ("0" if d == 0 else _format_compact_flow(d))).rjust(8)
        if v is not None and v > 0:
            v_text = f"{Color.RED}{v_text}{Color.RESET}"
        elif v is not None and v < 0:
            v_text = f"{Color.GREEN}{v_text}{Color.RESET}"
        if d is not None and d > 0:
            d_text = f"{Color.RED}{d_text}{Color.RESET}"
        elif d is not None and d < 0:
            d_text = f"{Color.GREEN}{d_text}{Color.RESET}"
        return f"{v_text}({d_text})"

    for q in flagged:
        ff = q.fund_flow
        if ff is None or not ff.is_valid:
            print(f"  {q.code:>8} {q.name:<12} {Color.DIM}暂无资金流数据{Color.RESET}")
            continue

        # 来源：先定宽再上色（妙想黄色标注），避免 ANSI 干扰列对齐
        src = f"{ff.source_label:>5}"
        if ff.source == "miaoxiang":
            src = f"{Color.YELLOW}{src}{Color.RESET}"

        # 增量：与上次快照比，仅当数据源一致时才可比（每档独立算）
        prev = prev_fund_flow.get(q.code)
        rev_tag = ""
        if prev is not None and prev.get("source") == ff.source:
            def _d(cur: Optional[float], pv: Optional[float]) -> Optional[float]:
                return (cur - pv) if (cur is not None and pv is not None) else None
            d_main = _d(ff.main_net, prev.get("main"))
            # 主力净流入符号反转 = 资金转向：需有足够量级过滤零轴附近抖动
            prev_main = prev.get("main")
            if prev_main is not None and ff.main_net is not None and prev_main * ff.main_net < 0:
                pct = abs(ff.main_net) / q.amount * 100 if q.amount and q.amount > 0 else 0.0
                if abs(ff.main_net) >= 1e7 or pct >= 1.0:
                    if ff.main_net > 0:
                        rev_tag = f"  {Color.BOLD}{Color.RED}🔺 主力转流入{Color.RESET}"
                    else:
                        rev_tag = f"  {Color.BOLD}{Color.GREEN}🔻 主力转流出{Color.RESET}"
            d_super = _d(ff.super_large_net, prev.get("super_large"))
            d_large = _d(ff.large_net, prev.get("large"))
            d_medium = _d(ff.medium_net, prev.get("medium"))
            d_small = _d(ff.small_net, prev.get("small"))
        else:
            d_main = d_super = d_large = d_medium = d_small = None

        # 量比（腾讯源，与主行情表同口径）
        if q.volume_ratio is not None:
            vr_str = f"{q.volume_ratio:.2f}".rjust(6)
            if q.volume_ratio >= 1.5:
                vr_str = f"{Color.RED}{vr_str}{Color.RESET}"
            elif q.volume_ratio <= 0.5:
                vr_str = f"{Color.GREEN}{vr_str}{Color.RESET}"
        else:
            vr_str = f"{Color.DIM}  --  {Color.RESET}"

        # 换手率
        if q.turnover_rate is not None:
            tr_str = f"{q.turnover_rate:.2f}%".rjust(8)
            if q.turnover_rate >= 10:
                tr_str = f"{Color.YELLOW}{tr_str}{Color.RESET}"
        else:
            tr_str = f"{Color.DIM}  --  {Color.RESET}"

        line = (
            f"{q.code:>8} {q.name:<12} {src} "
            f"{_tier(ff.main_net, d_main)} "
            f"{_tier(ff.super_large_net, d_super)} "
            f"{_tier(ff.large_net, d_large)} "
            f"{_tier(ff.medium_net, d_medium)} "
            f"{_tier(ff.small_net, d_small)} "
            f"{vr_str} {tr_str}"
        )
        print(f"  {line}{rev_tag}")
    print()


def print_sentiment(stats: AnalysisStats) -> None:
    """打印市场情绪和资金流向"""
    s = stats.sentiment
    if not s:
        return

    score = s.score
    mood_color = Color.RED if score >= 60 else (Color.GREEN if score <= 30 else Color.YELLOW)
    print(f"\n{Color.CYAN}🌡️ 市场情绪:{Color.RESET}   {mood_color}{s.label}{Color.RESET}  (评分{score})  {s.detail}")

    # 动态阈值
    if stats.dynamic_enabled:
        t = stats.thresholds
        bt = stats.base_thresholds
        up_adj = t.get("涨幅预警", 0) - bt.get("涨幅预警", 4)
        down_adj = t.get("跌幅预警", 0) - bt.get("跌幅预警", -3)
        up_str = f"{t['涨幅预警']:+.1f}%({up_adj:+.1f})" if abs(up_adj) > 0.01 else f"{bt['涨幅预警']:+.1f}%"
        down_str = f"{t['跌幅预警']:+.1f}%({down_adj:+.1f})" if abs(down_adj) > 0.01 else f"{bt['跌幅预警']:+.1f}%"
        print(f"{Color.DIM}⚙️ 动态阈值: 涨幅预警 {up_str} | 跌幅预警 {down_str}{Color.RESET}")

    # 全市场广度
    if stats.market_breadth and stats.market_breadth.is_valid:
        b = stats.market_breadth
        breadth_label = b.breadth_label
        b_color = Color.RED if breadth_label in ("普涨", "偏多") else (
            Color.GREEN if breadth_label == "普跌" else Color.YELLOW)
        emotion = b.limit_emotion
        # 成交额显示
        amount_str = f"{b.total_amount:.0f}亿" if b.total_amount >= 10000 else f"{b.total_amount:.0f}亿"
        if b.total_amount >= 12000:
            amount_str = f"{Color.RED}{amount_str}{Color.RESET}"  # 放量
        elif b.total_amount < 6000:
            amount_str = f"{Color.GREEN}{amount_str}{Color.RESET}"  # 缩量
        print(f"{Color.CYAN}🏛️ 全市场:{Color.RESET}   "
              f"{b_color}{breadth_label}{Color.RESET} | "
              f"{Color.RED}涨{b.up_count}{Color.RESET}/"
              f"{Color.GREEN}跌{b.down_count}{Color.RESET}/"
              f"平{b.flat_count} | "
              f"涨停 {Color.RED}{b.limit_up}{Color.RESET} | "
              f"跌停 {Color.GREEN}{b.limit_down}{Color.RESET} | "
              f"成交 {amount_str} | "
              f"{b.index_name} {Color.CYAN}{b.index_change_pct:+.2f}%{Color.RESET} | "
              f"情绪: {emotion}")

    # 涨跌分布（自选标的）
    print(f"{Color.CYAN}📊 自选分布:{Color.RESET}   "
          f"{Color.RED}涨{stats.up}{Color.RESET} | "
          f"{Color.GREEN}跌{stats.down}{Color.RESET} | "
          f"平{stats.flat} | 共{stats.total}只")
    if stats.alert_count > 0:
        print(f"{Color.YELLOW}🔔 异动提醒: {stats.alert_count} 条{Color.RESET}")
    else:
        print(f"{Color.DIM}✅ 暂无异常{Color.RESET}")


def print_alerts(alerts: list[Alert]) -> None:
    """打印异动详情"""
    if not alerts:
        return
    print(f"\n{Color.BOLD}{Color.YELLOW}═══ 异动提醒详情 ═══{Color.RESET}")
    for a in alerts:
        msg = " | ".join(a.messages)
        if a.priority:
            # 高优先级资金流提醒：按方向高亮。转流入=红（做多），转流出=绿（做空），
            # 其余背离类=黄，统一加粗并置顶，避免「转流出」被红色误读成利好。
            if a.reversal_dir == "in":
                color, tag = Color.RED, "🔥 资金流转向·转流入"
            elif a.reversal_dir == "out":
                color, tag = Color.GREEN, "🔥 资金流转向·转流出"
            elif any("自日内高点回落" in m for m in a.messages):
                color, tag = Color.GREEN, "📉 资金动能衰竭"
            elif any("自日内低点回流" in m for m in a.messages):
                color, tag = Color.RED, "📈 资金动能回流"
            elif any("出货" in m for m in a.messages):
                color, tag = Color.GREEN, "⚡ 拉升出货"
            elif any("吸筹" in m for m in a.messages):
                color, tag = Color.RED, "⚡ 打压吸筹"
            else:
                color, tag = Color.YELLOW, "⚡ 资金流异动"
            print(
                f"  {Color.BOLD}{color}{tag}{Color.RESET}  "
                f"{Color.BOLD}{color}{a.name}({a.code}){Color.RESET}  →  "
                f"{Color.BOLD}{color}{msg}{Color.RESET}"
            )
        else:
            print(f"  {Color.BOLD}{a.name}({a.code}){Color.RESET}  →  {msg}")
    print()


def print_key_levels(tech_summaries: dict, quotes: list[Quote]) -> None:
    """打印关键支撑/压力位

    Args:
        tech_summaries: 技术摘要字典
        quotes: 行情列表
    """
    if not tech_summaries:
        print(f"\n{Color.BOLD}{Color.CYAN}═══ 关键价位 ═══{Color.RESET}")
        print(f"  {Color.DIM}暂无关键位数据{Color.RESET}")
        print()
        return

    quote_map = {q.code: q for q in quotes}
    has_data = False

    print(f"\n{Color.BOLD}{Color.CYAN}═══ 关键价位 ═══{Color.RESET}")
    for code, tech in tech_summaries.items():
        quote = quote_map.get(code)
        if not quote or quote.price is None:
            continue

        parts = [f"{Color.BOLD}{quote.name}({code}){Color.RESET}"]
        current = quote.price

        # 枢轴点（日内最重要）
        if tech.pivot_supports and tech.pivot_resistances:
            p_str = f"枢轴:S1={tech.pivot_supports[0]:.3f} "
            if len(tech.pivot_supports) > 1:
                p_str += f"S2={tech.pivot_supports[1]:.3f} "
            p_str += f"P={(tech.pivot_supports[0] + tech.pivot_resistances[0])/2:.3f} "
            p_str += f"R1={tech.pivot_resistances[0]:.3f}"
            if len(tech.pivot_resistances) > 1:
                p_str += f" R2={tech.pivot_resistances[1]:.3f}"
            parts.append(p_str)

        # 主支撑/压力位
        if tech.support and tech.resistance:
            parts.append(f"| 支撑:{tech.support:.3f} 压力:{tech.resistance:.3f}")

            # 标注当前价格位置
            if current <= tech.support * 1.01:
                parts.append(f"{Color.GREEN}←跌破支撑{Color.RESET}")
            elif current >= tech.resistance * 0.99:
                parts.append(f"{Color.RED}←突破压力{Color.RESET}")

        # 均线排列状态
        if tech.ma_alignment and tech.ma_alignment != "数据不足":
            ma_color = Color.GREEN if tech.ma_alignment in ("多头排列", "多头回调") else (
                Color.RED if tech.ma_alignment in ("空头排列", "空头反弹") else Color.YELLOW)
            parts.append(f"均线:{ma_color}{tech.ma_alignment}{Color.RESET}")

        if len(parts) > 1:
            print(f"  {' | '.join(parts)}")
            has_data = True

    if not has_data:
        print(f"  {Color.DIM}暂无关键位数据{Color.RESET}")
    print()


def print_llm_result(result: str | None) -> None:
    """打印AI研判结果"""
    if not result:
        return
    print(f"\n{Color.BOLD}{Color.CYAN}🤖 AI研判:{Color.RESET}")
    for line in result.strip().split("\n"):
        print(f"  {line}")
    print()


def print_tail(interval: int = 15) -> None:
    """打印尾部信息"""
    next_time = (datetime.now() + timedelta(minutes=interval)).strftime("%H:%M")
    print(f"{Color.DIM}⏰ 下次扫描: {next_time}  |  按 Ctrl+C 停止{Color.RESET}")
    print(f"{Color.DIM}{'=' * 70}{Color.RESET}\n")


# ============================================================
# Markdown 简报
# ============================================================

def save_brief(
    quotes: list[Quote],
    alerts: list[Alert],
    stats: AnalysisStats,
    brief_dir: Path,
    llm_config: dict | None = None,
) -> Path:
    """生成 Markdown 格式盯盘简报"""
    now = datetime.now()
    filename = f"monitoring_brief_{now.strftime('%Y-%m-%d_%H%M')}.md"
    filepath = brief_dir / filename

    s = stats.sentiment
    t = stats.thresholds

    with open(str(filepath), "w", encoding="utf-8") as f:
        f.write(f"# 📈 Monitoring Brief  {now.strftime('%Y-%m-%d %H:%M')}\n\n")

        # 市场情绪
        f.write("## 🌡️ 市场情绪\n\n")
        f.write(f"- **情绪评分**: {s.score}/100 — {s.label}\n")
        f.write(f"- **市场描述**: {s.detail}\n")
        if stats.dynamic_enabled:
            bt = stats.base_thresholds
            up_adj = t.get("涨幅预警", 0) - bt.get("涨幅预警", 4)
            down_adj = t.get("跌幅预警", 0) - bt.get("跌幅预警", -3)
            f.write(f"- **⚙️ 动态阈值已启用**\n")
            f.write(f"  - 涨幅预警: {t.get('涨幅预警', '--'):+.1f}%")
            if abs(up_adj) > 0.01:
                f.write(f" (较基准{'上调' if up_adj > 0 else '下调'}{abs(up_adj):.1f}%)")
            f.write("\n")
            f.write(f"  - 跌幅预警: {t.get('跌幅预警', '--'):+.1f}%")
            if abs(down_adj) > 0.01:
                f.write(f" (较基准{'上调' if down_adj > 0 else '下调'}{abs(down_adj):.1f}%)")
            f.write("\n")
        f.write("\n")

        # 全市场广度
        if stats.market_breadth and stats.market_breadth.is_valid:
            b = stats.market_breadth
            f.write("## 🏛️ 全市场广度\n\n")
            f.write(f"- 上涨: {b.up_count} | 下跌: {b.down_count} | 平盘: {b.flat_count} | 共: {b.total_count} 只\n")
            f.write(f"- 涨跌比: {b.up_count}:{b.down_count} — {b.breadth_label}\n")
            f.write(f"- 涨停: {b.limit_up} | 跌停: {b.limit_down} — {b.limit_emotion}\n")
            f.write(f"- 成交额: {b.total_amount:.0f}亿 | 主力净流入: {b.main_net_inflow:+.1f}亿\n")
            f.write(f"- {b.index_name}: {b.index_price:.2f} ({b.index_change_pct:+.2f}%)\n")
            f.write(f"- 更新时间: {b.update_time}\n")
            f.write(f"\n")
            f.write("## 📊 市场概览\n\n")
        else:
            f.write("## 📊 市场概览\n\n")
        f.write(f"- 上涨: {stats.up} | 下跌: {stats.down} | 平盘: {stats.flat} | 共监控: {stats.total} 只\n")
        f.write(f"- 涨跌比: {stats.up}:{stats.down}\n")
        if stats.alert_count > 0:
            f.write(f"- 🔔 异动提醒: {stats.alert_count} 条\n\n")
        else:
            f.write(f"- ✅ 暂无异常\n\n")

        # 异动详情
        if alerts:
            f.write("## 🔔 异动提醒\n\n")
            f.write("| 名称 | 代码 | 异动 |\n")
            f.write("|------|------|------|\n")
            for a in alerts:
                msg = " | ".join(a.messages)
                f.write(f"| {a.name} | {a.code} | {msg} |\n")
            f.write("\n")

        # 全部行情
        f.write("## 📋 全部行情\n\n")
        f.write("| 排名 | 代码 | 名称 | 最新价 | 涨跌幅 | 涨跌额 | 成交量 | 成交额 | 振幅 |\n")
        f.write("|------|------|------|--------|--------|--------|--------|--------|------|\n")

        sorted_q = sorted(quotes, key=lambda x: (x.change_pct or 0), reverse=True)
        for rank, q in enumerate(sorted_q, 1):
            cp = f"{q.change_pct:+.2f}%" if q.change_pct is not None else "--"
            price = f"{q.price:.3f}" if q.price is not None else "--"
            ca = f"{q.change_amt:+.3f}" if q.change_amt is not None else "--"
            vol = format_volume(q.volume)
            amt = format_amount(q.amount)
            amp = f"{q.amplitude:.2f}%" if q.amplitude is not None else "--"
            f.write(f"| {rank} | {q.code} | {q.name} | {price} | {cp} | {ca} | {vol} | {amt} | {amp} |\n")

        f.write(f"\n\n---\n*下次扫描: {datetime.now() + timedelta(minutes=15)}*")

    # AI研判（追加）
    llm = stats.llm_result
    if llm and llm_config and llm_config.get("启用", False):
        with open(str(filepath), "r", encoding="utf-8") as f:
            content = f.read()
        with open(str(filepath), "w", encoding="utf-8") as f:
            f.write(content + f"\n\n## 🤖 AI研判\n\n{llm.strip()}\n")

    return filepath
