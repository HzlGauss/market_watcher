#!/usr/bin/env python3
"""ETF 折溢价 + 持仓全景 —— 全市场折溢价批量落库 + 持仓 ETF 折溢价/估值分位/五档资金流单表。

三条数据来源与可靠性（均已实测校准）：

- 折溢价：**同花顺官方单位净值（批量，免费）** vs 收盘价。全市场用腾讯批量行情价
  （带行情日期，全天可用；新浪 fund_etf_category_sina 非交易时段会大面积返回 0 价，
  实测只出 8 只，不可作全市场价源），持仓用本地 data/etf_kline.duckdb 收盘价。
  **只比对同一交易日的价与净值**：QDII 等净值滞后（如纳指 ETF 净值 T-2）的标的直接
  跳过，否则拿 12-07 价除 12-04 净值会虚增十几个点的假溢价。口径为**盘后**：只有当日
  净值发布后（约 22:00 稳妥）才同日可比；盘中净值是 T-1、价是当日，混算会失真。
- 估值分位：ETF 无自身 PE/PB，本质是**跟踪指数**的估值分位，走妙想（本地 impossible——
  market.duckdb 的指数行是股票代码撞车，非真指数）。同一指数多只 ETF 共用缓存。
- 五档资金流：ETF 走妙想 query「超大单/大单/中单/小单净流入」，主力=超大单+大单合成。
  净申赎不在此处（妙想估算值失真），一律走本地 data/etf_share.duckdb 份额差。

子命令:
    sync [--top N]    全市场 ETF 折溢价 → 落库 data/etf_premium.duckdb + 打印折价/溢价榜
    holdings          持仓 ETF 全景单表：折溢价 + 估值分位 + 五档资金流（需 MX_APIKEY）

用法:
    py tools/etf_premium.py sync
    py tools/etf_premium.py holdings

库文件默认 data/etf_premium.duckdb（环境变量 ETF_PREMIUM_DB_PATH 可覆盖）。
"""
from __future__ import annotations

import csv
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

_HOLDINGS = _ROOT / "holdings.csv"


# ---------------------------------------------------------------- 小工具

def _f(v):
    try:
        f = float(v)
        return None if f != f else f  # NaN
    except (TypeError, ValueError):
        return None


def _parse_amt(value):
    """金额字符串 -> 元；处理「万元/亿元/万/亿」及纯数字。"""
    if value is None or isinstance(value, bool):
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


def _norm_date(s) -> str:
    """'2026-12-04' / '2026-12-04(日)' -> '20261204'"""
    s = str(s or "").strip()[:10].replace("-", "")
    return s if len(s) == 8 and s.isdigit() else ""


def _dw(s: str) -> int:
    """显示宽度：中文按 2。"""
    return sum(2 if ord(c) > 0x1100 else 1 for c in str(s))


def _pad(s, width: int, left: bool = False) -> str:
    s = str(s)
    fill = " " * max(0, width - _dw(s))
    return fill + s if left else s + fill


# ---------------------------------------------------------------- 数据源（批量，免费）

def _load_ths_nav() -> dict:
    """同花顺全市场 ETF 官方净值：{code: {name, nav, date(YYYYMMDD)}}。失败返回 {}。"""
    try:
        import akshare as ak
    except Exception as e:
        print(f"❌ akshare 未安装: {e}")
        return {}
    try:
        df = ak.fund_etf_spot_ths()
    except Exception as e:
        print(f"❌ 同花顺 ETF 净值获取失败: {type(e).__name__} {e}")
        return {}
    out = {}
    for _, r in df.iterrows():
        code = str(r.get("基金代码", "") or "").strip()
        nav = _f(r.get("最新-单位净值"))
        if not code or nav is None or nav <= 0:
            continue
        out[code] = {
            "name": str(r.get("基金名称", "") or "").strip(),
            "nav": nav,
            "date": _norm_date(r.get("最新-交易日")),
        }
    return out


