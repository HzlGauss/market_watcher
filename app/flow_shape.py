"""当日 1 分钟资金流序列 → 路径特征（供 closing/midday recap、intraday-signal、
fund-flow、etf-holdings、local_query 等复用）。

把「首→末两个数字」升级为可判读的路径特征：
  上午/下午分段净变化、峰值及回吐比例、低点及回补比例、尾盘 14:30 后净变化、
  近 30 分钟净变化、翻向零轴次数（含首次翻向时点）、超大单 vs 大单结构、
  价流同步（需 change_pct）。

数据直接读 `data/fund_flow_intraday.duckdb`（东财 1 分钟回补或盯盘落库），
与 `closing-recap` 原实现同口径：
  - 只取五档完整快照（剔除东财收盘后残缺行：大单/中单/小单 N/A、主力失真/翻符号）；
  - 按分钟去重（同分钟保留 ts 更晚的完整快照）；
  - 覆盖不足时标「不完整」且 `reliable=False`，调用方应只作参考、不参与方向判定。
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_DB = _ROOT / "data" / "fund_flow_intraday.duckdb"

# session -> (覆盖截止分钟阈值 hm, 最少点数)
_SESSION_GATE = {
    "close": (14 * 60 + 30, 60),   # 收盘复盘：覆盖到 14:30 之后、≥60 点
    "noon": (11 * 60 + 15, 60),    # 午间复盘：覆盖到 11:15 之后、≥60 点
    "intraday": (0, 20),           # 盘中实时：≥20 点即可用（仍标「盘中覆盖」）
}
_COVERAGE_LABEL = {"close": "尾盘覆盖", "noon": "上午覆盖", "intraday": "盘中覆盖"}

# 指数代码 → 代理 ETF（本地分钟资金流只覆盖盯盘池内的个股/ETF，指数本身无分时资金流）
INDEX_FLOW_PROXY = {
    "399006": "159949",  # 创业板指 → 创业板50ETF
    "000852": "510500",  # 中证1000 → 500ETF（近似代理）
    "000688": "588090",  # 科创50 → 科创50ETF
    "000016": "510050",  # 上证50 → 上证50ETF
}


def _num(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def normalize_series(series) -> list[dict]:
    """统一成 [{ts, main, super_large, large, medium, small, change_pct}]（ts 升序、按分钟去重）。

    接受两种输入行格式：
      - 落库格式：main_net / super_large_net / large_net / medium_net / small_net
      - 远端格式：main / super_large / large / medium / small（东财 fflow 1 分钟）
    """
    by_min: dict = {}
    for r in series or []:
        if not isinstance(r, dict):
            continue
        ts = r.get("ts")
        if ts is None:
            continue
        main = _num(r.get("main") if r.get("main") is not None else r.get("main_net"))
        if main is None:
            continue
        key = ts.replace(second=0, microsecond=0) if hasattr(ts, "replace") else ts
        by_min[key] = {
            "ts": ts,
            "main": main,
            "super_large": _num(r.get("super_large") if r.get("super_large") is not None
                                else r.get("super_large_net")),
            "large": _num(r.get("large") if r.get("large") is not None
                          else r.get("large_net")),
            "medium": _num(r.get("medium") if r.get("medium") is not None
                           else r.get("medium_net")),
            "small": _num(r.get("small") if r.get("small") is not None
                          else r.get("small_net")),
            "change_pct": _num(r.get("change_pct")),
        }
    return [by_min[k] for k in sorted(by_min)]


def read_series(code: str, day=None, db_path=None) -> list[dict]:
    """读本地 fund_flow_intraday.duckdb 当日 1 分钟资金流（仅五档完整快照，按分钟去重）。

    与 _local_flow_last 同口径剔除收盘后残缺快照；返回 normalize_series 的格式。
    同一天可能因东财封禁同时存在多个来源（东财 1 分钟 / 腾讯分笔重算 / 新浪实时快照），
    这里按「去重分钟数最多、再来源优先级」只取一个来源，**不把不同口径拼成一条线**。
    无 duckdb / 无数据 / 查询失败返回 []。
    """
    path = Path(db_path) if db_path else _DB
    day = day or date.today()
    try:
        import duckdb
    except Exception:
        return []
    chosen = None
    try:
        from app.flow_source_router import get_flow_router
        from app.intraday_store import pick_day_source
        preferred = None
        try:
            preferred = get_flow_router().preferred_series_source(day)
        except Exception:
            preferred = None
        chosen = pick_day_source(code, day, db_path=path, preferred_source=preferred)
    except Exception:
        chosen = None
    try:
        con = duckdb.connect(str(path), read_only=True)
        try:
            try:
                cols = {r[0] for r in con.execute("DESCRIBE fund_flow_intraday").fetchall()}
            except Exception:
                cols = set()
            base = (
                "SELECT ts, main_net, super_large_net, large_net, medium_net, small_net, change_pct "
                "FROM fund_flow_intraday "
                "WHERE code = ? AND CAST(ts AS DATE) = ? AND main_net IS NOT NULL "
                "AND large_net IS NOT NULL AND medium_net IS NOT NULL AND small_net IS NOT NULL "
            )
            if chosen and "source" in cols:
                rows = con.execute(
                    base + "AND COALESCE(source, 'eastmoney') = ? ORDER BY ts",
                    [code, day, chosen],
                ).fetchall()
            else:
                rows = con.execute(base + "ORDER BY ts", [code, day]).fetchall()
        finally:
            con.close()
    except Exception:
        return []
    cols = ("ts", "main", "super_large", "large", "medium", "small", "change_pct")
    pts = normalize_series([dict(zip(cols, r)) for r in rows])
    src = (chosen or "eastmoney").strip().lower()
    if src not in ("eastmoney", "miaoxiang"):
        # 3 秒快照口径（新浪实时/腾讯分笔）五档结构失真（小单/中单≈0、超大/大单拆分不同）：
        # 关闭五档结构字段，只保留主力累计方向的路径特征（峰值回吐/翻向/尾盘等）
        for p in pts:
            p["super_large"] = None
            p["large"] = None
            p["medium"] = None
            p["small"] = None
    return pts


def read_shape_for(code: str, day=None, session: str = "intraday") -> dict:
    """读某个代码（指数自动用代理 ETF 回退）的当日资金路径；无数据返回 {}。"""
    candidates = [INDEX_FLOW_PROXY[code], code] if code in INDEX_FLOW_PROXY else [code]
    for c in candidates:
        series = read_series(c, day)
        if series:
            return compute_shape(series, session=session)
    return {}


def guess_session(last_ts, now=None) -> str:
    """按最后一点时间 + 当前时刻，推断用 close / noon / intraday 哪套覆盖口径。"""
    if not hasattr(last_ts, "hour"):
        return "intraday"
    now = now or datetime.now()
    lhm = last_ts.hour * 60 + last_ts.minute
    nhm = now.hour * 60 + now.minute
    if nhm >= 15 * 60:
        return "close"  # 收盘后：一律按收盘口径校验，未覆盖到尾盘标「不完整」
    if 11 * 60 + 15 <= lhm <= 11 * 60 + 35 and 11 * 60 + 30 <= nhm < 13 * 60:
        return "noon"
    return "intraday"


def compute_shape(series, session: str = "close") -> dict:
    """把当日 1 分钟累计资金流序列提炼成「资金路径」特征（纯函数，便于测试）。

    返回 dict；空/点数不足返回 {}。字段：
      n / first_ts / last_ts / first_main / last_main —— 覆盖范围与首末
      session / coverage / reliable —— 口径、覆盖标签、是否足够可信
      peak / peak_ts / peak_giveback —— 最高点；从最高点到收盘回吐比例（peak>0 才有）
      trough / trough_ts / trough_recovery —— 最低点；从最低点到收盘回补比例（trough<0 才有）
      am_delta / pm_delta —— 上午（开盘→11:30）/ 下午（11:30→收盘）净变化
      tail_delta —— 尾盘（14:30→最后一点）净变化（仅最后一点在 14:30 之后）
      last30_delta —— 近 30 分钟（最后一点 vs 30 分钟前最近点）净变化
      turns / first_turn —— 累计值穿越零轴次数 / 首次翻向 (ts, 方向)
      super_large / large / small / super_small_tag —— 收盘五档结构
      up_flow / down_flow / price_flow_tag —— 价涨/价跌分钟的净流变化（须 change_pct）
    """
    pts = normalize_series(series)
    if len(pts) < 2:
        return {}
    n = len(pts)
    first, last = pts[0], pts[-1]
    f_main, l_main = first["main"], last["main"]
    f_ts, l_ts = first["ts"], last["ts"]

    def hm(ts):
        return ts.hour * 60 + ts.minute

    peak_pt = max(pts, key=lambda p: p["main"])
    trough_pt = min(pts, key=lambda p: p["main"])
    peak, peak_ts = peak_pt["main"], peak_pt["ts"]
    trough, trough_ts = trough_pt["main"], trough_pt["ts"]
    giveback = (peak - l_main) / peak if peak > 0 else None
    recovery = (l_main - trough) / abs(trough) if trough < 0 else None

    # 上午/下午：以 11:30 前最后一点为分界
    am_ref = None
    for p in pts:
        if hm(p["ts"]) <= 11 * 60 + 30:
            am_ref = p
    am_delta = pm_delta = None
    if am_ref is not None:
        if hm(f_ts) <= 11 * 60 + 30:
            am_delta = am_ref["main"] - f_main
        if hm(l_ts) > 11 * 60 + 30:
            pm_delta = l_main - am_ref["main"]
    elif hm(f_ts) > 11 * 60 + 30:  # 仅下午有数据
        pm_delta = l_main - f_main

    # 尾盘 14:30 → 最后一点
    tail_ref = None
    for p in pts:
        if hm(p["ts"]) <= 14 * 60 + 30:
            tail_ref = p
    tail_delta = None
    if tail_ref is not None and hm(l_ts) > 14 * 60 + 30:
        tail_delta = l_main - tail_ref["main"]

    # 近 30 分钟（通用窗口：午间即 11:00→11:30，盘中即最后 30 分钟）
    last30_ref = None
    for p in reversed(pts):
        if (l_ts - p["ts"]).total_seconds() >= 1800:
            last30_ref = p
            break
    last30_delta = l_main - last30_ref["main"] if last30_ref is not None else None

    # 累计主力穿越零轴次数 + 首次翻向时点
    turns = 0
    first_turn = None
    prev_s = 1 if f_main > 0 else (-1 if f_main < 0 else 0)
    for p in pts[1:]:
        v = p["main"]
        s = 1 if v > 0 else (-1 if v < 0 else 0)
        if s == 0:
            continue
        if prev_s != 0 and s != prev_s:
            turns += 1
            if first_turn is None:
                first_turn = (p["ts"], "流入→流出" if prev_s > 0 else "流出→流入")
        prev_s = s

    sup, lrg = last.get("super_large"), last.get("large")
    sup_tag = ""
    if sup is not None and lrg is not None:
        if sup > 0 > lrg:
            sup_tag = "超大单买·大单卖"
        elif sup < 0 < lrg:
            sup_tag = "超大单卖·大单买"

    # 价流同步：须 change_pct 样本够（盯盘快照带价，东财 1 分钟回补不带价）
    up_flow = down_flow = None
    price_tag = ""
    up_cnt = down_cnt = 0
    valid = [p for p in pts if p.get("change_pct") is not None]
    if len(valid) >= 30:
        up_flow = down_flow = 0.0
        for prev, cur in zip(valid, valid[1:]):
            dm = cur["main"] - prev["main"]
            dc = cur["change_pct"] - prev["change_pct"]
            if dc > 0:
                up_flow += dm
                up_cnt += 1
            elif dc < 0:
                down_flow += dm
                down_cnt += 1
        if up_cnt >= 5 and up_flow < 0:
            price_tag = "拉升时主力净卖(派发)"
        elif down_cnt >= 5 and down_flow > 0:
            price_tag = "下跌时主力净买(吸筹)"
        elif up_cnt >= 5 and down_cnt >= 5:
            price_tag = "价流同步"

    gate_hm, min_n = _SESSION_GATE.get(session, _SESSION_GATE["close"])
    reliable = n >= min_n and hm(l_ts) >= gate_hm
    coverage = _COVERAGE_LABEL.get(session, "尾盘覆盖") if reliable else "不完整"

    return {
        "n": n,
        "first_ts": f_ts, "last_ts": l_ts,
        "first_main": f_main, "last_main": l_main,
        "session": session,
        "coverage": coverage,
        "reliable": reliable,
        "peak": peak, "peak_ts": peak_ts, "peak_giveback": giveback,
        "trough": trough, "trough_ts": trough_ts, "trough_recovery": recovery,
        "am_delta": am_delta, "pm_delta": pm_delta,
        "tail_delta": tail_delta, "last30_delta": last30_delta,
        "turns": turns, "first_turn": first_turn,
        "super_large": sup, "large": lrg, "small": last.get("small"),
        "super_small_tag": sup_tag,
        "up_flow": up_flow, "down_flow": down_flow,
        "price_flow_tag": price_tag,
    }


def classify_shape_signal(shape: dict, today_main=None):
    """由资金路径特征给出方向信号，返回 (direction, reason) 或 None。

    仅当 `shape["reliable"]` 为真时生效。规则（对应收盘复盘 _classify_intent 的 ②）：
      - 冲高派发 → 偏空：峰值占主导（peak ≥ |trough|）、回吐 ≥60%、尾盘/近30分钟仍流出
      - 尾盘翻正 → 偏多：谷值占主导（|trough| > peak）、收盘翻正、尾盘/近30分钟流入
      - 尾盘回流未翻正 → 中性：谷值占主导、回补 ≥50%、尾盘流入、全天仍净流出
    尾盘流向优先用 `tail_delta`（14:30 后），缺省用 `last30_delta`（午间/盘中）。
    """
    if not shape or not shape.get("reliable"):
        return None
    peak, trough = shape.get("peak"), shape.get("trough")
    last_main = shape.get("last_main")
    tail = shape.get("tail_delta")
    if tail is None:
        tail = shape.get("last30_delta")
    tail = tail or 0
    tail_word = "尾盘" if shape.get("tail_delta") is not None else "近30分"
    giveback, recovery = shape.get("peak_giveback"), shape.get("trough_recovery")
    if (peak is not None and peak > 0
            and (trough is None or abs(trough) <= peak)
            and giveback is not None and giveback >= 0.6 and tail < 0):
        return "偏空", f"分时冲高派发(峰值回吐{giveback:.0%}·{tail_word}仍流出)"
    if (trough is not None and trough < 0
            and (peak is None or abs(trough) > abs(peak))
            and last_main is not None and last_main > 0
            and tail > 0 and recovery is not None):
        tag = "分时尾盘翻正·资金回流" if tail_word == "尾盘" else "分时翻正·资金回流"
        return "偏多", f"{tag}(低点回补{recovery:.0%})"
    if (trough is not None and trough < 0
            and (peak is None or abs(trough) > abs(peak))
            and recovery is not None and recovery >= 0.5
            and tail > 0 and today_main is not None and today_main < 0):
        return "中性", f"{tail_word}回流(低点回补{recovery:.0%})·未翻正"
    return None


def confirmation_tag(shape: dict, side: str) -> str:
    """给日内顶部/底部信号做资金流确认，返回短标签（无数据返回 ""）。

    side="top"    : 偏空/冲高派发 → ✅确认；峰值回吐或近30分流出 → ⚠️部分；否则 —未确认
    side="bottom" : 偏多/翻正回流 → ✅确认；低点回补或近30分流入 → ⚠️部分；否则 —未确认
    """
    if not shape:
        return ""
    if not shape.get("reliable"):
        return "—数据不足"
    sig = classify_shape_signal(shape, shape.get("last_main"))
    peak, trough = shape.get("peak"), shape.get("trough")
    gb, rc = shape.get("peak_giveback"), shape.get("trough_recovery")
    tail = shape.get("tail_delta")
    if tail is None:
        tail = shape.get("last30_delta") or 0
    if side == "top":
        if sig and sig[0] == "偏空":
            return (f"✅冲高派发(回吐{gb:.0%}·近30分流出)" if gb is not None
                    else "✅冲高派发")
        if peak is not None and peak > 0 and gb is not None and gb >= 0.6 and tail < 0:
            return f"✅冲高派发(回吐{gb:.0%}·近30分流出)"
        if shape.get("last_main") is not None and shape["last_main"] < 0 and tail < 0:
            return "✅资金净流出·近30分流出"
        bits = []
        if peak is not None and peak > 0 and gb is not None and gb >= 0.3:
            bits.append(f"回吐{gb:.0%}")
        if tail < 0:
            bits.append("近30分流出")
        if bits:
            return "⚠️" + "·".join(bits)
        return "—未确认"
    if side == "bottom":
        if sig and sig[0] == "偏多":
            return (f"✅翻正回流(回补{rc:.0%})" if rc is not None
                    else "✅翻正回流")
        if (trough is not None and trough < 0 and shape.get("last_main") is not None
                and shape["last_main"] > 0 and tail > 0):
            return f"✅翻正回流(回补{rc:.0%})" if rc is not None else "✅翻正回流"
        bits = []
        if trough is not None and trough < 0 and rc is not None and rc >= 0.3:
            bits.append(f"回补{rc:.0%}")
        if tail > 0:
            bits.append("近30分流入")
        if bits:
            return "⚠️" + "·".join(bits)
        if sig and sig[0] == "中性":
            return "⚠️" + sig[1].split("(")[0]
        return "—未确认"
    return ""


def _fmt_amt(v):
    if v is None:
        return "  --"
    a = abs(v)
    if a >= 1e8:
        return f"{v / 1e8:+.2f}亿"
    if a >= 1e4:
        return f"{v / 1e4:+.0f}万"
    return f"{v:+.0f}元"


def format_shape(s, compact: bool = False) -> str:
    """分时资金路径渲染成一行中文（供复盘块/脚本打印）。"""
    if not s or not s.get("n"):
        return ""
    coverage = s.get("coverage") or ("尾盘覆盖" if s.get("reliable") else "不完整")
    parts = [f"{s['n']}点 {s['first_ts']:%H:%M}→{s['last_ts']:%H:%M}·{coverage}"]
    am, pm = s.get("am_delta"), s.get("pm_delta")
    if am is not None or pm is not None:
        seg = []
        if am is not None:
            seg.append(f"上午{_fmt_amt(am)}")
        if pm is not None:
            seg.append(f"下午{_fmt_amt(pm)}")
        parts.append(" ".join(seg))
    pk = s.get("peak")
    if pk is not None and pk > 0:
        seg = f"峰值{_fmt_amt(pk)}@{s['peak_ts']:%H:%M}"
        gb = s.get("peak_giveback")
        if gb is not None:
            seg += ("(收盘翻负·全回吐)" if gb >= 1.0
                    else f"(收{_fmt_amt(s['last_main'])} 回吐{gb:.0%})")
        parts.append(seg)
    tr = s.get("trough")
    if tr is not None and tr < 0:
        seg = f"低点{_fmt_amt(tr)}@{s['trough_ts']:%H:%M}"
        rc = s.get("trough_recovery")
        if rc is not None:
            seg += ("(收盘翻正·全回补)" if rc >= 1.0
                    else f"(收{_fmt_amt(s['last_main'])} 回补{rc:.0%})")
        parts.append(seg)
    if s.get("tail_delta") is not None:
        parts.append(f"尾盘14:30后{_fmt_amt(s['tail_delta'])}")
    elif s.get("last30_delta") is not None and (s.get("session") or "close") != "close":
        parts.append(f"近30分钟{_fmt_amt(s['last30_delta'])}")
    if s.get("turns"):
        seg = f"翻向{s['turns']}次"
        ft = s.get("first_turn")
        if ft and len(ft) >= 2:
            try:
                seg += f"(首次{ft[0]:%H:%M}{ft[1]})"
            except Exception:
                pass
        parts.append(seg)
    if s.get("super_small_tag"):
        parts.append(s["super_small_tag"])
    if s.get("price_flow_tag"):
        parts.append(s["price_flow_tag"])
    return " | ".join(parts)


def format_shape_short(s) -> str:
    """分时资金路径的极简标签（供持仓全景表等窄列展示）。"""
    if not s or not s.get("n"):
        return ""
    parts = []
    td = s.get("tail_delta")
    if td is not None:
        parts.append(f"尾盘{_fmt_amt(td)}")
    elif s.get("last30_delta") is not None:
        parts.append(f"近30分{_fmt_amt(s['last30_delta'])}")
    pk = s.get("peak")
    if pk is not None and pk > 0 and s.get("peak_giveback") is not None:
        gb = s["peak_giveback"]
        parts.append("峰翻负" if gb >= 1.0 else f"峰回吐{gb:.0%}")
    tr = s.get("trough")
    if tr is not None and tr < 0 and s.get("trough_recovery") is not None:
        rc = s["trough_recovery"]
        parts.append("谷翻正" if rc >= 1.0 else f"谷回补{rc:.0%}")
    if s.get("turns"):
        parts.append(f"翻{s['turns']}")
    if not s.get("reliable"):
        parts.append("不完整")
    return " ".join(parts)
