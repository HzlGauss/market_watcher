#!/usr/bin/env python3
"""收盘复盘数据包：读 holdings.csv 里 show_flow=1 的标的，逐只拉「今日快照 + 技术面 + 资金流」，
输出紧凑复盘块，供 AI 生成短期操作结论并写入 memory（见 SKILL.md）。

轻量版：不拉基本面/估值分位/研报/筹码（那些留给 stock-analysis 单只深挖），
聚焦收盘复盘真正需要的三件事——今日涨跌、趋势阶段、主力资金方向。
个股走「主力=超大单+大单」口径；ETF 走「主力净流入 + 净申赎」申赎口径（本地官方份额优先，妙想估算值兜底）。
收盘后会自动补拉每只标的当日最后一根 5 分钟 K（15:00 收盘竞价），保证「分时量价」含收盘那根。

用法:
    py .claude/skills/closing-recap/recap_holdings.py
"""
import csv
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

# 强制 UTF-8 输出，避免 Windows 控制台中文乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

# 定位项目根目录（skills/closing-recap 上三级：closing-recap -> skills -> .claude -> 项目根）
_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

from app.config import Config
from app.utils import load_env
from app.miaoxiang import MXClient
from app.models import Quote
from app.helpers import _detect_market
from app import technical as T
from app.t0_monitor import analyze_intraday_volume

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


# ---------------------------------------------------------------- 解析工具