def _market_prefix(code: str) -> str:
    if not code:
        return ""
    if code.startswith("5"):
        return "sh"
    if code.startswith("1"):
        return "sz"
    if code[0] in "489":
        return "bj"
    return ""


def _load_realtime_price(codes) -> dict:
    """腾讯批量行情：{code: (price, volume, ts)}。失败返回 {}。

    收盘后返回当日收盘价，盘前/夜间返回上一交易日收盘价。volume=成交量(手)，
    用于判断「价是否属于当日」：盘前 volume=0（价是上一交易日收盘），盘中/盘后 >0。
    ts 为行情时间戳 YYYYMMDDHHMMSS（字段 30）。1700+ 只 ETF 约 30 秒。
    """
    try:
        import requests
        from time import sleep
    except Exception:
        return {}
    full = [p + c for c in codes if (p := _market_prefix(c))]
    out: dict = {}
    for i in range(0, len(full), 100):
        try:
            resp = requests.get(
                "https://qt.gtimg.cn/q=" + ",".join(full[i:i + 100]), timeout=10
            )
            resp.encoding = "gbk"
        except Exception:
            continue
        for line in resp.text.split(";"):
            if "~" not in line:
                continue
            f = line.split("~")
            if len(f) < 31:
                continue
            code, price, ts = f[2].strip(), _f(f[3]), f[30].strip()
            vol = _f(f[6]) or 0.0
            if not code or price is None or price <= 0:
                continue
            out[code] = (price, vol, ts[:8])
        sleep(0.05)
    return out


def _premium_pct(price, nav):
    if price is None or not nav:
        return None
    return (price - nav) / nav * 100.0


# 货币/保证金/理财类 ETF：报价与净值不同口径（价 ~100 vs 净值 ~20），折溢价无意义，剔除
_MONEY_KEYS = ("货币", "保证金", "现金", "理财", "日日", "添益", "快线", "理财金", "现金增益")


def _is_money_etf(name: str) -> bool:
    return any(k in name for k in _MONEY_KEYS)


# ---------------------------------------------------------------- 本地落库

def _premium_db():
    import os
    p = os.environ.get("ETF_PREMIUM_DB_PATH")
    return Path(p).expanduser() if p else _ROOT / "data" / "etf_premium.duckdb"


def _write_premium(rows: list[tuple]) -> bool:
    """upsert (code, trade_date, name, close, nav, premium_pct) 到 etf_premium.duckdb。"""
    if not rows:
        return False
    try:
        import duckdb
    except Exception:
        return False
    try:
        db = _premium_db()
        db.parent.mkdir(parents=True, exist_ok=True)
        with duckdb.connect(str(db)) as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS etf_premium_daily ("
                "code TEXT, trade_date TEXT, name TEXT, close DOUBLE, nav DOUBLE, premium_pct DOUBLE)"
            )
            con.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_etf_premium_uniq "
                "ON etf_premium_daily(code, trade_date)"
            )
            con.executemany(
                "INSERT OR REPLACE INTO etf_premium_daily "
                "(code, trade_date, name, close, nav, premium_pct) VALUES (?,?,?,?,?,?)",
                rows,
            )
        return True
    except Exception as e:
        print(f"  ⚠️ 折溢价落库失败: {type(e).__name__} {e}")
        return False


# ---------------------------------------------------------------- 估值分位（复用 etf-screen skill 映射）

