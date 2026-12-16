"""腾讯分笔（3 秒快照）重算当日 1 分钟五档资金流 —— 东财 fflow 被封时的降级源。

东财 `fflow/kline/get` 是 IP 级封禁且无等价免费替代；腾讯分笔接口
`http://stock.gtimg.cn/data/index.php?appn=detail&action=data&c=sh588200&p=N`
返回**当日** 09:25 起的 3 秒快照明细（每页 70 条，字段：序号/时间/价/涨跌/量/额/性质 B|S|M），
股票 + 场内 ETF 均可用、无需 key。按成交额分档累计可重建「开盘至今每分钟五档净流入」：

    超大单 ≥ 100 万  大单 ≥ 20 万  中单 ≥ 4 万  其余小单
    方向：B 计正、S 计负、M（中性盘）不计入净额（但计入累计成交额作净占比分母）

**口径警告**：3 秒快照会把 3 秒内的多笔小单合并成一笔「超大单/大单」，与东财 L2 逐笔
口径差异很大（实测 588200 东财主力 +0.37 亿 vs 本重算 +1.9 亿；000333 东财 -1.21 亿
vs 本重算 +1.36 亿，符号都可相反）。故本模块产出只作「形态 / 转向 / 峰谷」降级参考，
落库时 source 记为 "tencent_tick"，**不得与东财（eastmoney）行混算或横比数值**。

限制：
  - 仅当日（无历史；`action=download&d=` 历史已返回「暂无数据」）；
  - 每只约 30~70 次分页请求（全天 ~4800 条 3 秒快照），耗时 ~5~40s（复用连接）；
  - 分钟标注与东财一致按「结束时刻」：09:30（含盘前竞价）→ 09:31，13:00 → 13:01，
    11:30 / 15:00 收盘归并到 11:30 / 15:00。
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime
from typing import Optional

_TICK_URL = "http://stock.gtimg.cn/data/index.php"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://gu.qq.com/",
}
_MAX_PAGES = 120  # 全天约 70 页，留余量

# 五档分档阈值（元）—— 与新浪实时五档口径接近（东财逐笔另有成交量兜底条件）
_SUPER_MIN = 1_000_000.0
_LARGE_MIN = 200_000.0
_MEDIUM_MIN = 40_000.0


def _tencent_prefix(code: str, market: str = "SH") -> Optional[str]:
    """6 位代码 → 腾讯市场前缀（sh/sz/bj）；港股/非法代码返回 None。"""
    c = str(code).strip()
    if len(c) != 6 or not c.isdigit():
        return None
    m = (market or "").upper()
    if m in ("SH", "SZ", "BJ"):
        return m.lower()
    if c.startswith(("6", "9", "5")):
        return "sh"
    return "sz" if c.startswith(("0", "1", "2", "3")) else "bj"


def parse_timeline_date(text: str) -> Optional[date]:
    """解析 `action=timeline` 返回的日期：`v_detail_time_sh588200=[20261216,"..."]`。"""
    m = re.search(r"=\[\s*(\d{8})\s*,", str(text or ""))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def parse_tick_page(text: str) -> list[dict]:
    """解析一页 `action=data` 分笔响应，返回 tick 列表（纯函数）。

    响应形如：`v_detail_data_sh588200=[0,"0/09:25:00/0.907/-0.001/96130/8718991/S|..."]`
    每条：序号 / 时间 / 价格 / 涨跌 / 成交量 / 成交额 / 性质(B买盘 S卖盘 M中性盘)。
    """
    s = str(text or "")
    m = re.search(r'"(.*)"', s, flags=re.S)
    if not m:
        return []
    out: list[dict] = []
    for part in m.group(1).split("|"):
        f = part.split("/")
        if len(f) < 7:
            continue
        try:
            out.append({
                "idx": int(f[0]),
                "time": f[1],
                "price": float(f[2]),
                "volume": abs(float(f[4])),
                "amount": abs(float(f[5])),
                "kind": f[6].strip().upper(),
            })
        except (ValueError, TypeError):
            continue
    return out


def minute_label(hms: str) -> Optional[int]:
    """把 tick 时间 `HH:MM:SS` 映射为东财风格分钟标注（返回当日分钟数，结束时刻标注）。"""
    try:
        h, m = int(hms[0:2]), int(hms[3:5])
    except (ValueError, TypeError, IndexError):
        return None
    total = h * 60 + m
    if total <= 9 * 60 + 30:
        return 9 * 60 + 31      # 盘前竞价 + 09:30 分钟 → 09:31
    if total == 11 * 60 + 30:
        return 11 * 60 + 30     # 上午最后一条（11:30:00）
    if total >= 15 * 60:
        return 15 * 60          # 收盘竞价归到 15:00
    if 11 * 60 + 30 < total < 13 * 60:
        return 13 * 60 + 1      # 午休不应有成交，异常值归到 13:01
    return total + 1            # 结束时刻标注：09:31 的成交 → 09:32


def _tier(amount: float) -> str:
    if amount >= _SUPER_MIN:
        return "super_large"
    if amount >= _LARGE_MIN:
        return "large"
    if amount >= _MEDIUM_MIN:
        return "medium"
    return "small"


def aggregate_ticks_to_series(ticks: list[dict], day: date) -> list[dict]:
    """tick 列表 → 1 分钟累计五档净流入序列（纯函数，字段与东财 fflow 序列对齐）。"""
    delta: dict[int, dict[str, float]] = defaultdict(
        lambda: {"super_large": 0.0, "large": 0.0, "medium": 0.0, "small": 0.0, "amount": 0.0}
    )
    for t in ticks:
        lm = minute_label(t.get("time") or "")
        if lm is None:
            continue
        amt = t.get("amount") or 0.0
        b = delta[lm]
        b["amount"] += amt
        kind = t.get("kind") or ""
        if kind not in ("B", "S"):
            continue  # 中性盘不进净额
        sign = 1.0 if kind == "B" else -1.0
        b[_tier(amt)] += sign * amt

    cum = {"super_large": 0.0, "large": 0.0, "medium": 0.0, "small": 0.0}
    cum_amt = 0.0
    out: list[dict] = []
    for lm in sorted(delta):
        b = delta[lm]
        for k in cum:
            cum[k] += b[k]
        cum_amt += b["amount"]
        main = cum["super_large"] + cum["large"]

        def _pct(v: float) -> Optional[float]:
            return (v / cum_amt * 100) if cum_amt else None

        out.append({
            "ts": datetime(day.year, day.month, day.day, lm // 60, lm % 60),
            "main": main,
            "small": cum["small"],
            "medium": cum["medium"],
            "large": cum["large"],
            "super_large": cum["super_large"],
            "main_pct": _pct(main),
            "small_pct": _pct(cum["small"]),
            "medium_pct": _pct(cum["medium"]),
            "large_pct": _pct(cum["large"]),
            "super_large_pct": _pct(cum["super_large"]),
        })
    return out


def fetch_tencent_ticks(code: str, market: str = "SH", timeout: float = 8.0,
                        max_pages: int = _MAX_PAGES) -> Optional[list[dict]]:
    """拉取当日腾讯分笔（3 秒快照）全量列表；非当日/无数据返回 None。

    先用 `action=timeline` 校验数据日期 == 今日（节假日/周末该接口会返回上一交易日，
    必须拦截，避免把旧数据当今日写入），再逐页 `action=data&p=N`。
    """
    prefix = _tencent_prefix(code, market)
    if prefix is None:
        return None
    sym = f"{prefix}{code}"
    try:
        import requests
    except Exception:
        return None
    sess = requests.Session()
    sess.headers.update(_HEADERS)
    try:
        r = sess.get(_TICK_URL, params={"appn": "detail", "action": "timeline", "c": sym},
                     timeout=timeout)
        if r.status_code != 200:
            return None
        data_day = parse_timeline_date(r.text)
        if data_day != date.today():
            return None

        ticks: list[dict] = []
        seen: set[int] = set()
        for page in range(max_pages):
            r = sess.get(_TICK_URL, params={"appn": "detail", "action": "data",
                                            "c": sym, "p": page},
                         timeout=timeout)
            if r.status_code != 200:
                break
            rows = parse_tick_page(r.text)
            if not rows:
                break
            new = 0
            for t in rows:
                if t["idx"] in seen:
                    continue
                seen.add(t["idx"])
                ticks.append(t)
                new += 1
            if new == 0:
                break
        return ticks or None
    except Exception:
        return None
    finally:
        try:
            sess.close()
        except Exception:
            pass


def fetch_fund_flow_intraday_series_tencent(code: str, market: str = "SH",
                                            timeout: float = 8.0,
                                            max_pages: int = _MAX_PAGES) -> Optional[list[dict]]:
    """腾讯分笔重算的当日 1 分钟五档序列（与 fetch_fund_flow_intraday_series 同结构）。

    返回 None：港股 / 非当日 / 无成交 / 网络失败。落库时 source 必须记 "tencent_tick"。
    """
    ticks = fetch_tencent_ticks(code, market, timeout=timeout, max_pages=max_pages)
    if not ticks:
        return None
    series = aggregate_ticks_to_series(ticks, date.today())
    return series or None