def _num(value):
    """从带后缀的字符串（"89.66元"/"-3.716%"/"608万股"）中提取首个数字。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"-?\d+\.?\d*", str(value))
    return float(m.group()) if m else None


def _parse_amount(value):
    """金额字符串 -> 元（健壮处理「万元」「亿元」「万」「亿」及纯数字）。"""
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
        mult, s = 1e8, s.replace("亿", "")
    elif "万" in s:
        mult, s = 1e4, s.replace("万", "")
    s = s.replace("元", "")
    try:
        return float(s) * mult
    except ValueError:
        return None


def _row_main_net(r):
    """主力净流入：优先「主力净流入资金」字段，缺省用 超大单+大单 合成。"""
    main = _parse_amount(r.get("主力净流入资金"))
    if main is not None:
        return main
    sup = _parse_amount(r.get("超大单净流入资金"))
    lrg = _parse_amount(r.get("大单净流入资金"))
    if sup is None and lrg is None:
        return None
    return (sup or 0.0) + (lrg or 0.0)


def _norm_date(s):
    """日期归一化："2026-08-21(日)" / "2026-08-24 13:07" -> "2026-08-21" """
    m = _DATE_RE.search(str(s or ""))
    return m.group(1) if m else ""


def _fmt_amt(v):
    """金额自适应格式化（亿/万/元），None -> --。"""
    if v is None:
        return "  --"
    a = abs(v)
    if a >= 1e8:
        return f"{v / 1e8:+.2f}亿"
    if a >= 1e4:
        return f"{v / 1e4:+.0f}万"
    return f"{v:+.0f}元"


def _fmt_price(v):
    """价格 -> 两位小数字符串（None -> --）。"""
    return f"{v:.2f}" if v is not None else "  --"


def _fmt_shares(v):
    """基金份额变化（份）自适应格式化（亿份/万份），None -> --。"""
    if v is None:
        return "  --"
    a = abs(v)
    if a >= 1e8:
        return f"{v / 1e8:+.2f}亿份"
    if a >= 1e4:
        return f"{v / 1e4:+.0f}万份"
    return f"{v:+.0f}份"


def print_intraday_alerts(codes, *, title="今日盘中信号提醒", until=None, max_items=25):
    """打印当日盘中信号日志（资金流转向/峰谷折返/量价背离/加减仓）。

    这些提醒原本只在盯盘控制台滚动打印、很快被冲掉；现在从
    state/intraday_alerts.jsonl 回读，纳入午间/收盘复盘。
    """
    try:
        from app.alert_journal import load_day
        rows = load_day(date.today().isoformat(), codes=set(codes or []), until=until)
    except Exception as e:
        print(f"\n【{title}】读取失败：{e}\n")
        return

    print("=" * 60)
    print(f"【{title}】")
    print("=" * 60)
    if not rows:
        print("  本时段暂无资金流转向/峰谷折返/量价背离/加减仓记录")
        print()
        return

    by_cat: dict[str, int] = {}
    bull = bear = 0
    for r in rows:
        by_cat[r.get("category", "其他")] = by_cat.get(r.get("category", "其他"), 0) + 1
        if r.get("direction") == "bull":
            bull += 1
        elif r.get("direction") == "bear":
            bear += 1
    print(f"  共 {len(rows)} 条 · " + " · ".join(f"{k} {v}" for k, v in sorted(by_cat.items()))
          + f" · 偏多 {bull} / 偏空 {bear}")
    print("  " + "-" * 56)
    for r in rows[:max_items]:
        arrow = "▲" if r.get("direction") == "bull" else ("▼" if r.get("direction") == "bear" else "·")
        print(f"  {r.get('time', '')} {r.get('code', '')} {r.get('name', '')}"
              f" [{r.get('category', '')}] {arrow} {r.get('message', '')}")
    if len(rows) > max_items:
        print(f"  …另有 {len(rows) - max_items} 条（用 intraday-alerts skill 查全量）")
    print()


def _is_etf(code):
    """按代码前缀识别场内 ETF/LOF（沪 51/56/58、深 15/16/18）。"""
    c = (code or "").strip()
    return len(c) == 6 and c.startswith(("51", "56", "58", "15", "16", "18"))


def _board_desc(code):
    """按代码前缀识别板块。"""
    c = (code or "").strip()
    if c.startswith(("688", "689")):
        return "科创板"
    if c.startswith("60"):
        return "沪市主板"
    if c.startswith(("300", "301", "302")):
        return "创业板"
    if c.startswith("00"):
        return "深市主板"
    if c.startswith(("43", "82", "83", "87", "88", "92")):
        return "北交所"
    return "其他"


def _first_val(tables, *keys):
    """从 query_structured 返回的多张表里，找首个列名含 keys 之一的非空数值。"""
    for t in tables:
        cols = t.get("columns") or []
        rows = t.get("rows") or []
        for col in cols:
            if any(k in col for k in keys):
                for r in rows:
                    v = _num(r.get(col))
                    if v is not None:
                        return v
    return None


# ---------------------------------------------------------------- 取数

def load_holdings(path):
    """读 holdings.csv，返回 show_flow=1 的标的列表（name/code/amount/cost）。"""
    items = []
    try:
        with open(path, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if str(row.get("show_flow", "0")).strip() != "1":
                    continue
                code = (row.get("code") or "").strip()
                if not code:
                    continue
                items.append({
                    "name": (row.get("name") or "").strip(),
                    "code": code,
                    "amount": (row.get("amount") or "").strip(),
                    "cost": (row.get("cost") or "").strip(),
                })
    except FileNotFoundError:
        print(f"⚠️ 未找到 {path}")
    return items


def _local_close_drift(code):
    """本地收盘快照：state/close_drift_latest.json（close-drift skill 收盘后落库）。
    仅当 trade_date 是今天才采用（否则是把上一交易日收盘当今日）。
    返回 (收盘价 c1500, 收盘涨跌幅 day_pct%)，未命中返回 (None, None)。"""
    p = _ROOT / "state" / "close_drift_latest.json"
    if not p.exists():
        return None, None
    try:
        import json
        data = json.loads(p.read_text(encoding="utf-8"))
        if str(data.get("trade_date") or "") != date.today().strftime("%Y-%m-%d"):
            return None, None
        row = (data.get("rows") or {}).get(code)
        if not row:
            return None, None
        return row.get("c1500"), row.get("day_pct")
    except Exception:
        return None, None


def _local_flow_source_tag(src) -> str:
    """本地落库来源 → 展示标签（东财口径标「本地」，异口径明确标出，避免误当东财数值）。"""
    s = str(src or "eastmoney").lower()
    if s == "sina_rt":
        return "本地·新浪实时"
    if s == "tencent_tick":
        return "本地·腾讯分笔"
    return "本地"


def _local_flow_last(code):
    """本地当日资金流最后一条快照：data/fund_flow_intraday.duckdb（东财源）。
    只取今天的记录（避免把上一交易日数据当今日）；返回 dict
    （main_net/…/price/change_pct/ts/source），未命中返回 None。
    注意是盘中累计到某时刻（盯盘线程最后落库），非全天口径。

    收盘后（16:1x）东财分钟接口会追加一条**残缺快照**（大单/中单/小单为 N/A，
    且「主力」值与 15:0x 完整快照严重背离，偶见符号翻转），不可信，故优先取
    五档完整的最后一条，仅在该日无完整快照时才回退到最后一条。
    同一天可能并存异口径来源（新浪实时/腾讯分笔），优先东财口径（eastmoney/miaoxiang），
    当日完全没有东财口径时才回退到其它来源并带 source 标记。"""
    try:
        import duckdb
        con = duckdb.connect(str(_ROOT / "data" / "fund_flow_intraday.duckdb"), read_only=True)
        try:
            row = con.execute(
                "SELECT main_net, super_large_net, large_net, medium_net, small_net, "
                "price, change_pct, pre_close, ts, source "
                "FROM fund_flow_intraday WHERE code = ? AND CAST(ts AS DATE) = ? "
                "ORDER BY (large_net IS NOT NULL AND medium_net IS NOT NULL "
                "AND small_net IS NOT NULL) DESC, "
                "(COALESCE(source, 'eastmoney') IN ('eastmoney', 'miaoxiang')) DESC, "
                "ts DESC LIMIT 1",
                [code, date.today()],
            ).fetchone()
        finally:
            con.close()
        if not row:
            return None
        cols = ("main_net", "super_large_net", "large_net", "medium_net", "small_net",
                "price", "change_pct", "pre_close", "ts", "source")
        return dict(zip(cols, row))
    except Exception:
        return None


def _local_flow_series(code, day=None):
    """本地当日 1 分钟资金流序列（委托 app.flow_shape.read_series：
    只取五档完整快照、按分钟去重、ts 升序）。失败返回 []。"""
    try:
        from app import flow_shape as FS
        return FS.read_series(code, day, db_path=_ROOT / "data" / "fund_flow_intraday.duckdb")
    except Exception:
        return []


def _intraday_flow_shape(series, session="close"):
    """当日 1 分钟资金流序列 → 路径特征（委托 app.flow_shape.compute_shape）。"""
    try:
        from app import flow_shape as FS
        return FS.compute_shape(series, session=session)
    except Exception:
        return {}


def _fmt_flow_shape(s):
    """分时资金路径渲染成一行中文（委托 app.flow_shape.format_shape）。"""
    try:
        from app import flow_shape as FS
        return FS.format_shape(s)
    except Exception:
        return ""


def _local_flow_daily(code, days=6):
    """本地资金流逐日序列（fund_flow_intraday，东财源）：每个交易日首/末快照 main_net。

    返回按日期升序的 list[dict]（最多 `days` 个交易日）：
    {date, n, first_ts, last_ts, first_main, last_main, last_chg}。
    用于「资金持续性」（连流入/流出天数、近N日正日占比）与「日内转向」
    （当日首个快照 → 最新快照是否翻向、摆动幅度）。注意当日最后一笔是
    盘中累计到该时刻，非全天口径。

    末日快照优先取五档完整者：收盘后东财会追加残缺快照（大单/中单/小单 N/A，
    主力值失真/偶翻符号），不能用它判断当日主力方向与连续性。
    仅统计东财口径（eastmoney/miaoxiang），腾讯分笔重算/新浪实时（口径≠东财）不参与逐日连续性。"""
    try:
        import duckdb
        con = duckdb.connect(str(_ROOT / "data" / "fund_flow_intraday.duckdb"), read_only=True)
        try:
            _complete = ("large_net IS NOT NULL AND medium_net IS NOT NULL "
                         "AND small_net IS NOT NULL")
            rows = con.execute(
                "SELECT CAST(ts AS DATE) AS d, COUNT(*) AS n, MIN(ts) AS t0, "
                f"COALESCE(MAX(ts) FILTER (WHERE {_complete}), MAX(ts)) AS t1, "
                "arg_min(main_net, ts) AS f, "
                f"COALESCE(arg_max(main_net, ts) FILTER (WHERE {_complete}), "
                "arg_max(main_net, ts)) AS l, "
                "arg_max(change_pct, ts) AS chg "
                "FROM fund_flow_intraday "
                "WHERE code = ? AND CAST(ts AS DATE) >= ? "
                "AND COALESCE(source, 'eastmoney') IN ('eastmoney', 'miaoxiang') "
                "GROUP BY 1 ORDER BY 1",
                [code, date.today() - timedelta(days=days * 2 + 4)],
            ).fetchall()
        finally:
            con.close()
        cols = ("date", "n", "first_ts", "last_ts", "first_main", "last_main", "last_chg")
        out = [dict(zip(cols, r)) for r in rows]
        return out[-days:]
    except Exception:
        return []


def _mx_daily_rows(flow_rows):
    """妙想日线资金流行 → 逐日序列（与 _local_flow_daily 同结构；仅日末主力净额）。"""
    out = []
    for d, row in flow_rows or []:
        main = _row_main_net(row)
        if main is None:
            continue
        m = _DATE_RE.search(str(d or ""))
        if not m:
            continue
        try:
            day_obj = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        out.append({"date": day_obj, "n": 0, "first_ts": None, "last_ts": None,
                    "first_main": None, "last_main": main, "last_chg": None})
    out.sort(key=lambda r: r["date"])
    return out


def _flow_daily_merged(code, flow_rows=None, mx=None, name="", days=6):
    """逐日资金流序列（持续性/连续天数用）：本地东财为主 + 降级日妙想日线补齐。

    东财被封锁降级当天（12-16/17 等），`_local_flow_daily` 只统计 eastmoney/miaoxiang，
    当日会缺；此时用妙想 query_structured 的日线 5 档（同为东财口径，含今日收盘值）
    补缺，保证「连续流入天数 / 近N日正日占比」不停更且不混口径。
    返回 (daily_list, source_label, as_of_date)。
    """
    local = _local_flow_daily(code)
    today = date.today()
    if local and local[-1].get("date") == today:
        return local[-days:], "本地东财", today
    rows = flow_rows
    if rows is None and mx is not None:
        try:
            rows = _fetch_stock_flow(mx, code, name)
        except Exception:
            rows = []
    mx_daily = _mx_daily_rows(rows)
    if mx_daily:
        merged = {r["date"]: r for r in local}
        # 妙想日线为完整全天口径，优先覆盖本地可能残缺的行（如降级当天上午的东财半截值）
        for r in mx_daily:
            merged[r["date"]] = r
        daily = [merged[d] for d in sorted(merged)][-days:]
        as_of = daily[-1]["date"]
        src = "妙想日线" if as_of == today else "本地东财+妙想日线"
        return daily, src, as_of
    as_of = local[-1]["date"] if local else None
    return local[-days:], "本地东财", as_of


def _flow_persistence(daily, source=None, as_of=None):
    """从逐日资金流序列提炼「持续性 + 转向」指标。

    pos_days/n：近 N 日（日末快照）主力净流入为正的天数；
    consec/sign：截至最新一日连续同向天数（含当日盘中，provisional=True）；
    today_turn：当日首→末快照的转向（turned=符号翻转，swing=摆动额）。"""
    if not daily:
        return {}
    n = len(daily)
    pos_days = sum(1 for r in daily if (r.get("last_main") or 0) > 0)
    consec = sign = 0
    for r in reversed(daily):
        v = r.get("last_main") or 0
        s = 1 if v > 0 else (-1 if v < 0 else 0)
        if s == 0:
            break
        if sign == 0:
            sign, consec = s, 1
        elif s == sign:
            consec += 1
        else:
            break
    today = daily[-1] if daily and daily[-1].get("date") == date.today() else None
    # 妙想日线补齐的今日只有日末值（first_ts=None）→ 不是盘中 provisional
    provisional = bool(today and today.get("first_ts") is not None)
    turn = None
    if today and today.get("first_main") is not None and today.get("last_main") is not None:
        f, l = today["first_main"], today["last_main"]
        turn = {"first": f, "last": l, "swing": l - f,
                "turned": (f < 0 < l) or (f > 0 > l),
                "t0": today.get("first_ts"), "t1": today.get("last_ts"),
                "chg": today.get("last_chg")}
    return {"pos_days": pos_days, "n": n, "consec": consec, "sign": sign,
            "provisional": provisional, "today_turn": turn, "daily": daily,
            "source": source, "as_of": as_of}


def _fmt_flow_persistence(p):
    """把持续性与转向渲染成一行中文（供复盘块打印）。"""
    if not p or not p.get("n"):
        return ""
    parts = [f"近{p['n']}日 {p['pos_days']}/{p['n']}日净流入"]
    if p.get("consec") and p.get("sign"):
        parts.append(f"连{'流入' if p['sign'] == 1 else '流出'}{p['consec']}日"
                     + ("(含盘中)" if p.get("provisional") else ""))
    t = p.get("today_turn")
    if t:
        if t["turned"]:
            parts.append(f"日内转向 {_fmt_amt(t['first'])}→{_fmt_amt(t['last'])}"
                         f"（{t['t0']:%H:%M}→{t['t1']:%H:%M}）")
        elif abs(t["swing"]) >= 1e7:
            parts.append(f"日内{'走强' if t['swing'] > 0 else '走弱'}"
                         f" {_fmt_amt(t['first'])}→{_fmt_amt(t['last'])}"
                         f"（{t['t0']:%H:%M}→{t['t1']:%H:%M}）")
    notes = []
    src = p.get("source")
    if src and src != "本地东财":
        notes.append(str(src))
    as_of = p.get("as_of")
    if as_of is not None and as_of != date.today():
        try:
            notes.append(f"截至{as_of:%m-%d}")
        except Exception:
            pass
    if notes:
        parts.append("（" + "·".join(notes) + "）")
    return " | ".join(parts)


def _tencent_snapshot(code, market):
    """腾讯行情兜底（close_drift / 本地资金流缺价时，尤其北交所 92xxxx）。

    北交所在 close_drift 与 fund_flow_intraday 里都没有价格列，妙想又会返回上一交易日
    旧值，故补一条腾讯实时行情。仅在返回日期为今天时采用；15:00 前取到的标注为盘中。
    返回 (price, chg, source)，失败返回 (None, None, None)。
    """
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj", "HK": "hk"}.get((market or "").upper())
    if not prefix:
        return None, None, None
    try:
        import requests
        url = f"https://qt.gtimg.cn/q={prefix}{code}"
        resp = requests.get(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://stockapp.finance.qq.com/",
        }, timeout=8)
        resp.encoding = "gbk"
        m = re.search(r'="(.*)"', resp.text, re.S)
        if not m:
            return None, None, None
        parts = m.group(1).split("~")
        if len(parts) < 33:
            return None, None, None
        stamp = parts[30]  # 例：20261207151152
        if not stamp.startswith(date.today().strftime("%Y%m%d")):
            return None, None, None
        price = float(parts[3])
        chg = float(parts[32])
        return price, chg, ("tencent" if stamp[8:12] >= "1500" else "tencent_intraday")
    except Exception:
        return None, None, None


def _today_snapshot(mx, code, name, market):
    """今日收盘价 + 涨跌幅：本地 close_drift(真收盘) → 本地资金流快照(盘中)
    → 腾讯行情(北交所等缺价兜底) → 妙想。返回 (price, chg, source)。"""
    price, chg = _local_close_drift(code)
    if price is not None and chg is not None:
        return price, chg, "close_drift"
    fl = _local_flow_last(code)
    if fl and fl.get("price") is not None and fl.get("change_pct") is not None:
        return fl["price"], fl["change_pct"], "fundflow"
    price, chg, src = _tencent_snapshot(code, market)
    if price is not None and chg is not None:
        return price, chg, src
    tables = mx.query_structured(f"{code} {name} 最新价 涨跌幅".strip())
    price = _first_val(tables, "最新价", "收盘价")
    chg = _first_val(tables, "涨跌幅")
    return price, chg, "miaoxiang"


def _refresh_close_bar(code, market, now=None, sleep_s=0.3):
    """收盘后补拉当天最后一根 5 分钟 K（15:00 收盘竞价），再取分时量价。

    `fetch_historical_kline(scale=5)` 收盘后会命中「最后一根是今天就用缓存」
    （app/min5_local.try_read_fresh），15:00 那根若当天没有扫描恰好写入就永久
    缺失，分时量价（放量滞涨/止跌）会少收盘那根。这里强制重拉覆盖修正。
    仅沪深有分钟源（北交所/港股跳过）；收盘前不补（盘中那根本就在变，
    由监控线程写入）；失败静默，不影响复盘。
    """
    if market not in ("SH", "SZ"):
        return
    now = now or datetime.now()
    if now.hour < 15:  # 收盘前不补：最后一根还会变
        return
    try:
        T.refresh_min5(code, market, 2)
    except Exception:
        pass
    time.sleep(sleep_s)


def _fetch_klines(code, market, days=60):
    """本地前复权日K（本地 duckdb 优先，缺则远端兜底），失败返回 None。"""
    try:
        from app.kline_local import fetch_daily_local_first
        return fetch_daily_local_first(code, market, days) or None
    except Exception:
        return None


def _fetch_stock_flow(mx, code, name):
    """个股近 30 日 5 档资金流 → [(日期降序, row_dict)]，失败返回 []。"""
    q = (f"{code} {name} 近45日 资金流向 "
         f"主力净流入 超大单净流入 大单净流入 中单净流入 小单净流入").strip()
    _TIER_KEYS = ("主力净流入资金", "超大单净流入资金", "大单净流入资金", "中单净流入资金", "小单净流入资金")
    merged = {}
    for t in mx.query_structured(q):
        for r in t.get("rows") or []:
            d = _norm_date(r.get("日期"))
            if not d:
                continue
            row = merged.setdefault(d, {})
            for k, v in r.items():
                k = str(k)
                if k.startswith("(") and ")" in k:  # 剥「(区间)」前缀
                    k = k.split(")", 1)[1]
                if k in _TIER_KEYS and row.get(k) is None:
                    row[k] = v
    flow_rows = []
    for d, row in merged.items():
        main = _row_main_net(row)
        if main is None:
            continue
        row.setdefault("主力净流入资金", main)
        flow_rows.append((d, row))
    flow_rows.sort(key=lambda x: x[0], reverse=True)
    return flow_rows[:30]


def _flow_summary(flow_rows):
    """个股资金流摘要：今日主力(元) / 近5日累计(元) / 连续天数+方向。"""
    if not flow_rows:
        return None, None, 0, 0
    today_main = _parse_amount(flow_rows[0][1].get("主力净流入资金"))
    cum5 = sum(_parse_amount(r.get("主力净流入资金")) or 0 for _, r in flow_rows[:5])
    sign = consec = 0
    for _, r in flow_rows:
        m = _parse_amount(r.get("主力净流入资金"))
        s = 1 if (m and m > 0) else (-1 if (m and m < 0) else 0)
        if s == 0:
            break
        if sign == 0:
            sign, consec = s, 1
        elif s == sign:
            consec += 1
        else:
            break
    return today_main, cum5, consec, sign


def _fetch_etf_flow(mx, code, name):
    """ETF 资金流：主力净流入 + 净申购额（申赎口径），返回 (main_net, net_subscribe)。"""
    tables = mx.query_structured(f"{code} {name} 主力资金净流入 净申购额".strip())
    main_net = sub = None
    for t in tables:
        cols = t.get("columns") or []
        rows = t.get("rows") or []
        if not rows:
            continue
        main_col = next((c for c in cols if "主力净流入" in c), None)
        sub_col = next((c for c in cols if "净申购" in c or "申赎" in c), None)
        row = rows[0]
        if main_col and main_net is None:
            main_net = _parse_amount(row.get(main_col))
        if sub_col and sub is None:
            sub = _parse_amount(row.get(sub_col))
    return main_net, sub


def _local_share_net(code):
    """本地 ETF 份额 → 最新一日净申赎（份），无数据返回 None。

    返回 (delta_shares, stat_date) 或 None。delta = 当日份额 - 上日份额（+净申购/-净赎回）。
    沪市（51/52/56/58）份额来自上交所官方、日期精确；深市（15/16/18）份额来自
    fund.szse.cn 快照、日期按 T+1 推断。两者都落在 etf_share.duckdb，权威性高于妙想。
    无足够数据（如深市快照不足两日）返回 None，由调用方回退妙想周级。
    """
    try:
        from app import etf_share_local
        ns = etf_share_local.net_subscribe(code, days=5)
    except Exception:
        return None
    if not ns:
        return None
    td, _prev, _shares, delta = ns[-1]
    if delta is None:
        return None
    return delta, td


def _fetch_etf_share_weekly(mx, code, name):
    """妙想「基金份额变化」区间聚合（周级）→ (delta_shares, period)，无数据返回 None。

    这是妙想对 ETF 唯一还靠谱的申赎口径（日频「基金份额变化」未填充、全 0；「净申购额
    估算值」量级失真，均不可用）。period 为区间字符串（如「2026-11-24~2026-12-01」）。
    """
    if mx is None:
        return None
    try:
        tables = mx.query_structured(f"{code} {name} 基金份额变化".strip())
    except Exception:
        return None
    for t in tables:
        cols = t.get("columns") or []
        rows = t.get("rows") or []
        if not rows:
            continue
        share_col = next((c for c in cols if "份额变化" in c), None)
        date_col = next((c for c in cols if "日期" in c), cols[0] if cols else None)
        if not share_col:
            continue
        for row in rows:
            period = str(row.get(date_col) or "") if date_col else ""
            val = _parse_amount(str(row.get(share_col)).replace("份", ""))
            if val is None or val == 0:
                continue  # 跳过 0（日频未填充占位）与解析失败
            return val, period
    return None


# ---------------------------------------------------------------- 主力意图归类

def _classify_intent(stage, box, flow, chg):
    """个股方向归类（概率化）：偏多 / 偏空 / 中性 / 无法判断。

    资金流背离 + 分时资金路径 + 连续性为主信号，阶段仅作位置/背景；
    不把技术阶段包装成确定主力意图。返回 (direction, reason)。
    """
    if stage is None or not stage.stage or stage.stage == "数据不足":
        return "无法判断", "缺阶段/K线数据"

    st = stage.stage
    trend = stage.trend_axis or ""
    vol = stage.volume_axis or ""
    fund_axis = stage.fund_axis or ""
    pos = box.pos_pct if (box and box.pos_pct is not None) else 50.0
    consec = flow.get("consec") or 0
    sign = flow.get("consec_sign") or 0
    today_main = flow.get("today_main")

    in_flow = sign == 1 and consec >= 2     # 主力连续流入 ≥2 日
    out_flow = sign == -1 and consec >= 2   # 主力连续流出 ≥2 日
    is_high = pos >= 70
    is_low = pos <= 30
    shrink = vol.startswith("缩量")

    # ① 资金背离（最强、最直接的主力意图信号）
    if today_main is not None and chg is not None:
        if today_main < 0 < chg:
            return "偏空", "价涨主力流出背离"
        if today_main > 0 > chg:
            return "偏多", "价跌主力流入背离"

    # ② 分时资金路径（仅覆盖到尾盘时用）：冲高派发 / 尾盘由负转正回流
    #    规则在 app.flow_shape.classify_shape_signal（供多 skill 复用）。
    try:
        from app import flow_shape as FS
        shape_sig = FS.classify_shape_signal(flow.get("shape"), today_main)
    except Exception:
        shape_sig = None
    if shape_sig is not None:
        return shape_sig

    # ③ 资金连续性 + 位置（连流入/流出为主信号）
    if is_high and out_flow:
        return "偏空", f"高位({pos:.0f}%)+主力连{consec}日流出"
    if is_low and in_flow:
        return "偏多", f"低位({pos:.0f}%)+主力连{consec}日流入"

    # ④ 阶段背景（修正映射：技术超买是动量非顶部）
    if st == "派发期":
        return "偏空", "派发期"
    if st == "赶顶期":
        if "净流出" in fund_axis:
            return "偏空", "赶顶+主力净流出"
        return "中性", "赶顶期·强势加速"
    if st == "下跌期":
        return "偏空", "下跌期·主力已撤离"
    if st == "磨底期":
        if "净流入" in fund_axis or in_flow:
            return "偏多", "磨底吸筹"
        return "中性", "磨底期·主力未确认"
    if trend == "多头回调" and shrink and not out_flow:
        return "偏多", "缩量洗盘"
    if st in ("主升浪", "启动期"):
        return "中性", f"{st}·拉升持有"

    return "中性", f"{st}·方向未明"


def _classify_etf_intent(flow):
    """ETF 机构配置方向：机构加仓 / 机构撤离 / 中性，基于申赎口径而非庄家控盘。

    净申赎值优先本地官方份额变化（份，沪市精确/深市快照），缺则妙想周级「基金份额变化」；
    只取符号，单位无关，故统一按 >0 净申赎（加仓）/ <0 净赎回（撤离）归类。注意妙想周级
    是区间聚合，符号反映的是近一周而非单日。
    """
    sub = flow.get("net_subscribe")
    if sub is None:
        return "中性", "净申赎数据缺失"
    src_tag = {"深市快照": "·深快照", "妙想周级": "·妙想周"}.get(flow.get("sub_src"), "")
    if sub > 0:
        return "机构加仓", f"净申赎为正{src_tag}"
    if sub < 0:
        return "机构撤离", f"净赎回{src_tag}"
    return "中性", "净申赎≈0"


# ---------------------------------------------------------------- 输出

def _print_block(it, board, is_etf, price, chg, snap_src, klines, ts, box, stage, flow, intent, vol_info=None):
    """打印单标复盘块（紧凑）。"""
    print("─" * 60)
    hold = f"持仓 {it['amount']}@{it['cost']}" if it["amount"] else "空仓观察"
    kind = "ETF" if is_etf else board
    price_s = _fmt_price(price) if price is not None else "  --"
    chg_s = f" ({chg:+.2f}%)" if chg is not None else ""
    if snap_src in ("fundflow", "tencent_intraday"):
        chg_s += "·盘中"
    print(f"{it['name']} {it['code']} | {kind} | {hold} | 收 {price_s}{chg_s}")

    if klines:
        closes = [k.close for k in klines if k.close is not None]
        ma_vals = {}
        for p in (5, 10, 20, 60):
            sma = T.calc_sma(closes, p)
            ma_vals[p] = round(sma[-1], 3) if sma and sma[-1] is not None else None
        ma_txt = " ".join(f"MA{p}={_fmt_price(ma_vals[p])}" for p in (5, 10, 20, 60))
        if ts and ts.ma_alignment and ts.ma_alignment != "数据不足":
            ma_line = f"{ts.ma_alignment}"
        else:
            ma_line = "均线数据不足"
        print(f"  {ma_line} | {ma_txt}")
        if ts:
            rsi = f"RSI{_fmt_price(ts.rsi)}{ts.rsi_signal or ''}"
            macd = f"MACD{ts.macd_signal or ''}"
            kdj = f"KDJ{ts.kdj_signal or ''}"
            print(f"  {rsi} {macd} {kdj} | 支撑{_fmt_price(ts.support)}/压力{_fmt_price(ts.resistance)}")
        if box and box.regime and box.regime != "数据不足":
            pos = f"现价{box.pos_pct:.0f}%" if box.pos_pct is not None else ""
            print(f"  箱体[{_fmt_price(box.lower)},{_fmt_price(box.upper)}]{pos}")
        if stage and stage.stage != "数据不足":
            print(f"  阶段:{stage.stage}({stage.confidence}%) 趋势{stage.trend_axis} 量能{stage.volume_axis} 动量{stage.momentum_axis}")
            if stage.reasons:
                print(f"    判据:" + "；".join(stage.reasons))
    else:
        print("  ⚠️ 无 K 线数据（技术面缺失）")

    # 资金流
    today_main, cum5, consec, sign = flow.get("today_main"), flow.get("cum5"), flow.get("consec", 0), flow.get("consec_sign", 0)
    main_ts = flow.get("main_ts")
    main_src = flow.get("main_src")
    src_txt = ""
    if main_src == "本地" and main_ts is not None:
        try:
            src_txt = f"·截至{main_ts:%H:%M}"
        except (TypeError, ValueError):
            src_txt = "·本地"
    elif main_src == "本地":
        src_txt = "·本地"
    if is_etf:
        sub = flow.get("net_subscribe")
        src = flow.get("sub_src")
        if src == "本地份额" and sub is not None:
            sub_txt = f"{_fmt_shares(sub)}·{flow.get('sub_date')}"
        elif src == "深市快照" and sub is not None:
            sub_txt = f"{_fmt_shares(sub)}·{flow.get('sub_date')}(深快照)"
        elif src == "妙想周级" and sub is not None:
            sub_txt = f"{_fmt_shares(sub)}·{flow.get('sub_date')}(妙想周)"
        else:
            sub_txt = "  --"
        print(f"  资金: 主力 {_fmt_amt(today_main)}{src_txt} | 净申赎 {sub_txt}")
        pers_txt = _fmt_flow_persistence(flow.get("persistence"))
        if pers_txt:
            print(f"  资金持续性: {pers_txt}")
        print(f"  机构方向:{intent}")
    else:
        parts = [f"今日主力 {_fmt_amt(today_main)}{src_txt}"]
        if cum5:
            parts.append(f"近5日 {_fmt_amt(cum5)}")
        if consec:
            parts.append(f"连{'流入' if sign == 1 else '流出'}{consec}日")
        line = "  资金: " + " | ".join(parts)
        # 背离：今日价 vs 今日主力
        if today_main is not None and chg is not None:
            if today_main > 0 and chg < 0:
                line += " ⚠️价跌主力吸筹"
            elif today_main < 0 and chg > 0:
                line += " ⚠️价涨主力出货"
        print(line)
        pers_txt = _fmt_flow_persistence(flow.get("persistence"))
        if pers_txt:
            print(f"  资金持续性: {pers_txt}")
        print(f"  方向:{intent}")
    # 分时资金路径（当日 1 分钟累计资金流）：时段分布 / 峰值回吐 / 尾盘 / 翻向 / 五档结构
    shape_txt = _fmt_flow_shape(flow.get("shape"))
    if shape_txt:
        print(f"  分时资金路径: {shape_txt}")
    # 分时量价（5 分钟 K 线）：放量滞涨 / 放量止跌 / 量价配合，判当日派发与承接
    if vol_info and vol_info.get("ok"):
        vp = vol_info.get("vol_price") or ""
        stag_n = vol_info.get("stagflation_count") or 0
        stag = vol_info.get("stagflation") or ""
        abs_n = vol_info.get("absorption_count") or 0
        absn = vol_info.get("absorption") or ""
        seg = []
        if vp and vp != "数据不足":
            seg.append(vp)
        if stag_n:
            seg.append(f"放量滞涨{stag_n}根（{stag}）")
        if abs_n:
            seg.append(f"放量止跌{abs_n}根（{absn}）")
        if seg:
            print(f"  分时: {'；'.join(seg)}")
    print()


def backfill_intraday(items, sleep_s: float = 1.5) -> None:
    """回补 show_flow=1 标的的当日资金流 1 分钟序列（--backfill 时调用）。

    复用 tools/backfill_intraday_flow.py 的 backfill()：东财一次请求即拿回开盘至今
    每一分钟，比盯盘 900s 采样完整；盘中缺档/未开盯盘的日子尤其实用。
    东财被封时逐只失败、自动提前收工，原有落库不受影响；失败不阻断复盘。
    """
    codes = []
    for it in items:
        c = str(it.get("code") or "").strip()
        if len(c) == 6 and c.isdigit():
            codes.append((c, it.get("name") or ""))
    if not codes:
        return
    try:
        import importlib.util
        p = _ROOT / "tools" / "backfill_intraday_flow.py"
        spec = importlib.util.spec_from_file_location("_bf_intraday", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        print(f"回补资金流 1 分钟序列：{len(codes)} 只（东财逐只 1 次请求，间隔 {sleep_s:.1f}s）")
        st = mod.backfill(codes, sleep_s=sleep_s)
        print(f"回补完成：新增 {st['ok']} 只 / 已最新 {st['skipped']} 只 / 无数据 {st['fail']} 只"
              + ("（东财封禁提前收工）" if st.get("aborted") else "")
              + f"；写入 {st['new_rows']} 条分钟记录")
    except Exception as e:
        print(f"⚠️ 资金流回补失败（继续用现有落库）：{e}")
    print()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    do_backfill = "--backfill" in argv
    load_env(_ROOT)
    config = Config(_ROOT / "watchlist_config.json")
    api_keys = config.mx_apikeys
    if not api_keys:
        print("❌ 未配置 MX_APIKEY（请在 .env 中设置 MX_APIKEY / MX_APIKEY_2）")
        return 1

    items = load_holdings(_ROOT / "holdings.csv")
    if not items:
        print("⚠️ holdings.csv 中无 show_flow=1 的标的")
        return 1

    mx = MXClient(api_keys)
    print(f"收盘复盘：holdings.csv show_flow=1 共 {len(items)} 个标的")
    print(f"数据日期：{date.today().strftime('%Y-%m-%d')}（技术面日K基于本地 duckdb，可能不含当日 bar）")
    print()

    # --backfill：先把当日资金流补成 1 分钟全量序列（盘中缺档/未开盯盘时尤其实用）
    if do_backfill:
        backfill_intraday(items)

    # 当日盘中提醒（资金流转向/峰谷折返/量价背离/加减仓），来自本地信号日志
    print_intraday_alerts([it["code"] for it in items], title="今日盘中信号提醒", until="15:00:59")

    summary = []
    for it in items:
        code, name = it["code"], it["name"]
        market = _detect_market(code)
        is_etf = _is_etf(code)
        board = _board_desc(code)

        price, chg, snap_src = _today_snapshot(mx, code, name, market)

        klines = _fetch_klines(code, market, 60)
        ts = box = stage = None
        last_close = None
        if klines:
            closes = [k.close for k in klines if k.close is not None]
            if closes:
                last_close = closes[-1]
                quote = Quote(code=code, name=name, price=last_close, open=klines[-1].open)
                try:
                    ts = T.get_technical_summary(quote, klines)
                except Exception:
                    ts = None
                try:
                    box = T.detect_box_regime(klines, last_close)
                except Exception:
                    box = None

        # 今日主力净流入：本地 fund_flow_intraday 最后一条优先（东财源，盘中累计），缺则妙想
        local_flow = _local_flow_last(code)
        local_main = None
        if local_flow and local_flow.get("main_net") is not None:
            _ts = local_flow.get("ts")
            # 个股：本地快照须覆盖到尾盘（≥14:45），否则盘中累计失真（东财反爬致部分标的中午停更）。
            # ETF：妙想「今日主力」实测常返回旧值（同一标的午间/收盘数值一字不差），
            #      故本地东财快照只要 ≥14:00 就优先采用，不因未到 14:45 而退回旧值。
            cutoff = 14 * 60 if is_etf else 14 * 60 + 45
            if _ts is not None and _ts.hour * 60 + _ts.minute >= cutoff:
                local_main = local_flow["main_net"]
        # 资金流（个股/ETF 分口径）
        flow_rows = None
        if is_etf:
            main_net, _ = _fetch_etf_flow(mx, code, name)  # 只取主力净流入，忽略妙想「净申购额估算值」（失真）
            sub = sub_src = sub_date = None
            share = _local_share_net(code)
            if share is not None:
                # 本地官方份额优先：沪市精确日期 / 深市快照 T+1 推断
                sub, sub_date = share
                sub_src = "深市快照" if code.startswith(("15", "16", "18")) else "本地份额"
            else:
                wk = _fetch_etf_share_weekly(mx, code, name)  # 妙想周级兜底（估算值失真、日频未填充）
                if wk is not None:
                    sub, sub_src, sub_date = wk[0], "妙想周级", wk[1]
            main_src, main_ts = "妙想", None
            if local_main is not None:
                main_net, main_src, main_ts = local_main, _local_flow_source_tag(local_flow.get("source")), local_flow.get("ts")
            flow = {"today_main": main_net, "net_subscribe": sub, "sub_src": sub_src, "sub_date": sub_date,
                    "cum5": None, "consec": 0, "consec_sign": 0, "main_src": main_src, "main_ts": main_ts}
            main_inflow_1d = main_net / 1e8 if main_net is not None else None
            main_inflow_5d = None
        else:
            flow_rows = _fetch_stock_flow(mx, code, name)
            today_main, cum5, consec, sign = _flow_summary(flow_rows)
            main_src, main_ts = "妙想", None
            if local_main is not None:
                today_main, main_src, main_ts = local_main, _local_flow_source_tag(local_flow.get("source")), local_flow.get("ts")
            flow = {"today_main": today_main, "cum5": cum5, "consec": consec, "consec_sign": sign,
                    "main_src": main_src, "main_ts": main_ts}
            main_inflow_1d = today_main / 1e8 if today_main is not None else None
            main_inflow_5d = cum5 / 1e8 if cum5 else None

        # 资金持续性 + 日内转向（本地逐日为主；东财降级日本地缺当日时用妙想日线补齐）
        _daily, _pers_src, _pers_as_of = _flow_daily_merged(code, flow_rows, mx=mx, name=name)
        flow["persistence"] = _flow_persistence(_daily, source=_pers_src, as_of=_pers_as_of)
        # 分时资金路径（当日 1 分钟累计序列：时段分布/峰值回吐/尾盘/翻向/五档结构）
        try:
            flow["shape"] = _intraday_flow_shape(_local_flow_series(code))
        except Exception:
            flow["shape"] = {}

        # 阶段定位（含资金轴）
        if klines and ts:
            try:
                stage = T.detect_stage(
                    klines, ts,
                    main_inflow_1d=main_inflow_1d,
                    main_inflow_5d=main_inflow_5d,
                    price_change_1d=chg,
                )
            except Exception:
                stage = None

        if is_etf:
            intent_label, intent_reason = _classify_etf_intent(flow)
        else:
            intent_label, intent_reason = _classify_intent(stage, box, flow, chg)
        intent = f"{intent_label}（{intent_reason}）" if intent_reason else intent_label

        # 分时量价（5 分钟 K 线 → 放量滞涨/量价配合），收盘复盘判当日派发/上方抛压
        vol_info = {"ok": False, "note": "无数据"}
        try:
            _refresh_close_bar(code, market)  # 收盘后先补 15:00 那根，避免少最后一根
            time.sleep(0.3)  # 降低请求频率，避免新浪 456 限频
            min_klines = T.fetch_historical_kline(code, market, days=2, scale=5)
            vol_info = analyze_intraday_volume(min_klines)
        except Exception:
            vol_info = {"ok": False, "note": "无数据"}

        _print_block(it, board, is_etf, price, chg, snap_src, klines, ts, box, stage, flow, intent, vol_info)

        stage_txt = stage.stage if (stage and stage.stage != "数据不足") else "—"
        summary.append((code, name, "ETF" if is_etf else board, chg, flow.get("today_main"), stage_txt, intent_label))

    # 汇总表
    print("=" * 60)
    print("汇总：代码 名称 | 类型 | 今涨跌 | 今日主力 | 阶段 | 方向")
    print("=" * 60)
    for code, name, kind, chg, today_main, stage_txt, intent_label in summary:
        chg_s = f"{chg:+.2f}%" if chg is not None else "  --"
        print(f"{code} {name} | {kind} | {chg_s} | {_fmt_amt(today_main)} | {stage_txt} | {intent_label}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