def _load_screen_helpers():
    """复用 etf-screen skill 的「跟踪指数映射 + 妙想估值分位查询」，避免重复维护 40+ 映射。"""
    try:
        import importlib.util
        p = _ROOT / ".claude" / "skills" / "etf-screen" / "screen_etf.py"
        spec = importlib.util.spec_from_file_location("_etf_screen_helpers", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    except Exception:
        return None


# ETF 代码 → 跟踪指数名覆盖表（名称推断不出具体指数、或推断错的，在此精确指定）。
# 均为妙想可识别、且经实测返回合理 PE/PB 分位的指数名；代码优先于名称推断。
_INDEX_OVERRIDE = {
    "510500": "中证500指数",            # 名称「500ETF」推断不出中证500
    "515750": "中证科技50指数",          # 富国中证科技50策略ETF，追踪中证科技50(931380)
    "512890": "中证红利低波动指数",       # 红利低波(H30269)，非中证红利（原名称映射推断错）
    "159530": "中证机器人指数",          # 名称无「机器人」指数子串
    "513780": "中证港股通创新药指数",      # 景顺长城中证港股通创新药，追踪港股通创新药
    "589720": "中证生物医药指数",         # 代理：上证科创板创新药指数妙想不识别，用近似的生医(930726)参考
    "512480": "中证全指半导体指数",       # 名称含「半导体」会被误映射到国证芯片，实际跟踪中证全指半导体
}

# 估值分位不展示（显示 —）的代码：名称含「芯片/半导体」会被推断成国证芯片，但真实
# 跟踪的是科创芯片类指数，妙想查不到其 PE 历史百分位；用国证芯片近似会给出错误分位
# （如 512480 真实~54% 却显示 2.9%），故不近似、直接留空。
_VALUATION_DISABLED = {
    "588200",   # 科创芯片ETF（嘉实上证科创板芯片，跟踪科创芯片）
    "588710",   # 科创半导体设备ETF（华泰柏瑞上证科创板半导体材料设备）
}


def _query_pct(mx, index_name):
    """跟踪指数估值分位（0~100，越低越便宜）。**确定性口径**：优先取「3年市盈率历史百分位」。

    妙想对同一指数会返回不完全一致的表格集合（市盈率分位稳定，但市净率分位在不同
    调用间会给出 3年PB / PB(LF) / 指数PB 等不同窗口，数值可差 20+）。故不再像
    etf-screen 那样把所有分位列平均（不可复现），而是锁定「3年市盈率」这一稳定口径；
    没有 PE 分位时才退回平均所有 PE 分位，再没有则 None。
    """
    from app.miaoxiang import MXClient
    import time

    def _once():
        try:
            tabs = mx.query_structured(f"{index_name} 指数 市盈率 历史百分位")
        except Exception:
            return None
        pe3, pe_any = None, []
        for t in tabs:
            cols = t.get("columns") or []
            rows = t.get("rows") or []
            if not rows:
                continue
            for c in cols:
                cn = str(c)
                if "分位" not in cn and "百分位" not in cn:
                    continue
                if "市盈率" not in cn and "PE" not in cn:
                    continue
                v = MXClient._parse_amount(rows[0].get(c))
                if v is None or not (0 <= v <= 100):
                    continue
                if "3年" in cn and pe3 is None:
                    pe3 = v
                pe_any.append(v)
        if pe3 is not None:
            return round(pe3, 1)
        if pe_any:
            return round(sum(pe_any) / len(pe_any), 1)
        return None

    # 妙想偶发返回空表（限流/抖动），重试两次
    for i in range(3):
        r = _once()
        if r is not None:
            return r
        if i < 2:
            time.sleep(0.7)
    return None


def _valuation_pct(mx, helpers, code, name):
    """跟踪指数 PE 历史分位（0~100，越低越便宜）。失败/未识别返回 None。"""
    if mx is None or code in _VALUATION_DISABLED:
        return None
    index_name = _INDEX_OVERRIDE.get(code, "")
    if not index_name and helpers is not None:
        try:
            index_name = helpers._valuation_index(name)
        except Exception:
            index_name = ""
    if not index_name:
        return None
    return _query_pct(mx, index_name)


# ---------------------------------------------------------------- 五档资金流（妙想）

_TIERS = (("主力净流入资金", "main"), ("超大单净流入资金", "super"),
          ("大单净流入资金", "large"), ("中单净流入资金", "medium"),
          ("小单净流入资金", "small"))


def _five_tier_flow(mx, code: str, name: str):
    """妙想近3日资金流 → 最新一档 {main,super,large,medium,small,date}（元）。失败 None。"""
    if mx is None:
        return None
    q = (f"{code} {name} 近3日 资金流向 "
         f"主力净流入 超大单净流入 大单净流入 中单净流入 小单净流入").strip()
    try:
        tables = mx.query_structured(q)
    except Exception:
        return None

    best_date, best_row = "", None
    for t in tables:
        for r in t.get("rows") or []:
            rr = {}
            for k, v in r.items():
                k = str(k)
                if k.startswith("(") and ")" in k:
                    k = k.split(")", 1)[1]
                rr[k] = v
            d = _norm_date(rr.get("日期"))
            if d and d > best_date:
                best_date, best_row = d, rr
    if best_row is None:
        return None
    out = {"date": best_date}
    for col, key in _TIERS:
        out[key] = _parse_amt(best_row.get(col))
    if out.get("main") is None and (out.get("super") is not None or out.get("large") is not None):
        out["main"] = (out.get("super") or 0.0) + (out.get("large") or 0.0)
    if all(out.get(k) is None for _, k in _TIERS):
        return None
    return out


# ---------------------------------------------------------------- 读取持仓 ETF

def _read_holdings_etfs() -> list[dict]:
    """读 holdings.csv 里的场内 ETF，返回 [{code,name,market}]（需含代码）。"""
    from app.etf_kline_local import is_etf_code
    from app.helpers import _detect_market

    if not _HOLDINGS.exists():
        return []
    rows = []
    with open(_HOLDINGS, "r", encoding="utf-8-sig", newline="") as fp:
        for r in csv.DictReader(fp):
            code = str(r.get("code", "") or "").strip()
            if not code or not is_etf_code(code):
                continue
            name = str(r.get("name", "") or "").strip()
            market = _detect_market(code, str(r.get("market", "") or "").strip())
            rows.append({"code": code, "name": name, "market": market})
    return rows


def _local_close(code: str, market: str):
    """本地 ETF 日K 最新收盘 (trade_date, close)；无数据返回 (None, None)。"""
    try:
        from app.etf_kline_local import read_daily
        bars = read_daily(code, market, days=1)
    except Exception:
        bars = None
    if not bars:
        return None, None
    b = bars[-1]
    return str(b.date), b.close


# ================================================================ 子命令

def cmd_sync(top: int = 10) -> int:
    print("=" * 80)
    print("全市场 ETF 折溢价落库（同花顺官方净值 × 腾讯行情价 · 盘后口径）")
    print("=" * 80)
    nav_map = _load_ths_nav()
    if not nav_map:
        return 1
    price_map = _load_realtime_price(nav_map.keys())
    if not price_map:
        return 1

    # 净值日期取众数（绝大多数 ETF 同一交易日）
    from collections import Counter
    dates = Counter(v["date"] for v in nav_map.values() if v["date"])
    nav_date = dates.most_common(1)[0][0] if dates else ""
    if not nav_date:
        print("❌ 未能确定净值日期")
        return 1

    # 行情所属交易日：有成交量=当日；盘前全无成交=上一交易日收盘价（与净值同批次）
    traded_ts = [v[2] for v in price_map.values() if v[1] > 0 and v[2]]
    price_session = Counter(traded_ts).most_common(1)[0][0] if traded_ts else nav_date

    rows, matched, skipped_money, skipped_stale = [], 0, 0, 0
    for code, info in nav_map.items():
        if _is_money_etf(info["name"]):
            skipped_money += 1
            continue
        price, _vol, _ts = price_map.get(code, (None, 0.0, ""))
        if price is None:
            continue
        # 价与净值必须同一交易日（QDII 净值滞后 T-2，混比会虚增溢价；
        # 盘中行情是当日、净值是 T-1，同样会失真）
        if info["date"] and info["date"] != price_session:
            skipped_stale += 1
            continue
        prem = _premium_pct(price, info["nav"])
        if prem is None:
            continue
        if abs(prem) > 50:
            # 价/净值口径不一致（多为漏网的现金/货币类，价~100 vs 净值~20），折溢价无意义
            skipped_money += 1
            continue
        matched += 1
        rows.append((code, nav_date, info["name"], price, info["nav"], round(prem, 4)))

    print(f"  净值批次 {len(nav_map)} 只 × 行情批次 {len(price_map)} 只 → 匹配 {matched} 只"
          f"（净值日 {nav_date} / 行情日 {price_session}；剔除货币/口径异常 {skipped_money} 只、"
          f"净值与行情非同日 {skipped_stale} 只）")
    if not rows:
        print("  ❌ 无同日可比的价/净值：当日净值多半尚未发布，请盘后约 22:00 再跑。")
        return 0
    ok = _write_premium(rows)
    if ok:
        print(f"  ✅ 已落库 data/etf_premium.duckdb（{len(rows)} 行）")
    else:
        print("  ⚠️ 落库失败（缺 duckdb？），仅打印不落库")

    # 折价榜（premium 最小=折价最深）与溢价榜
    ranked = sorted([r for r in rows if r[5] is not None], key=lambda x: x[5])
    if not ranked:
        return 0

    def _show(title, items):
        print(f"\n  {title}")
        print("  " + _pad("代码", 7) + _pad("名称", 20) + _pad("现价", 8, True)
              + _pad("净值", 8, True) + _pad("折溢价", 9, True))
        for code, td, name, price, nav, prem in items:
            print("  " + _pad(code, 7) + _pad(name[:9], 20)
                  + _pad(f"{price:.3f}", 8, True) + _pad(f"{nav:.4f}", 8, True)
                  + _pad(f"{prem:+.2f}%", 9, True))

    n = max(1, top)
    disc = [r for r in ranked if r[5] < 0]
    prem = [r for r in ranked if r[5] > 0]
    if disc:
        _show(f"折价最深 TOP{min(n, len(disc))}（可关注溢价回归/套利，注意流动性）", disc[:n])
    else:
        print(f"\n  折价最深：当前无折价 ETF（全市场最小折溢价 {ranked[0][5]:+.2f}%）")
    if prem:
        _show(f"溢价最高 TOP{min(n, len(prem))}（追高需谨慎）", list(reversed(prem[-n:])))
    else:
        print(f"\n  溢价最高：当前无溢价 ETF（全市场最大折溢价 {ranked[-1][5]:+.2f}%）")

    big = [r for r in ranked if abs(r[5]) >= 1.0]
    print(f"\n  |折溢价|≥1% 的 ETF 共 {len(big)} 只（>1% 通常有套利/回归空间，但需看流动性/申赎状态）")
    print("  ⚠️ 盘后口径：当日净值发布后（约 22:00 稳妥）同日可比；盘中净值是 T-1，混算会失真。")
    return 0


def cmd_holdings() -> int:
    print("=" * 96)
    print("持仓 ETF 全景（折溢价 + 估值分位 + 五档资金流）")
    print("=" * 96)

    etfs = _read_holdings_etfs()
    if not etfs:
        print("❌ holdings.csv 未找到 ETF")
        return 1

    nav_map = _load_ths_nav()

    # 妙想（估值分位 + 五档资金流），无 key 时降级只显示折溢价
    mx = None
    try:
        from app.config import Config
        from app.miaoxiang import MXClient
        cfg = Config(_ROOT / "watchlist_config.json")
        if cfg.mx_apikeys:
            mx = MXClient(cfg.mx_apikeys)
    except Exception:
        mx = None
    helpers = _load_screen_helpers() if mx is not None else None

    # 五档资金流 + 估值分位：妙想逐只查（并发会被限流返回空，故串行 + 失败重试一次）
    flows: dict = {}
    vals: dict = {}
    if mx is not None:
        import time
        print(f"  妙想：查 {len(etfs)} 只 ETF 的五档资金流 + 跟踪指数估值分位（串行较慢，请稍候）...\n")
        for e in etfs:
            fl = None
            for _ in range(3):  # 妙想偶发返回空（限流/抖动），重试最多 3 次
                fl = _five_tier_flow(mx, e["code"], e["name"])
                if fl is not None:
                    break
                time.sleep(0.7)
            flows[e["code"]] = fl
            vals[e["code"]] = _valuation_pct(mx, helpers, e["code"], e["name"])
            time.sleep(0.3)

    # 打印
    hdr = (f"  {_pad('代码', 7)}{_pad('名称', 18)}{_pad('折溢价', 9, True)}"
           f"{_pad('估值分位', 9, True)}  {_pad('主力', 8, True)}{_pad('超大', 8, True)}"
           f"{_pad('大', 8, True)}{_pad('中', 8, True)}{_pad('小', 8, True)}  "
           f"{_pad('资金流日', 10)}{_pad('净值日', 10)}")
    print(hdr)
    print("  " + "-" * 104)

    def _yi(v):
        return f"{v/1e8:+.2f}" if v is not None else "  --"

    for e in etfs:
        code, name = e["code"], e["name"]
        cdate, close = _local_close(code, e["market"])
        nav_info = nav_map.get(code)
        nav = nav_info["nav"] if nav_info else None
        nav_date = nav_info["date"] if nav_info else ""
        prem = _premium_pct(close, nav)
        # 收盘日与净值日不一致 → 折溢价不可同日比，标注为滞后参考
        stale = cdate and nav_date and cdate.replace("-", "") != nav_date

        prem_s = f"{prem:+.2f}%" if prem is not None else "  --"
        if stale:
            prem_s = prem_s + "*"
        val = vals.get(code)
        val_s = f"{val:.1f}" if val is not None else "  --"
        fl = flows.get(code) or {}
        flow_date = fl.get("date") or "  --"
        cells = "".join(_pad(_yi(fl.get(k)), 8, True) for k in ("main", "super", "large", "medium", "small"))
        print(f"  {_pad(code, 7)}{_pad(name[:8], 18)}{_pad(prem_s, 9, True)}{_pad(val_s, 9, True)}  "
              f"{cells}  {_pad(flow_date, 10)}{_pad(nav_date, 10)}")

    print("  " + "-" * 104)
    print("  折溢价=收盘价 vs 同花顺官方单位净值（同日精确；带 * 表示本地收盘日≠净值日，滞后参考）")
    print("  估值分位=跟踪指数「3年市盈率」历史分位（越低越便宜；— = 指数未识别或无 MX_APIKEY）")
    if any(e["code"] == "589720" for e in etfs):
        print("  注：589720 科创创新药精确指数妙想不识别，估值分位用中证生物医药(930726)近似代参考")
    print("  资金流=妙想五档净流入（单位：亿元，+流入/-流出，主力=超大+大；资金流日=该数据所属交易日，非当日注记）")
    if any(e["code"] in _VALUATION_DISABLED for e in etfs):
        print("  注：588200/588710 等科创芯片类指数妙想查不到 PE 历史百分位，估值分位显示 —（不用国证芯片近似，避免误判）")
    if mx is None:
        print("  ⚠️ 未配置 MX_APIKEY：估值分位/五档资金流未查，仅显示折溢价")
    return 0


def main() -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd = argv[0].lower()
    if cmd == "sync":
        top = 10
        if "--top" in argv:
            try:
                top = max(1, int(argv[argv.index("--top") + 1]))
            except (ValueError, IndexError):
                top = 10
        return cmd_sync(top)
    if cmd == "holdings":
        return cmd_holdings()
    print(f"未知子命令: {cmd}（支持 sync / holdings）")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
