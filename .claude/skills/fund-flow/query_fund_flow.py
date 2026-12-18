#!/usr/bin/env python3
"""查询单个标的最近 N 个交易日的主力资金流向（妙想 Miaoxiang）

用法:
    py query_fund_flow.py <代码> [名称] [天数]

参数:
    代码   6 位 A 股 / 场内 ETF 代码（必填）
    名称   股票名称（可选，提升查询精度）
    天数   跟踪天数（可选，默认 1）：1=今天(交易日)或最近1个交易日；N=最近N个交易日

示例:
    py query_fund_flow.py 300432 富临精工        # 今日
    py query_fund_flow.py 300432 富临精工 3      # 最近3个交易日
    py query_fund_flow.py 159801 3               # ETF，最近3个交易日

输出: 顶部「实时行情·量价参考」段（现价/涨跌幅/量比/换手率），
      下方按交易日倒序的资金流表格，单位亿元（+ 净流入 / - 净流出）。
      主力 = 超大单 + 大单；散户 ≈ 小单。
"""
import re
import sys
from datetime import date, datetime
from pathlib import Path

# 强制 UTF-8 输出，避免 Windows 控制台中文乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

# 定位项目根目录（skills/fund-flow 上三级：fund-flow -> skills -> .claude -> 项目根）
_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

from app.config import Config
from app import flow_shape as FS
from app.utils import load_env
from app.miaoxiang import MXClient
from app.helpers import _detect_market
from app.data_fetcher import (
    fetch_fund_flow_detail,
    fetch_fund_flow_intraday_series,
    fetch_quotes,
)
from app.models import WatchItem, Quote
from app.analyzer import detect_split_order_from_nets

# 5 档净流入的关键字段名（妙想返回的精确键名）
_TIERS = [
    ("主力", "主力净流入资金"),
    ("超大单", "超大单净流入资金"),
    ("大单", "大单净流入资金"),
    ("中单", "中单净流入资金"),
    ("小单", "小单净流入资金"),
]

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _parse_amount(value):
    """解析金额字符串 -> 元（float）。健壮处理「万元」「亿元」「万」「亿」及纯数字。

    库里的 MXClient._parse_amount 只认以「万/亿」结尾的串，遇到「万元/亿元」会失败，
    这里在脚本内做健壮版（不改共享库，避免影响其它调用方）。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "").replace("%", "").replace("+", "")
    if not s or s in ("-", "--", "None", "null", "nan"):
        return None
    mult = 1.0
    if "亿" in s:
        mult = 1e8
        s = s.replace("亿", "")
    elif "万" in s:
        mult = 1e4
        s = s.replace("万", "")
    s = s.replace("元", "")
    try:
        return float(s) * mult
    except ValueError:
        return None


def _row_main_net(r):
    """主力净流入：优先取「主力净流入资金」字段，缺省用 超大单+大单 合成。

    妙想 query_structured 返回的逐日表只有 超大单/大单/中单/小单 净流入，
    没有「主力净流入资金」列（该列只在 (区间) 聚合表出现），故需合成。
    """
    main = _parse_amount(r.get("主力净流入资金"))
    if main is not None:
        return main
    sup = _parse_amount(r.get("超大单净流入资金"))
    lrg = _parse_amount(r.get("大单净流入资金"))
    if sup is None and lrg is None:
        return None
    return (sup or 0.0) + (lrg or 0.0)


def _norm_date(s) -> str:
    """日期归一化："2026-08-21(日)" / "2026-08-24 13:07" -> "2026-08-21" """
    m = _DATE_RE.match(str(s or "").strip())
    return m.group(1) if m else ""


def _norm_row(r: dict) -> dict:
    """归一化行 dict 键名：妙想「近N日」聚合列名带「(区间)」前缀（如 (区间)主力净流入资金），
    去掉前缀后与 _TIERS / _row_main_net 的无前缀键名对齐。"""
    out = {}
    for k, v in r.items():
        k = str(k)
        if k.startswith("(") and ")" in k:
            k = k.split(")", 1)[1]
        out[k] = v
    return out


def _fmt_amount(v) -> str:
    """元 -> 亿元字符串（保留符号，2 位小数）"""
    if v is None:
        return "   N/A"
    return f"{v / 1e8:+.2f}"


def _f(x, nd=2) -> str:
    """浮点 -> 定宽字符串（None 显示 --）。"""
    return f"{x:.{nd}f}" if x is not None else "  --"


def _f_pct(x, nd=2) -> str:
    """带符号百分比/净占比 -> 定宽字符串（None 显示 --）。"""
    return f"{x:+.{nd}f}" if x is not None else "   --"


# --- 五档净流入 迷你条形（diverging bar：│ 为零轴，右=流入 / 左=流出，柱长=规模） ---

_BLOCKS = "▏▎▍▌▋▊▉█"  # 1/8 .. 8/8 填充块


def _display_width(s: str) -> int:
    """字符串终端显示宽度（CJK 按 2 列计，用于对齐中文标签）。"""
    return sum(2 if ord(c) > 0x2E7F else 1 for c in s)


def _pad_display(s: str, width: int) -> str:
    """按终端显示宽度补齐到 width 列。"""
    return s + " " * max(0, width - _display_width(s))


def _bar_fill(n: float, max_len: int) -> str:
    """把 n（块数，可含小数）渲染成向右延伸的 █ 块串，长度 ≤ max_len。"""
    n = max(0.0, min(float(n), float(max_len)))
    full = int(n)
    s = "█" * full
    k = round((n - full) * 8)
    if k >= 1 and full < max_len:
        s += _BLOCKS[k - 1]
    return s


def _diverging_bar(v, scale: float, half: int = 12) -> str:
    """单个净流入 v(元) -> 定宽 diverging bar：零轴│在 half 列，正值向右、负值向左。"""
    if v is None or scale <= 0 or abs(v) < scale * 1e-6:
        return " " * half + "│" + " " * half
    n = abs(v) / scale * half
    if v < 0:
        return _bar_fill(n, half).rjust(half) + "│" + " " * half
    return " " * half + "│" + _bar_fill(n, half).ljust(half)


def _print_tier_bars(rows, today_str: str) -> None:
    """五档表下方打印 diverging 迷你条形（│零轴、右流入/左流出、全表同比）。

    rows: [(日期, row_dict)]，row_dict 键名与妙想结构化结果对齐。
    任一档均无数据时静默跳过。
    """
    entries, scale = [], 0.0
    for d, r in rows:
        vals = []
        for label, key in _TIERS:
            v = _parse_amount(r.get(key))
            if v is not None:
                scale = max(scale, abs(v))
            vals.append((label, v))
        entries.append((d, vals))
    if scale <= 0:
        return
    print()
    print("五档净流入 迷你条形（│=零轴 · →净流入 ←净流出 · 柱长=规模 · 全表同比）")
    for d, vals in entries:
        tag = " (今日·实时)" if d == today_str else ""
        print(f"  {d}{tag}")
        for label, v in vals:
            bar = _diverging_bar(v, scale)
            print(f"    {_pad_display(label, 6)} {_fmt_amount(v):>6}  {bar}")


# 场内基金（ETF/LOF）号段，与 app/hithink.py 一致
_ETF_PREFIXES = ("51", "56", "58", "15", "16", "18")


def _volume_price_label(q: Quote) -> str:
    """量价配合标签：量比 + 涨跌幅 -> 放量上涨 / 缩量下跌 等（换手率佐证活跃度）。

    量比 = 当日每分钟均量 / 近 5 日每分钟均量：≥1.5 明显放量，<0.8 缩量，0.8~1.5 平量。
    """
    if q is None:
        return ""
    vr = q.volume_ratio
    if vr is not None:
        vol = "放量" if vr >= 1.5 else ("缩量" if vr < 0.8 else "平量")
    else:
        vol = "量比N/A"
    chg = q.change_pct
    if chg is None:
        d = ""
    elif chg >= 0.5:
        d = "上涨"
    elif chg <= -0.5:
        d = "下跌"
    else:
        d = "横盘"
    return f"{vol}{d}" if d else vol


def _print_quote(code: str, name: str) -> Quote | None:
    """实时行情（现价/涨跌幅/量比/换手率），供量价配合判断，不依赖 MX_APIKEY。

    新浪主源 + 腾讯量比/换手率兜底；失败时静默跳过（不影响资金流主流程）。
    """
    market = _detect_market(code)
    is_etf = code.startswith(_ETF_PREFIXES)
    item = WatchItem(name=name, code=code, market=market, type="ETF" if is_etf else "个股")
    try:
        quotes = fetch_quotes([item])
    except Exception:
        quotes = []
    q = quotes[0] if quotes else None
    if q is None:
        return None
    print("=" * 72)
    print(f"【实时行情 · 量价参考】{q.code} {q.name}")
    print("=" * 72)
    print(f"  现价 {_f(q.price, 3)}  涨跌幅 {_f(q.change_pct, 2)}%  "
          f"量比 {_f(q.volume_ratio, 2)}  换手率 {_f(q.turnover_rate, 2)}%")
    print(f"  量价配合: {_volume_price_label(q)}（换手率口径：{'ETF·T+0' if is_etf else '个股'}）")
    return q


def _today_row_from_eastmoney(code: str):
    """当日实时资金流兜底（妙想实时通道失效时使用）

    先走东财 fflow（分钟级/日线），全失败时自动退回新浪实时五档（source=sina_rt）。
    返回 (日期, row dict, 来源说明) 或 None。row dict 键名与妙想结构化结果对齐。
    仅在能取到「当日」实时数据时返回（内部已做日期校验），非交易日返回 None。
    """
    try:
        flow = fetch_fund_flow_detail(code, _detect_market(code))
        if flow is None:
            return None
        if flow.main_net is None and flow.super_large_net is None:
            return None
        row = {
            "主力净流入资金": flow.main_net,
            "超大单净流入资金": flow.super_large_net,
            "大单净流入资金": flow.large_net,
            "中单净流入资金": flow.medium_net,
            "小单净流入资金": flow.small_net,
        }
        label = "东方财富兜底"
        if flow.source == "sina_rt":
            label = "新浪实时五档兜底(口径≠东财)"
        elif flow.source == "miaoxiang":
            label = "妙想兜底"
        return date.today().strftime("%Y-%m-%d"), row, label
    except Exception:
        return None


def _read_intraday_series(code: str, source: str | None = None) -> list[dict]:
    """读盯盘落库的当日日内资金流时序（data/fund_flow_intraday.duckdb）。

    盯盘时 BackgroundDataCache 会把当日 5 档资金流写入 duckdb（东财可用时整段
    1 分钟序列；被封禁时妙想/新浪实时单点快照，回补脚本还会写腾讯分笔重算）。
    同一天可能存在多个来源，默认按 pick_day_source（去重分钟数最多 → 优先级）
    只取一个来源，避免不同口径混成一条线；给定 source 时只取该来源（用于把
    妙想落库分时快照单独取出来做补充对照）。
    返回按时间升序的快照列表；无 duckdb（系统 python3）/ 无数据 / 非当日 → []。
    """
    db_path = _ROOT / "data" / "fund_flow_intraday.duckdb"
    if not db_path.exists():
        return []
    try:
        import duckdb
    except ImportError:
        return []
    chosen = source
    if chosen is None:
        try:
            from app.intraday_store import pick_day_source
            preferred = None
            try:
                from app.flow_source_router import get_flow_router
                preferred = get_flow_router().preferred_series_source(date.today())
            except Exception:
                preferred = None
            chosen = pick_day_source(code, date.today(), db_path=db_path,
                                     preferred_source=preferred)
        except Exception:
            chosen = None
    try:
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            try:
                cols = {r[0] for r in con.execute("DESCRIBE fund_flow_intraday").fetchall()}
            except Exception:
                cols = set()
            base = (
                "SELECT ts, main_net, super_large_net, large_net, medium_net, small_net, source, "
                "price, pre_close, change_pct, amount, turnover_rate, volume_ratio, "
                "main_pct, super_large_pct, large_pct, medium_pct, small_pct, "
                "bid_volume, ask_volume, bid_ask_ratio, bid_ask_diff "
                "FROM fund_flow_intraday WHERE code = ? "
            )
            if chosen and "source" in cols:
                rows = con.execute(
                    base + "AND COALESCE(source, 'eastmoney') = ? ORDER BY ts ASC",
                    [code, chosen],
                ).fetchall()
            else:
                rows = con.execute(base + "ORDER BY ts ASC", [code]).fetchall()
        finally:
            con.close()
    except Exception:
        return []
    today = date.today().strftime("%Y-%m-%d")
    out = []
    for r in rows:
        if not str(r[0]).startswith(today):
            continue
        out.append({
            "ts": r[0],
            "min1": getattr(r[0], "second", 0) == 0,  # 整分钟点 = 1 分钟回补行（盯盘快照带随机秒）
            "main_net": r[1],
            "super_large_net": r[2],
            "large_net": r[3],
            "medium_net": r[4],
            "small_net": r[5],
            "source": r[6],
            "price": r[7],
            "pre_close": r[8],
            "change_pct": r[9],
            "amount": r[10],
            "turnover_rate": r[11],
            "volume_ratio": r[12],
            "main_pct": r[13],
            "super_large_pct": r[14],
            "large_pct": r[15],
            "medium_pct": r[16],
            "small_pct": r[17],
            "bid_volume": r[18],
            "ask_volume": r[19],
            "bid_ask_ratio": r[20],
            "bid_ask_diff": r[21],
        })
    return out


def _fetch_price_min1(code: str) -> tuple[dict, float | None]:
    """腾讯当日 1 分钟分时：返回 ({分钟datetime: {"price": 价, "amount": 累计成交额}}, 昨收)。

    免费、无需 key，不受东财 push2 IP 封禁影响；用于给资金流时序补价格（量价同轴
    对比），并用累计成交额自算「主力净占比 = 净流入 / 成交额」。
    仅支持 6 位 A 股/场内 ETF，失败返回 ({}, None)。
    """
    if len(code) != 6:
        return {}, None
    prefix = "sh" if _detect_market(code) == "SH" else "sz"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={prefix}{code}"
    try:
        import requests
        resp = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
        node = (resp.json().get("data") or {}).get(f"{prefix}{code}") or {}
        lines = ((node.get("data") or {}).get("data")) or []
        qt = (node.get("qt") or {}).get(f"{prefix}{code}") or []
        pre_close = float(qt[4]) if len(qt) > 4 and qt[4] else None
        today = date.today().strftime("%Y-%m-%d")
        out: dict = {}
        for line in lines:
            parts = str(line).split()
            if len(parts) < 2:
                continue
            try:
                ts = datetime.strptime(today + parts[0], "%Y-%m-%d%H%M")
                out[ts] = {
                    "price": float(parts[1]),
                    "amount": float(parts[3]) if len(parts) > 3 else None,
                }
            except ValueError:
                continue
        return out, pre_close
    except Exception:
        return {}, None


def _minute_key(ts):
    """把时间戳归一到整分钟，用于东财序列与本地落库快照按分钟对齐。"""
    return ts.replace(second=0, microsecond=0) if hasattr(ts, "replace") else ts


def _enrich_local_rows(rows: list[dict], prices: dict, pre_close) -> list[dict]:
    """给本地落库快照补价格/涨跌幅，并按「净流入/累计成交额」重算主力净占比。"""
    for r in rows:
        key = _minute_key(r["ts"]) if r.get("ts") is not None else None
        px = prices.get(key) or {}
        if r.get("price") is None and px.get("price") is not None:
            r["price"] = px["price"]
        if r.get("amount") is None and px.get("amount") is not None:
            r["amount"] = px["amount"]
        if r.get("change_pct") is None and r.get("price") and pre_close:
            r["change_pct"] = (r["price"] / pre_close - 1) * 100
        # 净占比统一用「净流入/累计成交额」重算：落库快照里的东财 f57 对 ETF 会给出离谱值。
        # 兼容老快照：amount 曾按腾讯「万元」口径落库（现已改为元），直接重算会放大 1e4
        # 倍（曾显示 -32396%），用「净占比绝对值不可能 >100%」判断并校正单位，仍异常则置空。
        if r.get("main_net") is not None and r.get("amount"):
            amount = r["amount"]
            pct = r["main_net"] / amount * 100
            if abs(pct) > 100:
                fixed = r["main_net"] / (amount * 1e4) * 100
                if abs(fixed) <= 100:
                    amount, pct = amount * 1e4, fixed
            r["amount"] = amount
            r["main_pct"] = pct if abs(pct) <= 100 else None
    return rows


def _attach_miaoxiang_supplement(code: str, rows: list[dict], meta: dict, prices: dict,
                                 pre_close) -> list[dict]:
    """主序列未覆盖妙想口径时，把当日妙想落库分时快照也取出来做补充对照。

    东财被封/无序列时，主序列往往回退到新浪实时/腾讯分笔（去重分钟数更多），
    妙想落库的 15~30 分钟一档五档快照会因条数少而落选并被静默丢弃——但它才是
    妙想口径的主力/超大单/大单序列，必须一并展示（单独列示、不并入主曲线）。

    注意：妙想锚点只采 holdings.csv 里 show_flow=1 的标的落库，**不是所有标的
    当日都有 miaoxiang 行**。没有就静默跳过（不生成补充段、不提示、不报错）。
    """
    primary_srcs = {r.get("source") or "eastmoney" for r in rows}
    if meta.get("live") or "miaoxiang" in primary_srcs:
        return rows
    mx_rows = _enrich_local_rows(_read_intraday_series(code, source="miaoxiang"),
                                 prices, pre_close)
    if mx_rows:
        meta["miaoxiang_rows"] = mx_rows
    return rows


def _intraday_rows(code: str) -> tuple[list[dict], dict]:
    """当日资金流时序：优先东财 1 分钟回补（完整分钟级），失败回退盯盘落库快照。

    盯盘落库约 15 分钟才一档（东财封禁时更稀），东财 fflow 的 klt=1 序列一次即可
    拿回开盘至今每一分钟的累计 5 档净流入，故以它为主、duckdb 快照为兜底。
    价格统一用腾讯 1 分钟分时补齐（与资金流源无关）。

    东财序列可能被截断（封禁边缘只回一部分分钟），本地落库也可能有东财尚未回的行，
    故两条路径都与本地落库按分钟合并：同分钟以东财实时值为准，落库只补它缺的分钟。

    Returns:
        (rows, meta)：meta = {"live": 本次是否真拉到东财序列, "live_last": 东财序列末点,
                             "local_last": 本地落库末点, "merged_local": 是否并入落库独有的分钟}
    """
    prices, pre_close = _fetch_price_min1(code)
    _demoted = False
    try:
        from app.flow_source_router import get_flow_router
        _demoted = get_flow_router().is_eastmoney_demoted()
    except Exception:
        _demoted = False
    series = None
    if not _demoted:
        try:
            series = fetch_fund_flow_intraday_series(code, _detect_market(code))
        except Exception:
            series = None

    local_rows = _read_intraday_series(code)
    meta = {
        "live": bool(series),
        "live_last": series[-1]["ts"] if series else None,
        "local_last": local_rows[-1]["ts"] if local_rows else None,
        "merged_local": False,
    }

    if series:
        rows = []
        for r in series:
            px = prices.get(r["ts"]) or {}
            price = px.get("price")
            amount = px.get("amount")  # 累计成交额（元）

            def _pct(net, amt=amount):
                """净占比 = 该档净流入 / 累计成交额（与东财 f57-f61 同一定义）。"""
                return net / amt * 100 if net is not None and amt else None

            rows.append({
                "ts": r["ts"],
                "main_net": r.get("main"),
                "super_large_net": r.get("super_large"),
                "large_net": r.get("large"),
                "medium_net": r.get("medium"),
                "small_net": r.get("small"),
                "source": "eastmoney",
                "price": price,
                "pre_close": pre_close,
                "change_pct": ((price / pre_close - 1) * 100
                               if price is not None and pre_close else None),
                "amount": amount,
                "turnover_rate": None,
                "volume_ratio": None,
                "main_pct": r.get("main_pct") if r.get("main_pct") is not None else _pct(r.get("main")),
                "super_large_pct": (r.get("super_large_pct")
                                    if r.get("super_large_pct") is not None
                                    else _pct(r.get("super_large"))),
                "large_pct": r.get("large_pct") if r.get("large_pct") is not None else _pct(r.get("large")),
                "medium_pct": (r.get("medium_pct")
                               if r.get("medium_pct") is not None
                               else _pct(r.get("medium"))),
                "small_pct": r.get("small_pct") if r.get("small_pct") is not None else _pct(r.get("small")),
                "bid_volume": None,
                "ask_volume": None,
                "bid_ask_ratio": None,
                "bid_ask_diff": None,
                "min1": True,
            })
        # 若本地另有一个「明显更完整」的异构来源序列（如腾讯分笔回补了全天），
        # 比本次东财实时序列长得多（东财封禁边缘只回了几分钟），则直接展示该来源。
        if local_rows:
            local_src = local_rows[0].get("source") or "eastmoney"
            if (local_src not in ("eastmoney", "miaoxiang")
                    and len(local_rows) > len(rows) + 20
                    and len(local_rows) > len(rows) * 1.5):
                meta["alt_source"] = local_src
                meta["live"] = False
                out = _enrich_local_rows(local_rows, prices, pre_close)
                return _attach_miaoxiang_supplement(code, out, meta, prices, pre_close), meta
        # 按分钟合并本地落库：东财实时值覆盖同分钟落库值，落库只补东财没有的分钟。
        # 只并入东财口径（东财/妙想）的本地行，不同口径不拼进东财实时序列。
        local_rows = _enrich_local_rows(
            [r for r in local_rows
             if (r.get("source") or "eastmoney") in ("eastmoney", "miaoxiang")],
            prices, pre_close,
        )
        if local_rows:
            merged = {}
            for r in local_rows:  # 升序写入，同一分钟内保留最新快照
                merged[_minute_key(r["ts"])] = r
            for r in rows:
                slot = merged.get(_minute_key(r["ts"]))
                if slot is not None:  # 东财序列不带量比/换手，用落库快照的字段补上
                    for f in ("price", "change_pct", "amount", "turnover_rate", "volume_ratio"):
                        if r.get(f) is None and slot.get(f) is not None:
                            r[f] = slot[f]
                merged[_minute_key(r["ts"])] = r
            if len(merged) > len(rows):
                meta["merged_local"] = True
                rows = [merged[k] for k in sorted(merged)]

        try:  # 顺手把分钟级序列回补落库（只补缺失分钟），历史/复盘也能复用
            from app.intraday_store import write_series
            write_series(code, "", series)
        except Exception:
            pass
        return rows, meta

    # 东财不可用：回退盯盘落库快照（单一来源），并用腾讯分钟价补价格/涨跌幅/净占比
    if local_rows:
        _src = local_rows[0].get("source") or "eastmoney"
        if _src not in ("eastmoney", "miaoxiang"):
            meta["alt_source"] = _src
    out = _enrich_local_rows(local_rows, prices, pre_close)
    return _attach_miaoxiang_supplement(code, out, meta, prices, pre_close), meta


# --- 终端 braille 折线（把当日时序画成 Unicode 盲文字符曲线，直接在 CMD 内显示） ---

# braille 点阵：每个字符 2×4 个点，(x_sub, y_sub) -> 位掩码（x_sub∈{0,1}, y_sub∈{0..3}）
_BRAILLE_BITS = {
    (0, 0): 0x01, (0, 1): 0x02, (0, 2): 0x04, (0, 3): 0x40,
    (1, 0): 0x08, (1, 1): 0x10, (1, 2): 0x20, (1, 3): 0x80,
}
_CURVE_DOT_HEIGHT = 12   # 纵向点分辨率（12 点 = 3 行 braille 字符，曲线更舒展）
_CURVE_WIDTH = 56        # 横向 braille 字符列数（每列 2 个采样点 = 112 个横轴位置）


def _ts_epoch(ts) -> float:
    """duckdb TIMESTAMP(datetime) -> epoch 秒；其他类型尽量转 float。"""
    return ts.timestamp() if hasattr(ts, "timestamp") else float(ts)


def _interp_value(pts, t):
    """pts 已按时间升序的 (t_epoch, value) 列表；返回 t 处的线性插值。"""
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for i in range(1, len(pts)):
        if pts[i][0] >= t:
            ta, va = pts[i - 1]
            tb, vb = pts[i]
            return va + (vb - va) * (t - ta) / (tb - ta) if tb != ta else vb
    return pts[-1][1]


def _render_braille_curve(rows, field="main_net", height=_CURVE_DOT_HEIGHT, width=_CURVE_WIDTH,
                          force_zero=True):
    """把单一时序渲染成 braille 折线。

    rows: 含 ts(时间) 与 field(元) 的 dict 列表；按时间连续、对横轴逐点线性插值连线。
    force_zero: True 时纵轴强制覆盖 0（净流入/净流出分界可见）；False 时按实际 min/max
        留 5% 余量（价格等恒正序列用，避免被 0 压成一条近乎水平的线）。
    返回 (lines, hi, lo, t0, t1)：lines 为字符串列表（每条一行）、hi/lo 为 y 上下界(元)，
    t0/t1 为起止 epoch 秒；数据不足 2 点返回 None。
    """
    pts = []
    for r in rows:
        v = r.get(field)
        ts = r.get("ts")
        if v is None or ts is None:
            continue
        pts.append((_ts_epoch(ts), v))
    if len(pts) < 2:
        return None
    pts.sort()
    t0, t1 = pts[0][0], pts[-1][0]
    lo, hi = min(v for _, v in pts), max(v for _, v in pts)
    # 净流入/净流出分界（0）可见；价格等恒正序列不强制覆盖 0，保留纵向分辨率
    if force_zero:
        lo = min(lo, 0.0)
        hi = max(hi, 0.0)
    if hi - lo < 1e-9:
        hi = lo + 1.0
    span = hi - lo
    lo -= span * 0.05
    hi += span * 0.05
    span = hi - lo

    n_char_rows = (height + 3) // 4
    grid = [[0] * width for _ in range(n_char_rows)]
    n_sub = width * 2
    for i in range(n_sub):
        t = t0 + (t1 - t0) * (i / (n_sub - 1)) if n_sub > 1 else t0
        v = _interp_value(pts, t)
        frac = (hi - v) / span                      # v=hi -> 0(顶)，v=lo -> 1(底)
        y = max(0, min(height - 1, round(frac * (height - 1))))
        x_char, x_sub = divmod(i, 2)
        grid[y // 4][x_char] |= _BRAILLE_BITS[(x_sub, y % 4)]

    lines = ["".join(chr(0x2800 + bits) for bits in row) for row in grid]
    return lines, hi, lo, t0, t1


def _print_intraday_curve(rows, live: bool = True) -> None:
    """打印当日主力净流入 braille 折线（rows 已读回；数据不足/无数据静默跳过）。"""
    # 双源口径可能不一致，取快照较多的一方画，避免主力线无端跳变
    by_src = {}
    for r in rows:
        by_src.setdefault(r.get("source") or "eastmoney", []).append(r)
    if not by_src:
        return
    src_rows = max(by_src.values(), key=len)
    res = _render_braille_curve(src_rows)
    if res is None:
        return
    lines, hi, lo, t0, t1 = res
    src_set = {r.get("source") or "eastmoney" for r in src_rows}
    if src_set == {"tencent_tick"}:
        src_name = "腾讯分笔重算"
    elif src_set == {"sina_rt"}:
        src_name = "新浪实时快照"
    elif src_set == {"miaoxiang"}:
        src_name = "妙想"
    elif any(r.get("min1") for r in src_rows):
        # 本次没拉到东财时，整分钟行只可能是历史回补的落库数据，必须与「实时」区分开
        src_name = "东财1分钟" if live else "东财1分钟·落库"
    else:
        src_name = "东财" if "eastmoney" in src_set else "妙想"
    top = f"{hi / 1e8:+.2f}亿"
    bot = f"{lo / 1e8:+.2f}亿"
    lw = max(len(top), len(bot))
    t0s = datetime.fromtimestamp(t0).strftime("%H:%M")
    t1s = datetime.fromtimestamp(t1).strftime("%H:%M")

    print(f"  主力净流入 当日日内走势（{src_name}源，{len(src_rows)} 个快照）  单位:亿元")
    if len(by_src) > 1:
        print(f"  ⚠️ 本日混用多个资金流渠道（{'/'.join(sorted(by_src))}），曲线仅取快照较多的一方")
    print(f"  {top:>{lw}} ┤{lines[0]}")
    for ln in lines[1:-1]:
        print(f"  {'':>{lw}} │{ln}")
    print(f"  {bot:>{lw}} ┤{lines[-1]}")
    axis = f"{t0s}" + "─" * max(1, len(lines[0]) - len(t0s) - len(t1s)) + f"{t1s}"
    print(f"  {'':>{lw}}  {axis}")
    print("  （正值=净流入 · 负值=净流出）")
    print()


def _print_price_curve(rows) -> None:
    """打印当日价格 braille 折线（与主力净流入同轴对齐，便于看量价同向/背离）。

    价格来自腾讯行情、单一来源，故不按 flow source 切分，直接用全部快照。
    数据不足 2 点（老快照无价格列）时静默跳过。
    """
    res = _render_braille_curve(rows, field="price", force_zero=False)
    if res is None:
        return
    lines, hi, lo, t0, t1 = res
    top = f"{hi:.3f}"
    bot = f"{lo:.3f}"
    lw = max(len(top), len(bot))
    t0s = datetime.fromtimestamp(t0).strftime("%H:%M")
    t1s = datetime.fromtimestamp(t1).strftime("%H:%M")

    print("  价格 当日日内走势  单位:元")
    print(f"  {top:>{lw}} ┤{lines[0]}")
    for ln in lines[1:-1]:
        print(f"  {'':>{lw}} │{ln}")
    print(f"  {bot:>{lw}} ┤{lines[-1]}")
    axis = f"{t0s}" + "─" * max(1, len(lines[0]) - len(t0s) - len(t1s)) + f"{t1s}"
    print(f"  {'':>{lw}}  {axis}")
    print()


def _is_trading_now() -> bool:
    """是否处于 A 股连续竞价时段（仅用于判断数据是否「落后于盘中」，不含节假日）。"""
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 30) <= hm <= (11 * 60 + 30) or 13 * 60 <= hm <= 15 * 60


def _print_intraday_series(code: str) -> None:
    """打印当日日内时序（东财 1 分钟优先，回退盯盘落库；无数据则静默跳过）。

    标题按「本次数据实际来源」标注：真拉到东财序列才写「实时」，否则写「本地兜底」
    并提示数据止于几点，避免封禁窗口里把旧落库数据误读成实时。
    """
    rows, meta = _intraday_rows(code)
    if not rows:
        return
    sources = {r["source"] for r in rows}
    last_ts = rows[-1]["ts"]
    last_hhmm = last_ts.strftime("%H:%M") if hasattr(last_ts, "strftime") else str(last_ts)[11:16]
    print("=" * 72)
    alt_src = meta.get("alt_source")
    if alt_src:
        alt_label = {"tencent_tick": "腾讯分笔重算", "sina_rt": "新浪实时快照"}.get(alt_src, alt_src)
        print(f"【当日日内时序 · {alt_label}（替代源）】{code}  共 {len(rows)} 个分钟点 · 数据止于 {last_hhmm}")
        print("  ⚠️ 东财 fflow 被封/无序列，当前展示本地落库的替代源；其口径与东财逐笔不同"
              "（仅看走势/转向/峰谷，数值不可与东财横比）")
    elif meta["live"]:
        print(f"【当日日内时序 · 东财1分钟实时】{code}  共 {len(rows)} 个分钟点 · 数据至 {last_hhmm}")
        if meta.get("merged_local"):
            print("  （东财序列较短，已用本地落库补齐全天；来源列非「东财·1分」的行来自落库快照）")
    else:
        print(f"【当日日内时序 · 本地落库兜底】{code}  共 {len(rows)} 个快照 · 数据止于 {last_hhmm}")
        print("  ⚠️ 本次未取到东财实时序列（push2/fflow 封禁或无数据），图表为落库数据、可能非最新；"
              "实时主力请以下方当日资金流表为准")
    print("=" * 72)
    if len(sources) > 1:
        _names = "/".join(sorted(str(s or "eastmoney") for s in sources))
        print(f"  ⚠️ 本日快照混用多个渠道（{_names}），主力口径可能不一致，趋势仅参考")
    if meta["live"] and _is_trading_now() and isinstance(last_ts, datetime):
        lag_min = int((datetime.now() - last_ts).total_seconds() // 60)
        if lag_min > 10:
            print(f"  ⚠️ 东财返回的序列止于 {last_hhmm}（落后 {lag_min} 分钟），"
                  "疑似封禁边缘只回了部分分钟，请对照下方实时资金流表")
    _print_intraday_curve(rows, live=meta["live"])
    _print_price_curve(rows)
    # 分时资金路径摘要（上午/下午分段、峰值回吐、低点回补、近30分钟、翻向、五档结构）
    try:
        shape = FS.compute_shape(rows, session=FS.guess_session(last_ts)
                                 if isinstance(last_ts, datetime) else "intraday")
        shape_txt = FS.format_shape(shape)
    except Exception:
        shape_txt = ""
    if shape_txt:
        print(f"  分时资金路径: {shape_txt}")
        print()
    _print_rows_table(rows)
    # 妙想落库分时快照补充（主序列非妙想口径时，单独列示，不并入主曲线）
    mx_rows = meta.get("miaoxiang_rows")
    if mx_rows:
        _print_miaoxiang_supplement(code, mx_rows)


def _print_rows_table(rows, sample: bool = True) -> None:
    """打印当日分时快照表（>60 行按 5 分钟抽样；来源列按实际渠道标注）。"""
    table_rows = rows
    if sample and len(rows) > 60:
        table_rows = [r for i, r in enumerate(rows) if i % 5 == 0 or i == len(rows) - 1]
        print(f"  （下方表格按 5 分钟抽样；曲线为全量 {len(rows)} 个分钟点）")
    print("  时间      价格     涨跌幅%  主力     超大单   大单     中单     小单     主力占比%  量比    换手%   来源")
    for r in table_rows:
        ts = r["ts"]
        hhmm = ts.strftime("%H:%M") if hasattr(ts, "strftime") else str(ts)[11:16]
        _src = r.get("source") or "eastmoney"
        if _src == "tencent_tick":
            src = "腾讯分笔"
        elif _src == "sina_rt":
            src = "新浪实时"
        elif _src == "miaoxiang":
            src = "妙想"
        elif r.get("min1"):
            src = "东财·1分"
        else:
            src = "东财"
        cells = [
            _f(r["price"], 3),
            _f_pct(r["change_pct"]),
            _fmt_amount(r["main_net"]),
            _fmt_amount(r["super_large_net"]),
            _fmt_amount(r["large_net"]),
            _fmt_amount(r["medium_net"]),
            _fmt_amount(r["small_net"]),
            _f_pct(r["main_pct"]),
            _f(r["volume_ratio"], 2),
            _f(r["turnover_rate"], 2),
        ]
        print(f"  {hhmm:<8}  " + "  ".join(cells) + f"   {src}")
    print()


def _print_miaoxiang_supplement(code: str, rows: list[dict]) -> None:
    """打印妙想落库分时快照（补充对照）：braille 主力曲线 + 快照表。

    主序列可能是东财封禁后的新浪实时/腾讯分笔替代源，口径与妙想不同，
    故单独成段，提醒不可直接横比。
    """
    last_ts = rows[-1]["ts"]
    last_hhmm = last_ts.strftime("%H:%M") if hasattr(last_ts, "strftime") else str(last_ts)[11:16]
    print("=" * 72)
    print(f"【妙想分时落库（补充对照）】{code}  共 {len(rows)} 个快照 · 数据止于 {last_hhmm}")
    print("  ⚠️ 妙想五档口径与上方主序列（替代源）不同，单列展示、不并入主曲线；"
          "数值以妙想口径为准，勿与上方直接横比")
    print("=" * 72)
    _print_intraday_curve(rows, live=False)
    _print_rows_table(rows)


def _parse_args(argv):
    """解析命令行参数，返回 (code, name, days)"""
    code = argv[1].strip()
    name, days = "", 1
    for a in argv[2:]:
        a = a.strip()
        if a.isdigit():
            days = max(1, min(int(a), 30))  # 天数限 1..30，防止请求过宽
        elif a:
            name = a
    return code, name, days


def main():
    if len(sys.argv) < 2:
        print("用法: py query_fund_flow.py <代码> [名称] [天数]")
        print("  天数: 1=今天/最近1个交易日(默认)，N=最近N个交易日")
        return 2

    code, name, days = _parse_args(sys.argv)

    load_env(_ROOT)
    # 量比 / 换手率（不依赖 MX_APIKEY，失败静默跳过，不影响资金流主流程）
    _print_quote(code, name)
    # 当日日内时序（盯盘落库的 duckdb，无数据/无 duckdb 时静默跳过，不依赖妙想）
    _print_intraday_series(code)

    config = Config(_ROOT / "watchlist_config.json")
    api_keys = config.mx_apikeys
    if not api_keys:
        print("❌ 未配置 MX_APIKEY（请在 .env 中设置 MX_APIKEY / MX_APIKEY_2）")
        return 1

    mx = MXClient(api_keys)

    # 妙想「近N日」是自然日；要拿 N 个交易日，需按 1.5x + 3 多请求覆盖周末
    window = max(3, int(days * 1.5) + 3)
    query = (
        f"{code} {name} 近{window}日 资金流向 "
        f"主力净流入 超大单净流入 大单净流入 中单净流入 小单净流入"
    ).strip()

    rows, seen = [], set()
    for t in mx.query_structured(query):
        for r in t.get("rows") or []:
            r = _norm_row(r)
            d = _norm_date(r.get("日期"))
            main = _row_main_net(r)
            if not d or main is None or d in seen:
                continue
            seen.add(d)
            if "主力净流入资金" not in r:
                r["主力净流入资金"] = main
            rows.append((d, r))

    if not rows:
        # 回退：结构化无数据时，单日兜底 + 自然语言原始结果
        detail = mx.stock_fund_flow(code, name)
        if detail is not None:
            print(f"{code} {name or ''} 今日资金流向（单位：亿元，+净流入 / -净流出）".replace("  ", " ").strip())
            print(f"  主力净流入:     {_fmt_amount(detail.main_net)}")
            print(f"    超大单净流入: {_fmt_amount(detail.super_large_net)}")
            print(f"    大单净流入:   {_fmt_amount(detail.large_net)}")
            print(f"  中单净流入:     {_fmt_amount(detail.medium_net)}")
            print(f"  小单净流入:     {_fmt_amount(detail.small_net)}")
            return 0
        # 回退 2：东财实时通道（妙想结构化 + 单日接口均无数据时的兜底；东财被封时退新浪实时五档）
        em_row = _today_row_from_eastmoney(code)
        if em_row is not None:
            d, r, src_label = em_row
            print(f"{code} {name} 主力资金流向 · 今日/最近1个交易日（{src_label}，单位：亿元，+净流入 / -净流出）".replace("  ", " ").strip())
            print("  日期          主力     超大单   大单     中单     小单")
            tag = " (今日·实时)" if d == date.today().strftime("%Y-%m-%d") else ""
            cells = [_fmt_amount(_parse_amount(r.get(key))) for _, key in _TIERS]
            print(f"  {d}{tag:<9}  " + "  ".join(cells))
            return 0
        print("⚠️ 未查到资金流向数据（非交易时间 / 无数据 / 代码无效）\n")
        print(mx.query_as_text(query) or "❌ 无返回")
        return 0

    # 交易日倒序（最新在前），截取前 N 个
    rows.sort(key=lambda x: x[0], reverse=True)
    rows = rows[:days]

    today_str = date.today().strftime("%Y-%m-%d")

    # 妙想实时通道失效检测：今日（交易日）数据缺失时，用东财实时兜底补今日（东财被封退新浪实时五档）
    if days >= 1 and (not rows or rows[0][0] < today_str):
        em_row = _today_row_from_eastmoney(code)
        if em_row is not None:
            d, r, src_label = em_row
            if src_label != "东方财富兜底":
                print(f"  ⚠️ 今日实时行来自{src_label}（与妙想/东财逐笔口径不同，数值不可直接横比）")
            rows = [(d, r)] + [r_row for r_row in rows if r_row[0] < today_str]
            rows = rows[:days]

    label = f"最近{days}个交易日" if days > 1 else "今日/最近1个交易日"
    print(f"{code} {name} 主力资金流向 · {label}（单位：亿元，+净流入 / -净流出）".replace("  ", " ").strip())
    print("  日期          主力     超大单   大单     中单     小单")
    for d, r in rows:
        tag = " (今日·实时)" if d == today_str else ""
        cells = [_fmt_amount(_parse_amount(r.get(key))) for _, key in _TIERS]
        print(f"  {d}{tag:<9}  " + "  ".join(cells))

    # 五档净流入 迷你条形（diverging bar，全表同比，直观对比各档/各日的流入流出方向与规模）
    _print_tier_bars(rows, today_str)

    # 拆单检测（纯净额版，最新交易日）：小单单边活跃 + 大单/超大单近乎沉默 = 疑似拆单
    _, latest_r = rows[0]
    split_signal = detect_split_order_from_nets(
        _parse_amount(latest_r.get("小单净流入资金")),
        _parse_amount(latest_r.get("大单净流入资金")),
        _parse_amount(latest_r.get("超大单净流入资金")),
        None,
    )
    if split_signal:
        print(f"  {split_signal}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
