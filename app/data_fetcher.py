"""
数据获取模块 —— 新浪财经实时行情 + 北向资金
"""

from __future__ import annotations
import csv
import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from datetime import datetime
from app.models import Quote, WatchItem, MARKET_PREFIX, NorthFlowData, MarketNews, MarketBreadth, FundFlowDetail, SectorBoard, SectorFundFlow, MarginData, StockMarginData
from app.config import Config
from app.utils import log
from app.http_client import sina_client, eastmoney_client
from app.helpers import _detect_market
from app.flow_source_router import get_flow_router

# ============================================================
# 常量
# ============================================================

SINA_API = "https://hq.sinajs.cn/list="
NORTH_FLOW_API = "https://push2.eastmoney.com/api/qt/kamt.kline/get"
STOCK_FLOW_API = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
STOCK_FLOW_DAILY_API = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
# 实时资金流子域：push2 常被反爬断连(RemoteDisconnected)，优先 push2delay，失败回退 push2
STOCK_FLOW_HOSTS = (
    "https://push2delay.eastmoney.com/api/qt/stock/fflow/kline/get",
    "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get",
)
# 新浪实时五档资金流（股票+ETF 均可用、单请求、无 key；口径=3 秒快照法，≠东财 L2 逐笔）
SINA_FLOW_REALTIME_API = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "MoneyFlow.ssi_ssfx_flzjtj"
)
_SINA_FLOW_INTERVAL = 180  # 盘中新浪实时兜底轮询间隔（秒）
TENCENT_API = "https://qt.gtimg.cn/q="

# 资金流主源 pre-flight（开盘后固定参照标的探测东财）：
#  - 开盘前/开盘初期东财无当日分钟数据，空 klines 不能算「被封」，故 PE_DEFAULT_HM 之前不探测、
#    不累计失败（避免 09:10~09:25 把东财误判为不可用、导致整日降级）；
#  - 参照标的取高流动性 510300（沪深300ETF，个股/ETF 同一 fflow 接口）；多抽（覆盖 push2delay
#    与 push2 两个 host）任一成功即判可用，全失败才降级（东财按请求随机失败，单次成败不可信）。
FLOW_PREFLIGHT_HM = 9 * 60 + 35
FLOW_PROBE_CODE = "510300"
FLOW_PROBE_MARKET = "SH"
FLOW_PREFLIGHT_ATTEMPTS = 2
_ROOT_DIR = Path(__file__).resolve().parent.parent


# ============================================================
# 新浪财经实时行情
# ============================================================

def _build_sina_codes(items: list[WatchItem]) -> str:
    """构建新浪财经 API 的代码列表 (sh510300,sz159915,...)"""
    codes = []
    for item in items:
        prefix = MARKET_PREFIX.get(item.market, "sh")
        codes.append(f"{prefix}{item.code}")
    return ",".join(codes)


def _parse_float(val: str | None) -> Optional[float]:
    """安全解析浮点数"""
    if val is None:
        return None
    val = str(val).strip()
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _parse_sina_quote(item: WatchItem, fields: list[str]) -> Optional[Quote]:
    """将新浪实时行情的一行字段解析为 Quote（A 股 / 港股两套字段序）。

    A 股字段序（32 字段）：名称,今开,昨收,现价,最高,最低,...,成交量(fields[8]),成交额(fields[9])
    港股字段序（19 字段）：英文名,中文名,今开,昨收,最高,最低,现价,涨跌额,涨跌幅,买一,卖一,
                          成交额(fields[11]),成交量(fields[12])  —— 成交额/成交量与 A 股顺序相反。
    """
    is_hk = item.market == "HK"

    if is_hk:
        # 港股仅 19 字段，长度不足 13 视为无效
        if len(fields) < 13:
            return None
        name = fields[1].strip() or fields[0].strip() or ""
        open_ = _parse_float(fields[2])
        pre_close = _parse_float(fields[3])
        high = _parse_float(fields[4])
        low = _parse_float(fields[5])
        price = _parse_float(fields[6])
        vol_val = _parse_float(fields[12])
        amt_val = _parse_float(fields[11])
    else:
        if len(fields) < 32:
            return None
        name = fields[0].strip() if fields[0] else ""
        open_ = _parse_float(fields[1])
        pre_close = _parse_float(fields[2])
        price = _parse_float(fields[3])
        high = _parse_float(fields[4])
        low = _parse_float(fields[5])
        vol_val = _parse_float(fields[8])
        amt_val = _parse_float(fields[9])

    change_amt: Optional[float] = None
    change_pct: Optional[float] = None
    if price is not None and pre_close is not None and pre_close != 0:
        change_amt = round(price - pre_close, 3)
        change_pct = round((price - pre_close) / pre_close * 100, 2)

    amplitude: Optional[float] = None
    if high is not None and low is not None and pre_close is not None and pre_close != 0:
        amplitude = round((high - low) / pre_close * 100, 2)

    # 分时均价（黄线）= 成交额 / 成交量
    avg_price: Optional[float] = None
    if vol_val and amt_val and vol_val > 0:
        avg_price = round(amt_val / vol_val, 3)

    return Quote(
        code=item.code,
        name=name,
        type=item.type,
        price=price,
        change_pct=change_pct,
        change_amt=change_amt,
        pre_close=pre_close,
        open=open_,
        high=high,
        low=low,
        volume=vol_val,
        amount=amt_val,
        amplitude=amplitude,
        avg_price=avg_price,
        # 量比/换手率由腾讯补充（港股无该口径，保持 None）
        turnover_rate=None,
        volume_ratio=None,
    )


def fetch_quotes(items: list[WatchItem]) -> list[Quote]:
    """批量获取实时行情（沪深/港股走新浪+腾讯；北交所走同花顺快照）。

    北交所（BJ）920/43/83/87 号段新浪与腾讯均不覆盖，单独走同花顺
    `fetch_snapshot` 兜底；其余标的（沪深/港股/ETF）行为不变。
    """
    if not items:
        return []
    bj_items = [it for it in items if it.market == "BJ"]
    other_items = [it for it in items if it.market != "BJ"]
    results = _fetch_quotes_hithink(bj_items) if bj_items else []
    if other_items:
        results.extend(_fetch_quotes_sina(other_items))
    return results


def _fetch_quotes_sina(items: list[WatchItem]) -> list[Quote]:
    """新浪财经 + 腾讯财经量比/换手率的沪深/港股行情主路径。"""
    if not items:
        return []

    sina_codes = _build_sina_codes(items)
    url = f"{SINA_API}{sina_codes}"

    resp = sina_client.get(url)
    if resp is None:
        log.warning("新浪财经API请求失败，尝试同花顺兜底...")
        return _fetch_quotes_hithink(items)

    try:
        resp.encoding = "gbk"
        text = resp.text.strip()

        if not text:
            log.warning("新浪财经返回空数据，尝试同花顺兜底...")
            return _fetch_quotes_hithink(items)

        results: list[Quote] = []
        lines = text.strip().split("\n")

        for i, line in enumerate(lines):
            if i >= len(items):
                break

            match = re.search(r'"(.*)"', line)
            if not match:
                continue

            fields = match.group(1).split(",")
            item = items[i]

            quote = _parse_sina_quote(item, fields)
            if quote is None:
                continue
            results.append(quote)

        # 从腾讯财经补充量比和换手率（港股无腾讯量比/换手率口径，跳过）
        try:
            tencent_data = fetch_tencent_data([it for it in items if it.market != "HK"])
            code_map = {q.code: q for q in results}
            for code, data in tencent_data.items():
                if code in code_map:
                    q = code_map[code]
                    if data.get("volume_ratio") is not None:
                        q.volume_ratio = data["volume_ratio"]
                    if data.get("turnover_rate") is not None:
                        q.turnover_rate = data["turnover_rate"]
                    if data.get("bid_volume") is not None:
                        q.bid_volume = data["bid_volume"]
                    if data.get("ask_volume") is not None:
                        q.ask_volume = data["ask_volume"]
                    if data.get("bid_ask_ratio") is not None:
                        q.bid_ask_ratio = data["bid_ask_ratio"]
                    if data.get("bid_ask_diff") is not None:
                        q.bid_ask_diff = data["bid_ask_diff"]
        except Exception:
            pass  # 腾讯API失败时忽略，不影响主流程

        return results

    except Exception as e:
        log.error(f"数据解析异常: {e}，尝试同花顺兜底...")
        return _fetch_quotes_hithink(items)


def _fetch_quotes_hithink(items: list[WatchItem]) -> list[Quote]:
    """同花顺兜底：批量实时快照映射为 Quote（新浪失败时调用）。

    THS snapshot 无 name/turnover_rate/volume_ratio/pe/pb，name 从 WatchItem 取，
    其余留 None，与新浪主路径行为一致。
    """
    from app import hithink

    thscodes = [hithink.thscode(it.code, it.market) for it in items]
    snap = hithink.fetch_snapshot(thscodes)
    if not snap:
        return []

    results: list[Quote] = []
    for item in items:
        it = snap.get(str(item.code))
        if not it:
            continue

        price = _parse_float(it.get("last_price"))
        pre_close = _parse_float(it.get("prev_price"))
        high = _parse_float(it.get("high_price"))
        low = _parse_float(it.get("low_price"))
        change_pct = _parse_float(it.get("price_change_ratio_pct"))
        change_amt = _parse_float(it.get("price_change"))
        if change_pct is not None:
            change_pct = round(change_pct, 2)
        if change_amt is not None:
            change_amt = round(change_amt, 3)

        amplitude: Optional[float] = None
        if high is not None and low is not None and pre_close is not None and pre_close != 0:
            amplitude = round((high - low) / pre_close * 100, 2)

        vol_val = _parse_float(it.get("volume"))
        amt_val = _parse_float(it.get("turnover"))
        avg_price: Optional[float] = None
        if vol_val and amt_val and vol_val > 0:
            avg_price = round(amt_val / vol_val, 3)

        results.append(Quote(
            code=item.code,
            name=item.name,
            type=item.type,
            price=price,
            change_pct=change_pct,
            change_amt=change_amt,
            pre_close=pre_close,
            open=_parse_float(it.get("open_price")),
            high=high,
            low=low,
            volume=vol_val,
            amount=amt_val,
            amplitude=amplitude,
            avg_price=avg_price,
            turnover_rate=None,
            volume_ratio=None,
        ))

    return results


# ============================================================
# 腾讯财经数据源（量比、换手率）
# ============================================================

def _build_tencent_codes(items: list[WatchItem]) -> str:
    """构建腾讯财经API的代码列表 (sh510300,sz159915,...)"""
    codes = []
    for item in items:
        prefix = MARKET_PREFIX.get(item.market, "sh")
        codes.append(f"{prefix}{item.code}")
    return ",".join(codes)


def fetch_tencent_data(items: list[WatchItem]) -> dict[str, dict[str, Optional[float]]]:
    """从腾讯财经API获取量比和换手率

    Returns:
        {code: {volume_ratio: x, turnover_rate: y}}
    """
    if not items:
        return {}

    tencent_codes = _build_tencent_codes(items)
    url = f"{TENCENT_API}{tencent_codes}"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://stockapp.finance.qq.com/",
    }

    try:
        resp = sina_client._session.get(url, headers=headers, timeout=10)
        if resp is None:
            return {}
        resp.encoding = "gbk"
        text = resp.text.strip()
    except Exception:
        return {}

    result: dict[str, dict[str, Optional[float]]] = {}

    try:
        import re
        lines = text.strip().split("\n")

        for i, line in enumerate(lines):
            if i >= len(items):
                break

            match = re.search(r'="(.*)"', line)
            if not match:
                continue

            fields = match.group(1).split('~')
            if len(fields) < 50:
                continue

            code = items[i].code

            # 换手率在 fields[38]，量比在 fields[49]
            # 外盘（主动买入）在 fields[7]，内盘（主动卖出）在 fields[8]
            # （fields[6] 是成交量，外盘+内盘=成交量，已交叉验证）
            # 委比在 fields[74]（百分比，五档盘口委买-委卖占比）
            # 委差在 fields[50]（委买-委卖，单位手）
            # 现价在 fields[3]，昨收在 fields[4]，涨跌幅% 在 fields[32]，成交额(万元) 在 fields[37]
            turnover = _parse_float(fields[38]) if len(fields) > 38 else None
            volume_ratio = _parse_float(fields[49]) if len(fields) > 49 else None
            bid_volume = _parse_float(fields[7]) if len(fields) > 7 else None
            ask_volume = _parse_float(fields[8]) if len(fields) > 8 else None
            bid_ask_ratio = _parse_float(fields[74]) if len(fields) > 74 and fields[74] else None
            bid_ask_diff = _parse_float(fields[50]) if len(fields) > 50 and fields[50] else None
            price = _parse_float(fields[3]) if len(fields) > 3 else None
            pre_close = _parse_float(fields[4]) if len(fields) > 4 else None
            change_pct = _parse_float(fields[32]) if len(fields) > 32 else None
            amount = _parse_float(fields[37]) if len(fields) > 37 else None  # 成交额（万元）

            result[code] = {
                "volume_ratio": volume_ratio,
                "turnover_rate": turnover,
                "bid_volume": bid_volume,
                "ask_volume": ask_volume,
                "bid_ask_ratio": bid_ask_ratio,
                "bid_ask_diff": bid_ask_diff,
                "price": price,
                "pre_close": pre_close,
                "change_pct": change_pct,
                "amount": amount,
            }

        return result

    except Exception as e:
        log.warning(f"腾讯财经数据解析异常: {e}")
        return {}


def fetch_turnover_map(codes: list[str], batch_size: int = 50) -> dict[str, float]:
    """批量获取换手率 {code: turnover_rate(%)}（腾讯财经，实时/最近收盘）。

    换手率需流通股本，新浪日 K 线只有成交量、无换手率，故走腾讯批量接口补。
    大池子分片请求，避免单次 URL 过长；单只失败/无数据跳过。
    """
    result: dict[str, float] = {}
    if not codes:
        return result
    seen: set[str] = set()
    uniq: list[str] = []
    for c in codes:
        c = str(c).zfill(6)
        if c and c not in seen:
            seen.add(c)
            uniq.append(c)
    for i in range(0, len(uniq), batch_size):
        chunk = uniq[i:i + batch_size]
        items = [WatchItem(code=c, market=_detect_market(c)) for c in chunk]
        try:
            data = fetch_tencent_data(items)
        except Exception:
            data = {}
        for c, d in data.items():
            if d and d.get("turnover_rate") is not None:
                result[c] = d["turnover_rate"]
    return result


# ============================================================
# 个股资金流（东方财富）
# ============================================================

def _get_secid(code: str, market: str) -> str:
    """将股票代码转换为东方财富 secid

    上海市场 secid=1.{code}，深圳市场 secid=0.{code}
    """
    prefix = "1" if market.upper() == "SH" else "0"
    return f"{prefix}.{code}"


def fetch_main_net_inflow(code: str, market: str = "SH") -> Optional[float]:
    """获取个股主力净流入（元）

    Args:
        code: 股票代码
        market: 市场标识 (SH/SZ)

    Returns:
        主力净流入金额（元），失败返回 None（静默失败，不记录日志）
    """
    secid = _get_secid(code, market)
    # lmt=1 只取最新一条数据，klt=1 为1分钟粒度
    url = (f"{STOCK_FLOW_API}?secid={secid}"
           f"&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
           f"&lmt=1&klt=1")

    import requests
    try:
        resp = requests.get(url, timeout=3, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://data.eastmoney.com/",
        })
        if resp.status_code != 200:
            return None
        data = resp.json()
        if data.get("data") is None:
            return None
        # 数据在 klines 数组中，取最后一条的 f52（主力净流入）
        klines = data["data"].get("klines")
        if klines and len(klines) > 0:
            last = klines[-1].split(",")
            if len(last) > 1:
                return _parse_float(last[1])
        # 兼容旧格式：直接取顶层 f52
        return _parse_float(data["data"].get("f52"))
    except Exception:
        pass  # 静默失败，走新浪兜底

    # 东方财富断连，回退到新浪（实时五档优先，日频仅作非实时时段兜底）
    sina_flow = _fetch_fund_flow_sina_realtime(code, market)
    if sina_flow is None:
        sina_flow = _fetch_fund_flow_sina_daily(code, market)
    return sina_flow.main_net if sina_flow else None


_STOCK_FLOW_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"


def fetch_fund_flow_intraday_series(code: str, market: str = "SH",
                                    retries: int = 1,
                                    timeout: float = 8.0) -> Optional[list[dict]]:
    """拉取当日 1 分钟粒度资金流累计序列（东财 fflow kline：klt=1 + lmt=0）

    一次请求即可拿到开盘至今**每一分钟**的 5 档累计净流入，用于回补盘中时序——
    盯盘落库约 15 分钟才有一档（东财封禁时还更稀），此处直接补齐到分钟级。

    东财该接口的 f52-f61 语义：f52 主力、f53 小单、f54 中单、f55 大单、f56 超大单，
    f57-f61 为对应净占比(%)。交易时段返回当日实时累计值，收盘后返回当日完整序列。

    每项:
        {"ts": datetime, "main": 元, "small": 元, "medium": 元, "large": 元,
         "super_large": 元, "main_pct": %, "small_pct": %, "medium_pct": %,
         "large_pct": %, "super_large_pct": %}

    仅保留当日分钟线（节假日/停牌回放的非当日数据一律丢弃）；push2delay/push2
    有 IP 级间歇封禁（RemoteDisconnected），两个 host 都失败时返回 None（静默）。

    Args:
        code: 股票/场内 ETF 代码
        market: 市场标识 (SH/SZ)
        retries: 每个 host 的重试次数（盯盘主循环用 0 快速失败，skill 可给 1~2）。
                 连接异常和「HTTP 200 但 klines 为空」都会消耗重试次数——东财对同一
                 IP 是按请求随机断连/返回空的，单次请求成败约五五开，不重试会误判为无数据。
        timeout: 单次请求超时（秒）

    Returns:
        按时间升序的分钟序列；无数据/失败返回 None
    """
    if _is_hk(code, market):
        return None
    # 当日粘性主源：东财已被判「今日不可用」→ 不再探测（统一由 router 状态驱动）
    try:
        if get_flow_router().is_eastmoney_demoted():
            return None
    except Exception:
        pass
    secid = _get_secid(code, market)
    import requests
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://data.eastmoney.com/",
    }
    today = datetime.now().strftime("%Y-%m-%d")

    for host in STOCK_FLOW_HOSTS:
        url = (f"{host}?secid={secid}"
               f"&fields1=f1,f2,f3&fields2={_STOCK_FLOW_FIELDS2}"
               f"&lmt=0&klt=1")
        for attempt in range(retries + 1):
            resp = None
            try:
                resp = requests.get(url, timeout=timeout, headers=headers)
            except Exception:
                # 东财 push2 间歇性断连（RemoteDisconnected），退避重试后再换 host
                if attempt >= retries:
                    break
                time.sleep(1.0 * (attempt + 1) + random.random())
                continue

            if resp.status_code != 200:
                if attempt >= retries:
                    break
                time.sleep(0.8 * (attempt + 1) + random.random())
                continue

            try:
                data = resp.json().get("data")
            except Exception:
                data = None
            klines = (data or {}).get("klines")
            if not klines:
                # 东财限频时常见「连接正常但 data/klines 为空」。旧实现对空结果
                # 直接换 host、两次都空就整条序列丢失，落库退化成一两个点；
                # 空结果同样属于随机失败，必须退避重试。
                if attempt >= retries:
                    break
                time.sleep(0.8 * (attempt + 1) + random.random())
                continue

            out: list[dict] = []
            for line in klines:
                parts = str(line).split(",")
                if len(parts) < 6 or not parts[0].startswith(today):
                    continue
                try:
                    ts = datetime.strptime(parts[0], "%Y-%m-%d %H:%M")
                except ValueError:
                    continue
                out.append({
                    "ts": ts,
                    "main": _parse_float(parts[1]),
                    "small": _parse_float(parts[2]),
                    "medium": _parse_float(parts[3]),
                    "large": _parse_float(parts[4]),
                    "super_large": _parse_float(parts[5]),
                    "main_pct": _parse_float(parts[6]) if len(parts) > 6 else None,
                    "small_pct": _parse_float(parts[7]) if len(parts) > 7 else None,
                    "medium_pct": _parse_float(parts[8]) if len(parts) > 8 else None,
                    "large_pct": _parse_float(parts[9]) if len(parts) > 9 else None,
                    "super_large_pct": _parse_float(parts[10]) if len(parts) > 10 else None,
                })
            if out:
                return out
            if attempt >= retries:
                break
            time.sleep(0.5 + random.random())

    return None


def fund_flow_detail_from_series(series: Optional[list[dict]]) -> Optional[FundFlowDetail]:
    """把 1 分钟资金流序列的最后一条转成 FundFlowDetail（当日累计值）。"""
    if not series:
        return None
    last = series[-1]
    flow = FundFlowDetail(
        main_net=last.get("main"),
        small_net=last.get("small"),
        medium_net=last.get("medium"),
        large_net=last.get("large"),
        super_large_net=last.get("super_large"),
        main_pct=last.get("main_pct"),
        small_pct=last.get("small_pct"),
        medium_pct=last.get("medium_pct"),
        large_pct=last.get("large_pct"),
        super_large_pct=last.get("super_large_pct"),
    )
    if flow.main_net is None and flow.super_large_net is None:
        return None
    return flow


def _fetch_fund_flow_minute(code: str, market: str = "SH",
                            retries: int = 1) -> Optional[FundFlowDetail]:
    """获取个股当日实时资金流向明细（klt=1 分钟级序列的最后一根）

    交易时段返回当日实时累计值，收盘后返回当日收盘值（含全部 5 档分类）。
    相比日线 daykline（klt=101 只含已收盘交易日，交易时段会返回上一交易日数据），
    分钟级接口是「当日实时资金流」的正确数据源。

    retries 透传给序列抓取：盯盘主循环已先试过两次序列，回退到本函数时给 0
    以控制单个标的的请求数，避免封禁窗口里空转。
    """
    return fund_flow_detail_from_series(
        fetch_fund_flow_intraday_series(code, market, retries=retries)
    )


def _is_hk(code: str, market: str = "") -> bool:
    """港股判定：market 显式 HK，或 5 位代码（A 股/北交所均为 6 位）。"""
    return market == "HK" or len(str(code).strip()) == 5


def fetch_fund_flow_detail(code: str, market: str = "SH",
                           minute_retries: int = 1,
                           include_sina_rt: bool = True) -> Optional[FundFlowDetail]:
    """获取个股当日资金流向明细（超大单/大单/中单/小单）

    数据源优先级：
    1. 分钟级 fflow/kline/get（klt=1）—— 当日实时累计值，交易时段/收盘后均返回当日数据；
    2. 日线 fflow/daykline/get（klt=101）—— 仅含已收盘交易日，作为分钟级失败时的兜底；
    3. 新浪实时五档（`include_sina_rt=True` 时）—— 东财全失败时的实时兜底，source=sina_rt，
       口径为 3 秒快照法、与东财逐笔不同，仅作降级参考。
       盯盘主链（enrich/BackgroundDataCache）会传 False，把妙想（东财口径）排在它前面。

    每条格式：日期,f52(主力),f53(小单),f54(中单),f55(大单),f56(超大单),
              f57(主力占比),f58(小单占比),f59(中单占比),f60(大单占比),f61(超大单占比)

    Args:
        code: 股票代码
        market: 市场标识 (SH/SZ)
        minute_retries: 分钟级接口每个 host 的重试次数（东财空响应/断连都算失败）；
                        盯盘主循环已先抓过序列，传 0 控制单标的请求量。
        include_sina_rt: 东财全失败后是否回退新浪实时五档（口径≠东财，调用方可自行决定顺序）

    Returns:
        FundFlowDetail 或 None（静默失败）
    """
    if _is_hk(code, market):
        log.debug(f"港股 {code} 无个股资金流数据源，跳过")
        return None

    # 当日粘性主源：东财已被判「今日不可用」（降级后不回切）→ 不再探测东财，
    # 直接走当日主源新浪实时（口径≠东财，见 FundFlowDetail.source_label）
    try:
        if get_flow_router().is_eastmoney_demoted():
            return _fetch_fund_flow_sina_realtime(code, market) if include_sina_rt else None
    except Exception:
        pass

    # 优先分钟级实时接口（当日累计，交易时段/收盘后均返回当日数据）
    minute_flow = _fetch_fund_flow_minute(code, market, retries=minute_retries)
    if minute_flow is not None:
        return minute_flow

    # 分钟级接口失败（如限频）时，回退到日线接口（仅已收盘交易日）
    secid = _get_secid(code, market)
    import requests
    url = (f"{STOCK_FLOW_DAILY_API}?secid={secid}"
           f"&fields1=f1,f2,f3,f7"
           f"&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
           f"&lmt=1&klt=101&ut=b2884a393a59ad64002292a3e90d46a5")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://data.eastmoney.com/",
    }
    try:
        # 东财资金流接口易触发限频(RemoteDisconnected)，退避重试 3 次
        resp = None
        for attempt in range(3):
            try:
                resp = requests.get(url, timeout=5, headers=headers)
                break
            except requests.exceptions.RequestException:
                if attempt == 2:
                    raise
                time.sleep(1.5 * (attempt + 1))
        if resp.status_code != 200:
            return None
        data = resp.json().get("data")
        if not data:
            return None

        klines = data.get("klines")
        if not klines or len(klines) == 0:
            return None

        # 解析最后一条 kline: 日期,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61
        parts = klines[-1].split(",")
        if len(parts) < 6:
            return None

        # 日期校验：日线接口只含已收盘交易日，交易时段会返回上一交易日数据。
        # 仅接受当日数据，避免把过期数据当成「今日」展示（否则会误判主力流入/流出方向）。
        if parts[0] != datetime.now().strftime("%Y-%m-%d"):
            return None

        def _pct(i: int) -> Optional[float]:
            """取第 i 列的净占比（%），越界或非法返回 None"""
            return _parse_float(parts[i]) if len(parts) > i else None

        flow = FundFlowDetail(
            main_net=_parse_float(parts[1]) if len(parts) > 1 else None,           # f52 主力净流入
            small_net=_parse_float(parts[2]) if len(parts) > 2 else None,          # f53 小单（散户）
            medium_net=_parse_float(parts[3]) if len(parts) > 3 else None,         # f54 中单
            large_net=_parse_float(parts[4]) if len(parts) > 4 else None,          # f55 大单
            super_large_net=_parse_float(parts[5]) if len(parts) > 5 else None,    # f56 超大单
            # 直接使用东方财富提供的净占比（避免用新浪成交额二次换算造成口径不一致）
            main_pct=_pct(6),          # f57 主力净占比
            small_pct=_pct(7),         # f58 小单净占比
            medium_pct=_pct(8),        # f59 中单净占比
            large_pct=_pct(9),         # f60 大单净占比
            super_large_pct=_pct(10),  # f61 超大单净占比
        )
        if flow.main_net is None and flow.super_large_net is None:
            return None
        return flow
    except Exception:
        pass  # 静默失败，走新浪兜底

    # 东方财富断连，回退到新浪实时五档（口径≠东财；主链调用方常自行把妙想排前面）
    if include_sina_rt:
        return _fetch_fund_flow_sina_realtime(code, market)
    return None


def _flow_today_ready(now: Optional[datetime] = None) -> bool:
    """当日实时资金流是否可取：A 股交易日且已过 09:15（盘前/周末返回 False）。

    新浪实时五档接口不带日期字段，只能靠交易日历 + 时段判断数据是否属于今天，
    避免把上一交易日收盘值当成「今日实时」。日历不可用时按「非周末即交易日」兜底。
    """
    now = now or datetime.now()
    if now.hour * 60 + now.minute < 9 * 60 + 15:
        return False
    try:
        from app.hithink import is_trading_day
        return is_trading_day(now.date())
    except Exception:
        return now.weekday() < 5


def _is_trading_session_now(now: Optional[datetime] = None) -> bool:
    """是否处于 A 股盘中时段（含集合竞价/尾盘缓冲），且当天是交易日。"""
    now = now or datetime.now()
    hm = now.hour * 60 + now.minute
    if not ((9 * 60 + 15 <= hm <= 11 * 60 + 35) or (12 * 60 + 55 <= hm <= 15 * 60 + 5)):
        return False
    return _flow_today_ready(now)


def _now() -> datetime:
    """当前时间（独立函数便于测试注入）。"""
    return datetime.now()


def probe_eastmoney_available(attempts: int = FLOW_PREFLIGHT_ATTEMPTS,
                              sleep_s: float = 0.6) -> tuple[bool, str]:
    """开盘后固定参照标的 pre-flight 探测东财 fflow 是否可用（多抽判定）。

    每次 `fetch_fund_flow_intraday_series(..., retries=0)` 会依次尝试 push2delay 与
    push2 两个 host；共尝试 `attempts` 轮，任一拿到「今日非空分钟序列」即判可用。
    仅用于 09:35 之后（有当日分钟数据）；盘前空数据不可用本函数判定。
    """
    for i in range(max(1, attempts)):
        try:
            series = fetch_fund_flow_intraday_series(
                FLOW_PROBE_CODE, FLOW_PROBE_MARKET, retries=0)
        except Exception:
            series = None
        if series:
            last_ts = series[-1].get("ts")
            return True, f"参照 {FLOW_PROBE_CODE} 第{i + 1}轮成功（{len(series)}点，至{last_ts:%H:%M}）"
        if i + 1 < attempts:
            time.sleep(sleep_s + random.random() * 0.4)
    return False, f"参照 {FLOW_PROBE_CODE} 连续 {attempts} 轮探测失败（push2delay/push2 均无当日数据）"


def _load_show_flow_items() -> list[tuple[str, str, str]]:
    """读 holdings.csv 里 show_flow=1 的 A 股/ETF 标的 → [(code, name, market)]。

    跳过港股等非 6 位代码（妙想个股/ETF 资金流接口按 6 位 A 股代码查）。
    """
    path = _ROOT_DIR / "holdings.csv"
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    except Exception:
        return []
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for r in rows:
        if str(r.get("show_flow", "0") or "").strip() != "1":
            continue
        code = str(r.get("code", "") or "").strip()
        if len(code) != 6 or not code.isdigit() or code in seen:
            continue
        seen.add(code)
        name = str(r.get("name", "") or "").strip()
        market = str(r.get("market", "") or "").strip().upper() or _detect_market(code)
        out.append((code, name, market))
    return out


def _mx_anchor_config() -> tuple[bool, int]:
    """妙想锚点采样配置（watchlist_config.json →「妙想锚点采样」）；缺省启用、间隔 900s。"""
    try:
        raw = json.loads((_ROOT_DIR / "watchlist_config.json").read_text(encoding="utf-8"))
        cfg = raw.get("妙想锚点采样") or {}
        enabled = bool(cfg.get("启用", True))
        interval = max(60, int(cfg.get("间隔秒", 900)))
        return enabled, interval
    except Exception:
        return True, 900


def _fetch_fund_flow_sina_realtime(code: str, market: str = "SH") -> Optional[FundFlowDetail]:
    """新浪实时五档资金流（当日累计，股票 + 场内 ETF 均可用、单请求、无 key）

    接口：`MoneyFlow.ssi_ssfx_flzjtj?daima=sh588200`
      - r0/r1/r2/r3：超大单 / 大单 / 中单 / 小单的累计成交额（买+卖，元）
      - r{i}_in / r{i}_out：各档主动买 / 主动卖金额（元）
      - netamount：四档净流入之和（新浪口径的「资金净流入」）

    主力净流入 = r0_net + r1_net（超大单 + 大单，与东财同一定义式）。
    **口径注意**：新浪基于 3 秒快照分档，3 秒内多笔小单会被合并成「大单/超大单」，
    与东财 L2 逐笔口径差异很大（ETF 尤甚，实测同一分钟可差 5 倍甚至反向），
    只作东财 fflow 被封时的降级参考，不能与历史东财数值直接横比。

    返回 source="sina_rt"；非交易日 / 盘前 / 无数据返回 None。
    """
    if _is_hk(code, market):
        return None
    if not _flow_today_ready():
        return None
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(str(market).upper(), "sh")
    sina_code = f"{prefix}{code}"
    try:
        import requests
        resp = requests.get(
            SINA_FLOW_REALTIME_API, params={"daima": sina_code}, timeout=5,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None

        def _net(i: int) -> Optional[float]:
            inn = _parse_float(data.get(f"r{i}_in"))
            out = _parse_float(data.get(f"r{i}_out"))
            if inn is None or out is None:
                return None
            return inn - out

        super_large = _net(0)
        large = _net(1)
        medium = _net(2)
        small = _net(3)
        main = None
        if super_large is not None and large is not None:
            main = super_large + large
        if main is None:
            main = _parse_float(data.get("netamount"))
        if main is None:
            return None
        # 净占比分母用四档累计成交额之和（≈总成交额，新浪未直接给总成交额字段）
        totals = [_parse_float(data.get(f"r{i}")) for i in range(4)]
        total = sum(t for t in totals if t is not None) or None

        def _pct(v: Optional[float]) -> Optional[float]:
            return (v / total * 100) if (v is not None and total) else None

        return FundFlowDetail(
            main_net=main,
            super_large_net=super_large,
            large_net=large,
            medium_net=medium,
            small_net=small,
            main_pct=_pct(main),
            super_large_pct=_pct(super_large),
            large_pct=_pct(large),
            medium_pct=_pct(medium),
            small_pct=_pct(small),
            source="sina_rt",
        )
    except Exception:
        return None  # 静默失败


def _fetch_fund_flow_sina_daily(code: str, market: str = "SH") -> Optional[FundFlowDetail]:
    """新浪历史资金流（日频；交易时段返回上一交易日，带日期校验，仅非实时场合兜底）"""
    prefix = {"SH": "sh", "SZ": "sz"}.get(market, "sh")
    sina_code = f"{prefix}{code}"
    url = (
        "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"MoneyFlow.ssl_qsfx_zjlrqs?daima={sina_code}"
    )
    try:
        import requests
        resp = requests.get(url, timeout=5, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not data or not isinstance(data, list) or not data:
            return None
        item = data[0]
        # 日期校验：新浪 zjlrqs 为历史资金流接口，交易时段内 data[0] 是上一交易日数据。
        # 仅接受当日数据，避免把过期数据当成「今日」展示（否则会误判主力流入/流出方向）。
        opendate = str(item.get("opendate") or "")
        if opendate != datetime.now().strftime("%Y-%m-%d"):
            return None
        main_net = _parse_float(item.get("netamount"))
        super_large_net = _parse_float(item.get("r0_net"))
        if main_net is None and super_large_net is None:
            return None
        return FundFlowDetail(
            main_net=main_net,
            super_large_net=super_large_net,
            large_net=None,
            medium_net=None,
            small_net=None,
        )
    except Exception:
        return None  # 静默失败


def _fetch_fund_flow_sina(code: str, market: str = "SH") -> Optional[FundFlowDetail]:
    """兼容别名：新浪兜底（实时五档优先，失败回退日频）"""
    flow = _fetch_fund_flow_sina_realtime(code, market)
    if flow is not None:
        return flow
    return _fetch_fund_flow_sina_daily(code, market)


_mx_flow_client = None  # 妙想兜底复用 client（保留失效 key 状态，跨调用禁用额度用尽的 key）


def fetch_fund_flow_miaoxiang(code: str, market: str = "SZ", name: str = "") -> Optional[FundFlowDetail]:
    """妙想（东方财富 Miaoxiang）兜底：查询个股当日实时资金流向（4 档分类）

    作为东方财富 fflow 接口之外的独立数据源，通过自然语言 query 接口返回
    主力/超大单/大单/中单/小单净流入，可用于交叉验证或替换限频的 fflow 接口。
    需在 .env 配置 MX_APIKEY（可选 MX_APIKEY_2）。

    Args:
        code: 6 位 A 股代码
        market: 市场标识 (SH/SZ)，本接口实际不依赖该字段，保留以对齐其他函数签名
        name: 股票名称（可选，提升查询精度）

    Returns:
        FundFlowDetail 或 None（无 key / 查询失败 / 无数据）
    """
    if _is_hk(code, market):
        log.debug(f"港股 {code} 无妙想资金流数据源，跳过")
        return None

    import os
    from app.miaoxiang import MXClient

    keys = [k for k in (os.environ.get("MX_APIKEY"), os.environ.get("MX_APIKEY_2")) if k]
    if not keys:
        return None
    # 复用模块级 client：跨调用保留失效 key 状态（额度用尽 113 的 key 持续禁用），
    # 避免每次新建导致 _disabled_keys 重置、反复重试已失效 key。多 key 轮换 + 限频重试在 MXClient._post 内处理。
    global _mx_flow_client
    if _mx_flow_client is None:
        _mx_flow_client = MXClient(keys)
    flow = _mx_flow_client.stock_fund_flow(code, name)
    if flow is not None:
        flow.source = "miaoxiang"
    return flow


def enrich_quotes_with_flow(quotes: list[Quote]) -> None:
    """为 Quote 列表批量补充资金流向明细（原地修改）

    使用线程池并发请求，每只股票独立请求东方财富资金流接口。
    当日粘性主源：东财连续失败降级后（见 app.flow_source_router）直接走新浪实时五档；
    东财本轮失败时也回退新浪实时（口径≠东财，source=sina_rt）。妙想不进此主链。
    同时填充 main_net_inflow（向后兼容）和 fund_flow（资金明细）两个字段。
    """
    if not quotes:
        return

    def _fetch_one(q: Quote) -> tuple[str, Optional[FundFlowDetail]]:
        time.sleep(0.3)  # 降低并发请求频率，避免触发东财限频
        market = "SH" if q.code.startswith(("6", "9")) else "SZ"
        # 当日粘性主源：东财（未降级时探测）→ 东财主源降级后直接新浪实时
        flow = fetch_fund_flow_detail(q.code, market, include_sina_rt=False)
        if flow is None:
            flow = _fetch_fund_flow_sina_realtime(q.code, market)
        return (q.code, flow)

    try:
        # 并发度降至 3：东财资金流接口对高并发敏感，过高会 RemoteDisconnected 导致回退新浪
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(_fetch_one, q) for q in quotes]
            for fut in futures:
                try:
                    code, flow = fut.result(timeout=5)
                    for q in quotes:
                        if q.code == code:
                            q.fund_flow = flow
                            # 向后兼容：同时填充 main_net_inflow
                            if flow is not None and flow.main_net is not None:
                                q.main_net_inflow = flow.main_net
                            break
                except Exception:
                    pass
    except Exception as e:
        log.warning(f"资金流批量获取失败: {e}")


# ============================================================
# AKShare 数据源
# ============================================================

def _fetch_quotes_akshare(items: list[WatchItem]) -> list[Quote]:
    """通过 AKShare 获取行情（东方财富后端，返回全市场数据后本地过滤）"""
    import akshare as ak

    df = ak.stock_zh_a_spot_em()

    item_map = {item.code: item for item in items}
    results: list[Quote] = []

    for _, row in df.iterrows():
        code = str(row["代码"])
        if code not in item_map:
            continue

        item = item_map[code]
        vol_val = _parse_float(row.get("成交量"))
        amt_val = _parse_float(row.get("成交额"))
        avg_p = round(amt_val / vol_val, 3) if vol_val and amt_val and vol_val > 0 else None
        results.append(Quote(
            code=code,
            name=str(row.get("名称", "")),
            type=item.type,
            price=_parse_float(row.get("最新价")),
            change_pct=_parse_float(row.get("涨跌幅")),
            change_amt=_parse_float(row.get("涨跌额")),
            pre_close=_parse_float(row.get("昨收")),
            open=_parse_float(row.get("今开")),
            high=_parse_float(row.get("最高")),
            low=_parse_float(row.get("最低")),
            volume=vol_val,
            amount=amt_val,
            avg_price=avg_p,
            amplitude=_parse_float(row.get("振幅")),
            pe_ratio=_parse_float(row.get("市盈率(动态)")),
            pb_ratio=_parse_float(row.get("市净率")),
            market_cap=_parse_float(row.get("总市值")),
            turnover_rate=_parse_float(row.get("换手率")),
            volume_ratio=_parse_float(row.get("量比")),
            upper_limit=_parse_float(row.get("涨停价")),
            lower_limit=_parse_float(row.get("跌停价")),
        ))

    return results


def fetch_quotes_rich(items: list[WatchItem]) -> list[Quote]:
    """获取丰富字段行情（新浪主源 + AKShare 补查）

    新浪财经稳定轻量，负责基础行情；
    AKShare 补查 PE/PB/市值等额外字段，查不到时这些字段留 None。
    """
    if not items:
        return []

    quotes = fetch_quotes(items)
    if not quotes:
        log.warning("新浪财经无数据，尝试 AKShare...")
        try:
            return _fetch_quotes_akshare(items)
        except ImportError:
            log.debug("AKShare 未安装")
        except Exception as e:
            log.warning(f"AKShare 获取失败: {e}")
        return []

    try:
        _enrich_from_akshare(quotes)
    except Exception:
        pass

    # 补充主力资金流向（东方财富API，批量获取）
    try:
        enrich_quotes_with_flow(quotes)
    except Exception:
        pass

    return quotes


def _enrich_from_akshare(quotes: list[Quote]) -> None:
    """用 AKShare 补查 PE/PB/市值等丰富字段（原地修改）"""
    import akshare as ak
    from time import sleep

    code_map = {q.code: q for q in quotes}

    for code, q in code_map.items():
        try:
            df = ak.stock_zh_a_spot_individual_em(code)
            if df.empty:
                continue
            row = df.iloc[0]
            q.pe_ratio = _parse_float(row.get("市盈率(动态)"))
            q.pb_ratio = _parse_float(row.get("市净率"))
            q.market_cap = _parse_float(row.get("总市值"))
            if q.turnover_rate is None:
                q.turnover_rate = _parse_float(row.get("换手率"))
            q.upper_limit = _parse_float(row.get("涨停价"))
            q.lower_limit = _parse_float(row.get("跌停价"))
            sleep(0.3)
        except Exception:
            continue


# ============================================================
# 北向资金（带缓存）
# ============================================================

class NorthFlowFetcher:
    """北向资金获取器，内置缓存避免频繁请求"""

    def __init__(self, config: Config, cache_seconds: int = 1800) -> None:
        self._config = config
        self._cache_seconds = cache_seconds
        self._cache: Optional[NorthFlowData] = None
        self._last_fetch: float = 0.0

    def fetch(self) -> Optional[NorthFlowData]:
        """获取北向资金数据（带缓存）"""
        if not self._config.north_flow_enabled:
            return None

        now = time.time()
        if self._cache is not None and (now - self._last_fetch) < self._cache_seconds:
            return self._cache

        url = (f"{NORTH_FLOW_API}?fields1=f1,f2,f3,f4,f5"
               f"&fields2=f51,f52,f53,f54,f55&klt=1&lmt=1")

        resp = eastmoney_client.get(url)
        if resp is None:
            log.warning("北向资金API请求失败")
            return self._cache

        try:
            data = resp.json()

            if data.get("data") is None:
                return self._cache  # 返回缓存

            raw = data["data"]

            def _parse(key: str) -> tuple[float, float, str]:
                items = raw.get(key, [])
                if items:
                    parts = items[0].split(",")
                    if len(parts) >= 3:
                        return (
                            float(parts[1]) if parts[1] else 0.0,
                            float(parts[2]) if parts[2] else 0.0,
                            parts[0],
                        )
                return 0.0, 0.0, ""

            hk2sh_net, hk2sh_quota, date = _parse("hk2sh")
            hk2sz_net, hk2sz_quota, _ = _parse("hk2sz")

            self._cache = NorthFlowData(
                hk2sh_net=hk2sh_net,
                hk2sz_net=hk2sz_net,
                total_net=hk2sh_net + hk2sz_net,
                hk2sh_quota=hk2sh_quota,
                hk2sz_quota=hk2sz_quota,
                date=date,
            )
            self._last_fetch = now
            return self._cache

        except Exception as e:
            log.warning(f"北向资金解析失败: {e}")
            return self._cache


# ============================================================
# 全市场广度数据
# ============================================================

# 市场广度数据内存缓存
_breadth_cache: Optional["MarketBreadth"] = None
_breadth_fetch_time: float = 0.0
BREADTH_CACHE_SECONDS = 300  # 5分钟缓存


def fetch_market_breadth(force_refresh: bool = False) -> Optional["MarketBreadth"]:
    """获取全市场广度数据（涨跌家数、成交额、涨跌停等）

    通过东方财富 AKShare stock_zh_a_spot_em() 获取全 A 股快照，
    聚合计算涨跌分布、量能和极端情绪指标。
    带 5 分钟内存缓存，避免频繁全市场查询。

    Args:
        force_refresh: 是否强制刷新缓存

    Returns:
        MarketBreadth 对象，获取失败返回 None
    """
    global _breadth_cache, _breadth_fetch_time

    import time
    now = time.time()

    # 检查缓存
    if (not force_refresh
            and _breadth_cache is not None
            and (now - _breadth_fetch_time) < BREADTH_CACHE_SECONDS):
        return _breadth_cache

    try:
        import akshare as ak

        # 重试机制：盘中 API 可能因负载高而断连，最多重试 2 次
        df = None
        last_error = None
        for attempt in range(3):
            try:
                df = ak.stock_zh_a_spot_em()
                if df is not None and not df.empty:
                    break
            except Exception as e:
                last_error = e
                if attempt < 2:
                    time.sleep(2)
                    continue
        if df is None or df.empty:
            if last_error:
                log.info(f"全市场数据获取失败(已重试): {last_error}，使用旧缓存")
            else:
                log.info("全市场数据为空，使用旧缓存")
            return _breadth_cache  # 返回旧缓存

        # 聚合计算广度数据
        total = len(df)
        up_count = int((df["涨跌幅"] > 0).sum())
        down_count = int((df["涨跌幅"] < 0).sum())
        flat_count = total - up_count - down_count

        # 涨跌停（约 ±9.5% 以上）
        limit_up = int((df["涨跌幅"] >= 9.5).sum())
        limit_down = int((df["涨跌幅"] <= -9.5).sum())

        # 全市场成交额（亿元）
        total_amount = df["成交额"].sum() / 1e8 if "成交额" in df.columns else 0.0

        # 全市场成交量（万手）—— 如缺则用0
        total_volume = 0.0
        if "成交量" in df.columns:
            total_volume = df["成交量"].sum() / 1e4  # 转为万手

        # 主力净流入（亿元）—— 如缺则用0
        main_net = 0.0
        if "主力净流入" in df.columns:
            main_net = df["主力净流入"].sum() / 1e8

        # 取上证指数作为参考
        index_name = "上证指数"
        index_price = 0.0
        index_change_pct = 0.0

        sh_row = df[df["代码"] == "000001"]
        if not sh_row.empty:
            row = sh_row.iloc[0]
            index_price = float(row.get("最新价", 0) or 0)
            index_change_pct = float(row.get("涨跌幅", 0) or 0)
        else:
            # 兜底：取沪深300
            hs300 = df[df["代码"] == "000300"]
            if not hs300.empty:
                row = hs300.iloc[0]
                index_name = "沪深300"
                index_price = float(row.get("最新价", 0) or 0)
                index_change_pct = float(row.get("涨跌幅", 0) or 0)

        breadth = MarketBreadth(
            up_count=up_count,
            down_count=down_count,
            flat_count=flat_count,
            total_count=total,
            limit_up=limit_up,
            limit_down=limit_down,
            total_amount=round(total_amount, 1),
            total_volume=round(total_volume, 1),
            index_name=index_name,
            index_price=round(index_price, 2),
            index_change_pct=round(index_change_pct, 2),
            main_net_inflow=round(main_net, 1),
            update_time=time.strftime("%H:%M:%S"),
        )

        _breadth_cache = breadth
        _breadth_fetch_time = now
        log.info(
            f"市场广度: {breadth.breadth_label} | "
            f"涨{up_count}/跌{down_count}/平{flat_count} | "
            f"涨停{limit_up}/跌停{limit_down} | "
            f"成交{total_amount:.0f}亿 | "
            f"{index_name} {index_change_pct:+.2f}%"
        )

        return breadth

    except ImportError:
        log.info("AKShare 未安装，使用旧缓存或跳过")
    except Exception as e:
        log.info(f"AKShare 全市场数据获取失败: {e}，使用旧缓存")

    # 旧缓存延长有效期（获取失败时缓存从5分钟延长到2小时，避免AI分析无数据）
    if _breadth_cache is not None and (now - _breadth_fetch_time) < 7200:
        return _breadth_cache
    return None


# ============================================================
# 全球市场数据获取
# ============================================================

def fetch_global_markets() -> dict[str, str]:
    """获取全球市场数据（美股、A50期货、港股、汇率），并发请求加速"""

    def _fetch_us_stocks() -> dict[str, str]:
        """获取美股三大指数"""
        result: dict[str, str] = {}
        url = f"{SINA_API}gb_ixic,gb_dji,gb_inx"
        resp = sina_client.get(url)
        if not resp:
            return result
        resp.encoding = "gbk"
        for line in resp.text.split("\n"):
            match = re.search(r'"([^"]+)"', line)
            if not match:
                continue
            fields = match.group(1).split(",")
            if len(fields) < 3:
                continue
            if "ixic" in line:
                result["纳斯达克"] = f"{fields[1]} ({fields[2]}%)"
            elif "dji" in line:
                result["道琼斯"] = f"{fields[1]} ({fields[2]}%)"
            elif "inx" in line:
                result["标普500"] = f"{fields[1]} ({fields[2]}%)"
        return result

    def _fetch_single(name: str, code: str, url: str) -> dict[str, str]:
        """获取单个市场数据"""
        resp = sina_client.get(url)
        if not resp:
            return {}
        resp.encoding = "gbk"
        match = re.search(r'"([^"]+)"', resp.text)
        if not match:
            return {}
        fields = match.group(1).split(",")
        if len(fields) > 3:
            return {name: f"{fields[3]} ({fields[4]}%)"}
        return {}

    def _fetch_a50_futures() -> dict[str, str]:
        """通过东方财富获取A50期指当月连续"""
        try:
            resp = eastmoney_client.get(
                "https://push2.eastmoney.com/api/qt/stock/get",
                params={"secid": "104.CN00Y", "fields": "f2,f3,f14"},
            )
            if not resp:
                return {}
            data = resp.json()
            d = (data or {}).get("data") or {}
            price = d.get("f2")
            chg_pct = d.get("f3")
            if price is not None and chg_pct is not None:
                return {"A50期指当月连续": f"{price:.2f} ({chg_pct:+.2f}%)"}
        except Exception as e:
            log.warning(f"A50期货数据获取失败: {e}")
        return {}

    def _fetch_forex() -> dict[str, str]:
        """获取汇率"""
        resp = sina_client.get(f"{SINA_API}fx_susdcny")
        if not resp:
            return {}
        resp.encoding = "gbk"
        match = re.search(r'"([^"]+)"', resp.text)
        if not match:
            return {}
        fields = match.group(1).split(",")
        if len(fields) > 1:
            return {"汇率": f"USD/CNY {fields[1]}"}
        return {}

    def _fetch_us_treasury_yield() -> dict[str, str]:
        """获取美国10年期国债收益率"""
        try:
            resp = eastmoney_client.get(
                "https://push2.eastmoney.com/api/qt/stock/get",
                params={"secid": "122.DXY_TL", "fields": "f2,f3"},
            )
            if not resp:
                return {}
            data = resp.json()
            d = (data or {}).get("data") or {}
            yield_val = d.get("f2")
            if yield_val is not None:
                return {"美债10Y收益率": f"{yield_val:.2f}%"}
        except Exception as e:
            log.warning(f"美债收益率获取失败: {e}")
        return {}

    def _fetch_hk_index() -> dict[str, str]:
        """获取恒生指数（港股字段索引不同于美股/A股）"""
        resp = sina_client.get(f"{SINA_API}hkHSI")
        if not resp:
            return {}
        resp.encoding = "gbk"
        match = re.search(r'"([^"]+)"', resp.text)
        if not match:
            return {}
        fields = match.group(1).split(",")
        # 港股格式: 代码,名称,今开,昨收,最高,最低,现价,涨跌额,涨跌幅,...
        if len(fields) > 8:
            price = fields[6]
            chg_pct = fields[8]
            return {"恒生指数": f"{price} ({chg_pct}%)"}
        return {}

    tasks = {
        "us": lambda: _fetch_us_stocks(),
        "a50": _fetch_a50_futures,
        "hsi": _fetch_hk_index,
        "forex": _fetch_forex,
        "treasury": _fetch_us_treasury_yield,
    }

    result: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {executor.submit(task): name for name, task in tasks.items()}
        for future in futures:
            try:
                result.update(future.result())
            except Exception as e:
                log.warning(f"全球市场数据[{futures[future]}]获取失败: {e}")

    return result


# ============================================================
# 市场快讯
# ============================================================

def fetch_market_news(start_hour: int, end_hour: int, max_count: int = 15,
                      max_age_hours: int | None = None) -> list[MarketNews]:
    """获取指定时间窗口内的市场快讯

    数据源：新浪财经滚动新闻（新浪 API 比东方财富更稳定）

    Args:
        start_hour: 开始小时 (0-23)
        end_hour:   结束小时 (0-23)
        max_count:  最多返回条数
        max_age_hours: 仅保留最近 N 小时内的新闻（None=不过滤日期，向后兼容）

    Returns:
        快讯列表，按时间倒序。网络异常时返回空列表。
    """
    from datetime import datetime

    # 新浪财经滚动新闻 API（lid=2509 = 7x24 全球快讯，实时更新；2510 已停更勿用）
    url = "https://feed.mix.sina.com.cn/api/roll/get"
    params = {
        "pageid": "153",
        "lid": "2509",
        "num": str(max_count * 3),
        "versionNumber": "1.2.4",
    }

    try:
        import requests as _req
        resp = _req.get(url, params=params, timeout=10,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    except Exception as e:
        log.debug(f"快讯获取失败: {e}")
        return []

    if resp is None or resp.status_code != 200:
        return []

    try:
        data = resp.json()
        items = (data.get("result", {}) or {}).get("data", []) or []
    except Exception as e:
        log.warning(f"快讯解析失败: {e}")
        return []

    # 非财经内容黑名单
    NEWS_BLACKLIST = [
        # 彩票
        "双色球", "大乐透", "福彩", "体彩", "排列", "七星彩",
        "彩票", "竞彩", "足彩", "开奖", "预测奖号",
        # 体育
        "国乒", "乒乓", "女排", "男排", "篮球", "足球", "NBA",
        "CBA", "中超", "欧冠", "英超", "F1", "斯巴达", "勇士赛",
        "拳击", "散打", "格斗", "武", "拜师", "夺冠", "冠军",
        # 娱乐
        "订婚", "钻戒", "新娘", "婚礼",
        # 非财经广告
        "专家招募", "APP",
    ]

    news_list: list[MarketNews] = []
    for item in items:
        title = item.get("title", "")
        if not title:
            continue
        # 过滤非财经内容
        if any(kw in title for kw in NEWS_BLACKLIST):
            continue

        ctime = item.get("ctime", "")
        if not ctime:
            continue

        try:
            news_time = datetime.fromtimestamp(int(ctime))
        except (ValueError, TypeError):
            try:
                news_time = datetime.strptime(str(ctime), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                news_time = datetime.now()

        if max_age_hours is not None:
            age_h = (datetime.now() - news_time).total_seconds() / 3600
            if age_h < 0 or age_h > max_age_hours:
                continue
        hour = news_time.hour
        if start_hour <= hour < end_hour:
            news_list.append(MarketNews(
                time=f"{news_time.hour:02d}:{news_time.minute:02d}",
                title=title,
                category=item.get("media_name", "") or "",
                content=(item.get("intro", "") or "")[:200],
                url=item.get("url", ""),
            ))

        if len(news_list) >= max_count:
            break

    return news_list


# ---------------------------------------------------------------- 快讯缓存（盯盘暂存 → skill 复用）

def _news_cache_path():
    from pathlib import Path
    return Path(__file__).resolve().parent.parent / "state" / "market_news_cache.json"


def _write_market_news_cache(news: list[MarketNews]) -> None:
    """盯盘拉取的快讯暂存到 state/market_news_cache.json（best-effort，失败静默）。"""
    import json
    try:
        p = _news_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "_ts": time.time(),
            "_time_str": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "items": [{"time": n.time, "title": n.title, "category": n.category,
                       "content": n.content, "url": n.url} for n in news],
        }
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception:
        pass


def read_market_news_cache(max_age_seconds: int = 900) -> list[MarketNews]:
    """读盯盘暂存的快讯缓存；新鲜返回缓存列表，过期/不存在/损坏返回 []。"""
    import json
    try:
        p = _news_cache_path()
        if not p.exists():
            return []
        with open(p, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if time.time() - float(payload.get("_ts", 0)) > max_age_seconds:
            return []
        return [MarketNews(time=it.get("time", ""), title=it.get("title", ""),
                           category=it.get("category", ""), content=it.get("content", ""),
                           url=it.get("url", "")) for it in payload.get("items", [])]
    except Exception:
        return []


def fetch_market_news_cached(start_hour: int, end_hour: int, max_count: int = 15,
                             max_age_seconds: int = 900,
                             max_age_hours: int | None = 24) -> list[MarketNews]:
    """先读盯盘暂存的快讯缓存（新鲜则直接返回），否则实时拉取并写缓存。

    供 skill 复用盯盘拉取的快讯，避免重复请求；缓存缺失/过期时自动回退实时拉取。
    max_age_hours 默认 24 = 只保留最近 24h 新闻（避免混入历史旧闻）。
    """
    cached = read_market_news_cache(max_age_seconds)
    if cached:
        return cached
    news = fetch_market_news(start_hour, end_hour, max_count, max_age_hours=max_age_hours)
    if news:
        _write_market_news_cache(news)
    return news


# ============================================================
# 后台数据缓存器（量比、换手率、主力净流入）
# ============================================================

import threading
from typing import Dict, Optional

class BackgroundDataCache:
    """后台数据缓存器：持续获取量比、换手率、主力净流入

    独立于盯盘循环运行，每隔一定时间刷新数据。
    盯盘时直接从缓存读取，不阻塞主循环。
    """

    def __init__(self, items: list[WatchItem], refresh_interval: int = 60) -> None:
        """
        Args:
            items: 盯盘标的列表
            refresh_interval: 刷新间隔（秒），默认60秒
        """
        self._items = items
        self._refresh_interval = refresh_interval
        self._lock = threading.Lock()

        # 缓存数据: {code: {volume_ratio: x, turnover_rate: y, main_net_inflow: z, fund_flow: FundFlowDetail}}
        self._cache: Dict[str, Dict[str, Optional[float | FundFlowDetail]]] = {}
        self._last_update: float = 0.0
        self._flow_cursor: int = 0  # 资金流刷新轮转起点（避免封禁提前结束时尾部标的永远扫不到）
        self._flow_ts: Dict[str, float] = {}  # 各标的上一次东财口径资金流更新时间（判断是否过期）

        # 控制线程
        self._stop_event = threading.Event()
        self._tencent_thread: Optional[threading.Thread] = None  # 量比、换手率线程
        self._flow_thread: Optional[threading.Thread] = None     # 主力净流入线程（东财→新浪实时，粘性主源）
        self._sina_thread: Optional[threading.Thread] = None     # 盘中新浪实时五档兜底线程
        self._mx_anchor_thread: Optional[threading.Thread] = None  # 妙想东财口径锚点采样线程（降级日）
        self._mx_anchor_items: list[tuple[str, str, str]] = _load_show_flow_items()
        self._mx_anchor_last_ts: float = 0.0
        self._mx_anchor_tail_done: dict = {}  # {(date, "noon"|"close"): True}

    def start(self) -> None:
        """启动后台刷新线程"""
        if self._tencent_thread and self._tencent_thread.is_alive():
            return
        if self._flow_thread and self._flow_thread.is_alive():
            return
        self._stop_event.clear()
        # 启动独立线程：量比/换手率、主力净流入（东财→妙想→新浪）、盘中新浪实时兜底、
        # 妙想锚点采样（降级日给重点持仓留东财口径快照）
        self._tencent_thread = threading.Thread(target=self._run_tencent, daemon=True)
        self._tencent_thread.start()
        self._flow_thread = threading.Thread(target=self._run_flow, daemon=True)
        self._flow_thread.start()
        self._sina_thread = threading.Thread(target=self._run_sina_flow, daemon=True)
        self._sina_thread.start()
        self._mx_anchor_thread = threading.Thread(target=self._run_mx_anchor, daemon=True)
        self._mx_anchor_thread.start()
        # 立即获取一次量比和换手率 + 主力资金流向
        self._refresh_tencent()
        try:
            self._refresh_flow()
        except Exception:
            pass  # 首次获取失败不影响，后续线程会重试

    def stop(self) -> None:
        """停止后台刷新线程"""
        self._stop_event.set()
        if self._tencent_thread:
            self._tencent_thread.join(timeout=3)
        if self._flow_thread:
            self._flow_thread.join(timeout=3)
        if self._sina_thread:
            self._sina_thread.join(timeout=3)
        if self._mx_anchor_thread:
            self._mx_anchor_thread.join(timeout=3)

    def get_data(self, code: str) -> Dict[str, Optional[float]]:
        """获取指定代码的缓存数据"""
        with self._lock:
            return self._cache.get(code, {}).copy()

    def get_all_data(self) -> Dict[str, Dict[str, Optional[float]]]:
        """获取所有缓存数据"""
        with self._lock:
            return {k: v.copy() for k, v in self._cache.items()}

    def is_fresh(self) -> bool:
        """检查缓存是否已更新过"""
        return self._last_update > 0

    def _run_tencent(self) -> None:
        """后台刷新循环：量比和换手率（腾讯财经）"""
        while not self._stop_event.is_set():
            try:
                self._refresh_tencent()
            except Exception as e:
                log.warning(f"腾讯数据刷新异常: {e}")
            # 等待下一个刷新周期
            for _ in range(self._refresh_interval):
                if self._stop_event.is_set():
                    break
                time.sleep(1)

    def _run_flow(self) -> None:
        """后台刷新循环：主力净流入（当日粘性主源：东财 fflow，降级后新浪实时）"""
        # 首次等待5秒再开始（start()中已做一次即时获取）
        for _ in range(5):
            if self._stop_event.is_set():
                return
            time.sleep(1)
        # 主力净流入刷新间隔更长（900秒=15分钟），因为东财 fflow 是 IP 级封禁、易被屏蔽
        flow_interval = 900
        while not self._stop_event.is_set():
            try:
                self._refresh_flow()
            except Exception:
                pass  # 静默失败
            now = _now()
            # 开盘前 pre-flight 尚未出结论时每 30s 复查一次（到 09:35 及时探测），
            # 其余时间按 15 分钟慢刷
            try:
                pending = (not get_flow_router().preflight_done()) and _flow_today_ready(now)
            except Exception:
                pending = False
            wait_s = 30 if pending else flow_interval
            for _ in range(wait_s):
                if self._stop_event.is_set():
                    break
                time.sleep(1)

    def _run_sina_flow(self) -> None:
        """盘中新浪实时五档兜底轮询（东财被封时的低延迟补点，口径≠东财）"""
        for _ in range(3):
            if self._stop_event.is_set():
                return
            time.sleep(1)
        while not self._stop_event.is_set():
            try:
                self._refresh_sina_flow()
            except Exception:
                pass  # 静默失败
            for _ in range(_SINA_FLOW_INTERVAL):
                if self._stop_event.is_set():
                    break
                time.sleep(1)

    # ---- 妙想东财口径锚点采样（仅东财降级日） ----

    def _run_mx_anchor(self) -> None:
        """后台循环：东财降级日按 10~15 分钟给 show_flow=1 标的采妙想东财口径快照。"""
        for _ in range(4):
            if self._stop_event.is_set():
                return
            time.sleep(1)
        while not self._stop_event.is_set():
            try:
                self._maybe_refresh_mx_anchor()
            except Exception:
                pass
            for _ in range(20):
                if self._stop_event.is_set():
                    break
                time.sleep(1)

    def _maybe_refresh_mx_anchor(self, now: Optional[datetime] = None) -> None:
        """按间隔/尾盘窗口触发锚点采样。仅东财降级日、盘中、show_flow=1 标的。"""
        now = now or _now()
        if not self._mx_anchor_items:
            return
        if not _is_trading_session_now(now):
            return
        try:
            if not get_flow_router().is_eastmoney_demoted():
                return
        except Exception:
            return
        enabled, interval = _mx_anchor_config()
        if not enabled:
            return
        hm = now.hour * 60 + now.minute
        if hm < FLOW_PREFLIGHT_HM:
            return
        # 午间收盘前 / 收盘后各有一次「尾盘锚点」，确保复盘 cutoff（11:15 / 14:45）能用上
        tail_key = None
        if 11 * 60 + 25 <= hm <= 11 * 60 + 35:
            tail_key = (now.date(), "noon")
        elif 14 * 60 + 50 <= hm <= 15 * 60 + 5:
            tail_key = (now.date(), "close")
        need_tail = tail_key is not None and not self._mx_anchor_tail_done.get(tail_key)
        if not need_tail and (time.time() - self._mx_anchor_last_ts) < interval:
            return
        self._refresh_mx_anchor(now)
        if tail_key is not None:
            self._mx_anchor_tail_done[tail_key] = True

    def _refresh_mx_anchor(self, now: Optional[datetime] = None) -> int:
        """给 show_flow=1 标的采一次妙想东财口径五档快照并落库（source=miaoxiang）。

        只写 `fund_flow_intraday.duckdb`，**不覆盖**盯盘实时缓存（避免与新浪/腾讯口径
        来回跳变、触发伪转向）；供收盘/午间复盘在降级日仍拿到东财口径的今日主力。
        """
        now = now or _now()
        written = 0
        for code, name, market in self._mx_anchor_items:
            if self._stop_event.is_set():
                break
            try:
                detail = fetch_fund_flow_miaoxiang(code, market, name)
            except Exception:
                detail = None
            if detail is None or detail.main_net is None:
                time.sleep(0.3)
                continue
            detail.source = "miaoxiang"
            with self._lock:
                cached = (self._cache.get(code) or {}).copy()
            try:
                from app.intraday_store import write_snapshot
                write_snapshot(code, name, detail, cached)
                written += 1
            except Exception:
                pass
            time.sleep(0.4 + random.random() * 0.3)
        self._mx_anchor_last_ts = time.time()
        if written:
            log.debug(f"妙想锚点采样完成: {written}/{len(self._mx_anchor_items)} 只 ({now:%H:%M})")
        return written

    def _refresh_sina_flow(self) -> None:
        """盘中新浪实时五档轮询（仅当日东财主源已降级时启用）

        当日粘性主源：东财 fflow 连续失败达到阈值被判「今日不可用」后，主源降为新浪实时
        （source=sina_rt），本线程每 180s 给所有标的补实时五档快照并落库，直到跨日重置。
        未降级时不跑（避免两口径同时写、界面来回跳）；东财已降级后不再回切。
        """
        if not self._items or not _is_trading_session_now():
            return
        try:
            if not get_flow_router().is_eastmoney_demoted():
                return
        except Exception:
            return
        for item in self._items:
            if self._stop_event.is_set():
                return
            now_ts = time.time()
            with self._lock:
                cur_ts = self._flow_ts.get(item.code, 0.0)
            if now_ts - cur_ts < 120:  # 120s 内刚由其它路径更新过，不重复请求
                continue
            flow = _fetch_fund_flow_sina_realtime(item.code, item.market)
            if flow is None:
                time.sleep(0.3 + random.random() * 0.3)
                continue
            with self._lock:
                if item.code not in self._cache:
                    self._cache[item.code] = {"volume_ratio": None, "turnover_rate": None, "main_net_inflow": None, "bid_volume": None, "ask_volume": None, "bid_ask_ratio": None, "bid_ask_diff": None, "price": None, "pre_close": None, "change_pct": None, "amount": None, "fund_flow": None}
                self._cache[item.code]["fund_flow"] = flow
                if flow.main_net is not None:
                    self._cache[item.code]["main_net_inflow"] = flow.main_net
                self._flow_ts[item.code] = time.time()
                cached = self._cache[item.code].copy()
            try:
                from app.intraday_store import write_snapshot
                write_snapshot(item.code, item.name, flow, cached)
            except Exception:
                pass  # 落库失败不影响盯盘主流程
            time.sleep(0.3 + random.random() * 0.3)

    def _refresh_tencent(self) -> None:
        """刷新量比和换手率（腾讯财经）"""
        if not self._items:
            return

        # 从腾讯财经获取量比和换手率
        try:
            tencent_data = fetch_tencent_data(self._items)
        except Exception as e:
            log.warning(f"腾讯数据获取失败: {e}")
            return

        # 更新缓存（只更新量比、换手率、外盘、内盘、委比，不覆盖主力净流入）
        with self._lock:
            for code, data in tencent_data.items():
                if code not in self._cache:
                    self._cache[code] = {"volume_ratio": None, "turnover_rate": None, "main_net_inflow": None, "bid_volume": None, "ask_volume": None, "bid_ask_ratio": None, "bid_ask_diff": None, "price": None, "pre_close": None, "change_pct": None, "amount": None, "fund_flow": None}
                if data.get("volume_ratio") is not None:
                    self._cache[code]["volume_ratio"] = data["volume_ratio"]
                if data.get("turnover_rate") is not None:
                    self._cache[code]["turnover_rate"] = data["turnover_rate"]
                if data.get("bid_volume") is not None:
                    self._cache[code]["bid_volume"] = data["bid_volume"]
                if data.get("ask_volume") is not None:
                    self._cache[code]["ask_volume"] = data["ask_volume"]
                if data.get("bid_ask_ratio") is not None:
                    self._cache[code]["bid_ask_ratio"] = data["bid_ask_ratio"]
                if data.get("bid_ask_diff") is not None:
                    self._cache[code]["bid_ask_diff"] = data["bid_ask_diff"]
                if data.get("price") is not None:
                    self._cache[code]["price"] = data["price"]
                if data.get("pre_close") is not None:
                    self._cache[code]["pre_close"] = data["pre_close"]
                if data.get("change_pct") is not None:
                    self._cache[code]["change_pct"] = data["change_pct"]
                if data.get("amount") is not None:
                    self._cache[code]["amount"] = data["amount"]
            self._last_update = time.time()

    def _refresh_flow(self, now: Optional[datetime] = None) -> None:
        """刷新资金流向：当日粘性主源（东财 fflow → 降级后新浪实时），不来回切。

        选源流程（先测东财，不可用再降级）：
          0. 盘前 / 开盘初期（<09:35）无当日分钟数据：不探测、不计失败、不降级
             （避免把「盘前空 klines」误判为东财被封 → 整日误降级）；
          1. 开盘后 pre-flight：固定参照标的 510300 多抽探测（覆盖 push2delay/push2），
             任一拿到今日分钟序列即判东财可用；全失败则立即当日降级（写
             state/flow_primary_source.json，多进程可读取同一结论）；
          2. 东财逐标的拉取：单次失败先重试（二抽），成功即清零「连续失败」计数；
             同一标的两次都失败计 1 次失败；连续 FAIL_THRESHOLD（默认 3）次后降级；
          3. **降级后当日不回切**（次日首次访问自动重置），滞回避免口径来回跳变；
          4. 降级后本轮及后续周期只走新浪实时（180s 线程同时在跑），不再探测东财。
        另：降级前成功拿到东财 1 分钟序列时整段写入 duckdb（按分钟去重，一次成功补齐全天）。
        每轮从不同标的开始（轮转起点），避免尾部标的长期轮不到。
        """
        if not self._items:
            return
        now = now or _now()
        hm = now.hour * 60 + now.minute
        # 盘前/开盘初期或非交易日：东财尚无当日分钟数据，不能拿空结果判「不可用」
        if hm < FLOW_PREFLIGHT_HM or not _flow_today_ready(now):
            return
        router = get_flow_router()

        # 开盘后一次性 pre-flight（固定参照标的、多抽判定）；失败立即降级
        try:
            if not router.is_eastmoney_demoted() and not router.preflight_done():
                ok, detail = probe_eastmoney_available()
                newly = router.mark_preflight(ok, detail=detail)
                if newly:
                    log.warning(
                        "资金流主源降级：东财 fflow 开盘后 pre-flight 探测失败（%s），"
                        "今日改用新浪实时五档/腾讯分笔重算（3 秒快照口径，与东财逐笔不可横比；"
                        "次日自动重置重新选举）", detail)
                elif ok:
                    log.info("资金流主源 pre-flight：东财 fflow 可用（%s）", detail)
        except Exception as e:
            log.debug(f"资金流主源 pre-flight 探测异常: {e}")

        n = len(self._items)
        start = (getattr(self, "_flow_cursor", 0)) % n
        ordered = self._items[start:] + self._items[:start]
        self._flow_cursor = (start + 1) % n

        for item in ordered:
            if self._stop_event.is_set():
                return
            code = item.code
            series = None
            detail = None
            used_sina = False
            if not router.is_eastmoney_demoted():
                # 先尝试拿当日全量 1 分钟序列：retries=0 快速失败，失败后补一次「二抽」
                try:
                    series = fetch_fund_flow_intraday_series(code, item.market, retries=0)
                    if not series:
                        time.sleep(0.5 + random.random())
                        series = fetch_fund_flow_intraday_series(code, item.market, retries=0)
                except Exception:
                    series = None
                if series:
                    router.record_eastmoney_success()
                    detail = fund_flow_detail_from_series(series)
                else:
                    newly = router.record_eastmoney_failure()
                    if newly:
                        log.warning(
                            "资金流主源降级：东财 fflow 连续失败，今日改用新浪实时五档"
                            "（3 秒快照口径，与东财逐笔不可横比；次日自动重置重新选举）"
                        )
                    elif not router.is_eastmoney_demoted():
                        # 未达降级阈值：本轮该标的先跳过（保留旧缓存，避免口径抖动）
                        time.sleep(2.0 + random.random() * 2.0)
                        continue
            if router.is_eastmoney_demoted():
                # 当日主源已是新浪实时（或刚降级）：用新浪实时补当前值
                detail = _fetch_fund_flow_sina_realtime(code, item.market)
                used_sina = True
            with self._lock:
                if code not in self._cache:
                    self._cache[code] = {"volume_ratio": None, "turnover_rate": None, "main_net_inflow": None, "bid_volume": None, "ask_volume": None, "bid_ask_ratio": None, "bid_ask_diff": None, "price": None, "pre_close": None, "change_pct": None, "amount": None, "fund_flow": None}
                if detail is not None:
                    self._cache[code]["fund_flow"] = detail
                    self._flow_ts[code] = time.time()
                    # 向后兼容：同时存 main_net_inflow
                    if detail.main_net is not None:
                        self._cache[code]["main_net_inflow"] = detail.main_net
            # 读取腾讯行情缓存（量价字段），与 flow 快照 join 落库（≤60s 陈旧，10min 粒度无所谓）
            with self._lock:
                cached = self._cache.get(code) or {}
            # 落库日内时序（含来源标注），供 skill 复用当日盘中历史
            if detail is not None:
                try:
                    from app.intraday_store import write_series, write_snapshot
                    if series:
                        write_series(code, item.name, series)  # 1 分钟全量，按分钟去重
                    else:
                        write_snapshot(code, item.name, detail, cached)
                except Exception:
                    pass  # 落库失败不影响盯盘主流程
            # 降级后新浪请求便宜（无封禁），间隔短些；东财窗口保持 2~4s 抖动
            if used_sina:
                time.sleep(0.3 + random.random() * 0.3)
            else:
                time.sleep(2.0 + random.random() * 2.0)


# ============================================================
# 行业板块数据获取
# ============================================================

# 板块数据缓存（避免每次扫描都拉取全量板块数据）
_sector_cache: dict = {"_ts": 0.0, "_data": []}
_SECTOR_CACHE_TTL = 300  # 板块数据缓存 5 分钟


# 东方财富 clist 接口（行情/板块/个股列表）。实时子域 push2 被反爬断连，优先用延迟子域 push2delay。
_EM_CLIST_HOSTS = (
    "https://push2delay.eastmoney.com/api/qt/clist/get",
    "https://push2.eastmoney.com/api/qt/clist/get",
)


def _fetch_em_clist(fs: str, fields: str, fid: str = "f12", max_pages: int = 80,
                    page_retries: int = 3, retry_backoff: float = 1.2,
                    with_total: bool = False) -> list[dict] | tuple[list[dict], int | None]:
    """分页拉取东方财富 clist 接口，返回原始 item dict 列表

    clist 每页最多返回 100 条（pz 上限），按 fid 排序逐页拉取直至 total。
    优先 push2delay，失败回退 push2；任一 host 拉到数据即返回。

    接口限频/抖动时会间歇返回空页（diff 为空）或连接失败，本函数对每页做
    ``page_retries`` 次退避重试，尽量拉满 total，避免静默返回被截断的残缺列表。
    若最终仍不完整（分页截断），返回已拉取的部分并记 warning——全市场快照类
    调用方需按条目数（全 A 股约 5000+）自行判断广度/成交额是否可信。

    with_total=True 时返回 ``(items, total)``，total 为接口声明的全市场总只数
    （断连时为 None），供调用方用 ``len(items) >= total`` 精确判断是否拉满，
    而非硬编码阈值。
    """
    params = {
        "pn": "1", "pz": "100", "po": "1", "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": "2", "invt": "2", "fid": fid,
        "fs": fs,
        "fields": fields,
    }
    headers = {"Referer": "https://quote.eastmoney.com/"}

    for host in _EM_CLIST_HOSTS:
        items: list[dict] = []
        total = None
        for pn in range(1, max_pages + 1):
            params["pn"] = str(pn)
            diff = None
            for attempt in range(page_retries):
                if attempt:
                    time.sleep(retry_backoff * attempt)
                resp = eastmoney_client.get(host, params=params, headers=headers, timeout=15)
                if resp is None:
                    continue
                try:
                    payload = resp.json()
                except ValueError:
                    continue
                data = payload.get("data") or {}
                if total is None:
                    total = data.get("total")
                diff = data.get("diff") or []
                if isinstance(diff, dict):  # 个别响应 diff 为 dict（键为页码）
                    diff = list(diff.values())
                if diff:
                    break
                diff = None  # 空页 → 退避重试
            if not diff:
                break  # 本页重试仍失败 → 换 host
            items.extend(diff)
            if total is not None and len(items) >= total:
                break
        if items:
            if total is not None and len(items) < total:
                log.warning(f"clist 拉取不完整 {len(items)}/{total} (fs={fs[:40]})")
            return (items, total) if with_total else items
    return ([], None) if with_total else []


# 行业映射缓存后台刷新（跨天机会性）：节流 + 单线程，push2 被封时静默失败、不阻塞调用方
_INDUSTRY_REFRESH_COOLDOWN = 1800  # 秒
_industry_refresh_lock = threading.Lock()
_industry_refresh_state = {"ts": 0.0, "running": False}


def _fetch_industry_map_online() -> dict[str, str]:
    """拉全市场 f100 行业映射（东财 clist），失败/空返回 {}。"""
    try:
        items = _fetch_em_clist(
            fs="m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23",
            fields="f12,f14,f100",
            fid="f12",
        )
    except Exception:
        return {}
    full_map: dict[str, str] = {}
    for it in items:
        code = str(it.get("f12", ""))
        industry = str(it.get("f100", "") or "")
        if code and industry:
            full_map[code] = industry
    return full_map


def _write_industry_cache(cache_path: Path, full_map: dict[str, str]) -> None:
    """原子写缓存（tmp + rename），避免后台刷新写到一半被读线程读到半截 JSON。"""
    import json

    cache_data = {"_date": datetime.now().strftime("%Y%m%d"), **full_map}
    tmp = cache_path.with_name(cache_path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache_data, f, ensure_ascii=False)
    tmp.replace(cache_path)


def _refresh_industry_cache_worker(cache_path: Path) -> None:
    """后台刷新线程：拉全市场行业映射并落缓存，失败静默（push2 被封）。"""
    global _industry_refresh_state
    try:
        full_map = _fetch_industry_map_online()
        if full_map:
            _write_industry_cache(cache_path, full_map)
            log.info(f"行业分类缓存已后台刷新: {len(full_map)} 只个股")
    except Exception as e:
        log.warning(f"行业分类后台刷新失败: {type(e).__name__}")
    finally:
        with _industry_refresh_lock:
            _industry_refresh_state["running"] = False


def _schedule_industry_cache_refresh(cache_path: Path) -> None:
    """缓存跨天时后台机会性刷新（节流 + 单线程），不阻塞调用方。"""
    global _industry_refresh_state
    now = time.time()
    with _industry_refresh_lock:
        st = _industry_refresh_state
        if st["running"] or now - st["ts"] < _INDUSTRY_REFRESH_COOLDOWN:
            return
        st["ts"] = now
        st["running"] = True
    threading.Thread(target=_refresh_industry_cache_worker, args=(cache_path,), daemon=True).start()


def fetch_stock_industry_map(codes: list[str]) -> dict[str, str]:
    """批量获取个股所属行业（本地缓存 + 跨天后台机会性刷新）

    行业分类（f100）稳定，读缓存即用、不做日期校验——push2 被封时（见 memory
    project-em-push2-blocked）也能正常返回旧缓存。缓存跨天时后台机会性尝试刷新，
    刷新成功则下次调用拿到更全的数据，失败静默用旧缓存。

    Args:
        codes: 股票代码列表

    Returns:
        {code: industry} 映射字典
    """
    import json

    today = datetime.now().strftime("%Y%m%d")
    cache_dir = Path(__file__).resolve().parent.parent / "state"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / "industry_cache.json"

    full_map: dict[str, str] = {}
    cached_date = ""
    if cache_path.exists():
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            cached_date = str(cached.get("_date") or "")
            full_map = {k: v for k, v in cached.items() if not k.startswith("_")}
        except Exception:
            full_map = {}

    if not full_map:
        # 缓存缺失 → 同步拉取建库（首次），失败返回空
        full_map = _fetch_industry_map_online()
        if full_map:
            try:
                _write_industry_cache(cache_path, full_map)
                log.info(f"行业分类已缓存: {len(full_map)} 只个股 → {cache_path}")
            except Exception:
                pass
    elif cached_date != today:
        # 缓存跨天 → 后台机会性刷新（不阻塞），先返回旧缓存
        _schedule_industry_cache_refresh(cache_path)

    return {code: full_map[code] for code in codes if code in full_map}


def fetch_stock_listing_date_map(codes: list[str]) -> dict[str, str]:
    """批量获取个股上市日期（带日级缓存，用于新股/次新股过滤）

    数据源：东方财富 clist 全 A 股列表（f26=上市日期 YYYYMMDD）。
    首次调用拉取全市场并缓存到 state/listing_cache.json，同日后续调用直接读缓存。

    Args:
        codes: 股票代码列表

    Returns:
        {code: 上市日期(YYYYMMDD)} 映射字典
    """
    import json
    from pathlib import Path

    today = datetime.now().strftime("%Y%m%d")
    cache_dir = Path(__file__).resolve().parent.parent / "state"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / "listing_cache.json"

    full_map: dict[str, str] = {}
    if cache_path.exists():
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if cached.get("_date") == today:
                full_map = {k: v for k, v in cached.items() if not k.startswith("_")}
        except Exception:
            pass

    if not full_map:
        try:
            # f26=上市日期。原直连 push2 的 clist（被断连），改用 push2delay 分页拉取
            items = _fetch_em_clist(
                fs="m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23",
                fields="f12,f14,f26",
                fid="f12",
            )
            for item in items:
                code = str(item.get("f12", ""))
                list_date = item.get("f26")
                if code and list_date not in (None, "", "-"):
                    full_map[code] = str(list_date)
            if full_map:
                cache_data = {"_date": today, **full_map}
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(cache_data, f, ensure_ascii=False)
                log.info(f"上市日期已缓存: {len(full_map)} 只个股 → {cache_path}")
        except Exception as e:
            # 东财 push2 clist 断连，安静失败即可（未过滤次新股，不影响主流程）
            log.warning(f"东财上市日期列表不可达，跳过: {type(e).__name__}")
            return {}

    return {code: full_map[code] for code in codes if code in full_map}


def _etf_name_to_industry(name: str) -> str:
    """从 ETF 名称推断所属行业板块"""
    mapping = {
        "银行": "银行", "金融": "银行",
        "芯片": "半导体", "半导体": "半导体",
        "证券": "券商", "券商": "券商",
        "军工": "军工", "国防": "军工",
        "医药": "医药", "医疗": "医药", "生物医药": "医药",
        "白酒": "酿酒", "酒": "酿酒",
        "新能源": "新能源", "光伏": "新能源", "锂电": "新能源",
        "人工智能": "人工智能", "AI": "人工智能",
        "通信": "通信", "5G": "通信",
        "消费": "消费", "食品饮料": "食品饮料", "食品": "食品饮料",
        "汽车": "汽车", "智能汽车": "汽车", "新能源车": "汽车",
        "养殖": "农牧", "农业": "农牧",
        "房地产": "房地产", "地产": "房地产",
        "煤炭": "煤炭", "有色": "有色", "钢铁": "钢铁", "稀土": "有色",
        "化工": "化工",
        "传媒": "传媒", "游戏": "传媒",
        "计算机": "计算机", "软件": "计算机", "信创": "计算机",
        "电力": "电力", "绿色电力": "电力",
        "恒生科技": "港股科技", "港股科技": "港股科技",
        "恒生互联": "港股互联网", "港股互联网": "港股互联网",
        "恒生中国": "港股", "H股": "港股",
        "恒生": "港股", "中概": "中概互联",
        "科技": "科技", "科创": "科创",
        "消费电子": "消费电子", "消电": "消费电子",
        "红利": "红利", "中证红利": "红利",
        "创业板50": "创业板50", "创业": "创业板", "创成长": "创业板",
        "沪深300": "沪深300", "上证50": "上证50", "中证500": "中证500", "中证1000": "中证1000",
        "红利低波": "红利",
        "兴全趋势": "混合基金",
        "华夏翔阳": "混合基金",
    }
    for keyword, sector in mapping.items():
        if keyword in name:
            return sector
    return ""


def fetch_etf_spot_snapshot() -> list[dict]:
    """获取全市场 ETF 实时快照（规模/折溢价/份额/单日资金流一次拿全）

    数据源：东方财富 fund_etf_spot_em（akshare，push2delay 域名，一次调用返回
    全市场约 1600 只 ETF 的实时行情 + IOPV/折价率 + 最新份额/流通市值/总市值
    + 主力净流入等）。这是 ETF 筛选「流动性+规模」硬门槛和「资金流+份额」
    维度的免费数据源，无需 MX_APIKEY。

    失败时回退到 etf_screener._get_etf_list()（新浪源，仅有行情/成交额/成交量，
    无规模/折溢价/份额/资金流字段）。

    Returns:
        [{code, name, price, change_pct, amount, volume, turnover, mktcap,
          share, premium, iopv, main_net, main_pct, data_date}]，按成交额降序。
    """
    import akshare as ak

    try:
        df = ak.fund_etf_spot_em()
        if df is None or len(df) == 0:
            log.warning("fund_etf_spot_em 返回空，回退新浪 ETF 列表")
            return _etf_list_fallback()
        rows: list[dict] = []
        for _, r in df.iterrows():
            code = str(r.get("代码", "") or "").strip()
            if not code:
                continue
            rows.append({
                "code": code,
                "name": str(r.get("名称", "") or "").strip(),
                "price": _safe_float(r.get("最新价")),
                "change_pct": _safe_float(r.get("涨跌幅")),
                "amount": _safe_float(r.get("成交额")),
                "volume": _safe_float(r.get("成交量")),
                "turnover": _safe_float(r.get("换手率")),
                "mktcap": _safe_float(r.get("总市值")),
                "share": _safe_float(r.get("最新份额")),
                "premium": _safe_float(r.get("基金折价率")),
                "iopv": _safe_float(r.get("IOPV实时估值")),
                "main_net": _safe_float(r.get("主力净流入-净额")),
                "main_pct": _safe_float(r.get("主力净流入-净占比")),
                "data_date": str(r.get("数据日期", "") or ""),
            })
        rows.sort(key=lambda x: x["amount"] or 0, reverse=True)
        log.info(f"ETF 快照已获取: {len(rows)} 只（fund_etf_spot_em）")
        return rows
    except Exception as e:
        log.warning(f"fund_etf_spot_em 获取失败: {type(e).__name__}，回退新浪 ETF 列表")
        return _etf_list_fallback()


def _etf_list_fallback() -> list[dict]:
    """回退数据源：新浪 ETF 列表（仅行情/成交额，无规模/折溢价/份额/资金流）"""
    try:
        from app.etf_screener import _get_etf_list
        etfs = _get_etf_list()
    except Exception as e:
        log.warning(f"新浪 ETF 列表回退失败: {type(e).__name__}")
        return []
    rows: list[dict] = []
    for e in etfs:
        rows.append({
            "code": str(e.get("code", "") or ""),
            "name": str(e.get("name", "") or ""),
            "price": e.get("price"),
            "change_pct": e.get("change_pct"),
            "amount": e.get("amount"),
            "volume": e.get("volume"),
            "turnover": None,
            "mktcap": None,
            "share": None,
            "premium": None,
            "iopv": None,
            "main_net": None,
            "main_pct": None,
            "data_date": "",
        })
    log.info(f"ETF 快照（新浪回退）: {len(rows)} 只")
    return rows


def enrich_quotes_with_industry(quotes: list[Quote]) -> None:
    """为 Quote 列表补充行业分类（原地修改）

    优先用 ETF 名称推断，个股回退到东方财富行业映射。
    """
    from app.models import Quote
    etf_codes: list[str] = []
    stock_codes: list[str] = []
    for q in quotes:
        if q.industry:
            continue
        # ETF 用名称推断
        inferred = _etf_name_to_industry(q.name)
        if inferred:
            q.industry = inferred
        else:
            stock_codes.append(q.code)

    if stock_codes:
        industry_map = fetch_stock_industry_map(stock_codes)
        for q in quotes:
            if not q.industry and q.code in industry_map:
                q.industry = industry_map[q.code]


# 字段映射：f12=板块代码 f14=板块名称 f3=涨跌幅 f6=成交额(元)
#          f62=主力净流入(元) f104=上涨家数 f105=下跌家数 f128=领涨股 f136=领涨股涨跌幅
_EM_BOARD_FIELDS = "f12,f14,f3,f6,f62,f104,f105,f128,f136"


def _fetch_sector_boards_raw() -> list[SectorBoard]:
    """从东方财富 clist 接口拉取行业板块（t:2）全量列表"""
    items = _fetch_em_clist(fs="m:90 t:2", fields=_EM_BOARD_FIELDS, fid="f3", max_pages=8)
    boards: list[SectorBoard] = []
    for it in items:
        boards.append(SectorBoard(
            code=str(it.get("f12", "")),
            name=str(it.get("f14", "")),
            change_pct=_safe_float(it.get("f3")),
            amount=_safe_float(it.get("f6")),
            leader_stock=str(it.get("f128", "")),
            leader_change_pct=_safe_float(it.get("f136")),
            main_net_inflow=_safe_float(it.get("f62")),
            stock_count=int(it.get("f104", 0) or 0) + int(it.get("f105", 0) or 0),
        ))
    return boards


def fetch_sector_boards() -> list[SectorBoard]:
    """获取东方财富行业板块实时数据（带内存缓存 5 分钟）

    Returns:
        SectorBoard 列表，按涨跌幅降序排列
    """
    global _sector_cache
    now = time.time()
    if now - _sector_cache["_ts"] < _SECTOR_CACHE_TTL and _sector_cache["_data"]:
        return _sector_cache["_data"]

    boards = _fetch_sector_boards_raw()
    if boards:
        boards.sort(key=lambda b: b.change_pct or 0, reverse=True)
        _sector_cache = {"_ts": now, "_data": boards}
        log.debug(f"行业板块数据已更新: {len(boards)} 个板块")
        return boards

    # 负缓存：失败也刷新时间戳，避免有旧数据时每个扫描周期都空转重试
    _sector_cache["_ts"] = now
    log.warning("行业板块数据获取失败（push2delay/push2 均不可用），返回缓存/空数据")
    return _sector_cache["_data"]


def _safe_float(val) -> Optional[float]:
    """安全转换为 float"""
    if val is None:
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


_SECTOR_TYPE_MAP = {"行业资金流": "2", "概念资金流": "3", "地域资金流": "1"}
# indicator -> (fid0 排序字段, stat, 涨跌幅字段, 主力净额字段, 主力净占比字段, 最大股字段)
_SECTOR_FLOW_KEYS = {
    "今日": ("f62", "1", "f3", "f62", "f184", "f204"),
    "5日": ("f164", "5", "f109", "f164", "f165", "f257"),
    "10日": ("f174", "10", "f160", "f174", "f175", "f260"),
}
_SECTOR_FLOW_FIELDS = {
    "今日": "f12,f14,f2,f3,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f204,f205,f124",
    "5日": "f12,f14,f2,f109,f164,f165,f166,f167,f168,f169,f170,f171,f172,f173,f257,f258,f124",
    "10日": "f12,f14,f2,f160,f174,f175,f176,f177,f178,f179,f180,f181,f182,f183,f260,f261,f124",
}


def fetch_sector_fund_flow_rank(
    indicator: str = "5日", sector_type: str = "行业资金流"
) -> list[SectorFundFlow]:
    """获取东财板块资金流排名（行业板块），直连 push2 clist 接口。

    用于「资金潜伏板块」判断：主力净流入多、但涨幅小的板块，说明资金在悄悄吸筹。

    绕过 akshare 的 stock_sector_fund_flow_rank：其首个请求不带 timeout，
    push2 断连时可能无限挂起。此处用 eastmoney_client（带超时 + 有限重试），
    并按字段 key（f14/f109/f164...）解析，规避 akshare 按列位置映射的脆弱性。

    Args:
        indicator: 回看周期 {"今日", "5日", "10日"}，默认 5日（多日持续净流入更稳）
        sector_type: 板块类型 {"行业资金流", "概念资金流", "地域资金流"}

    Returns:
        SectorFundFlow 列表（按主力净流入降序），失败返回空列表
    """
    if indicator not in _SECTOR_FLOW_KEYS:
        indicator = "5日"
    sector_code = _SECTOR_TYPE_MAP.get(sector_type, "2")
    fid0, stat, change_key, net_key, pct_key, top_key = _SECTOR_FLOW_KEYS[indicator]
    fields = _SECTOR_FLOW_FIELDS[indicator]

    params = {
        "pn": "1",
        "pz": "100",
        "po": "1",
        "np": "1",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "fltt": "2",
        "invt": "2",
        "fid0": fid0,
        "fs": f"m:90 t:{sector_code}",
        "stat": stat,
        "fields": fields,
        "rt": "52975239",
    }

    all_items: list[dict] = []
    # 实时子域 push2 易被反爬断连(RemoteDisconnected)，优先 push2delay、失败回退 push2
    for host in _EM_CLIST_HOSTS:
        all_items = []
        try:
            resp = eastmoney_client.get(host, params=params, timeout=15)
            if resp is None:
                continue
            data = resp.json().get("data") or {}
            total = int(data.get("total") or 0)
            diff = data.get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            all_items.extend(diff)

            for page in range(2, (total + 99) // 100 + 1):
                params["pn"] = str(page)
                resp = eastmoney_client.get(host, params=params, timeout=15)
                if resp is None:
                    break
                data = resp.json().get("data") or {}
                diff = data.get("diff") or []
                if isinstance(diff, dict):
                    diff = list(diff.values())
                all_items.extend(diff)
        except Exception as e:
            log.warning(f"东财板块资金流不可达（{host}）: {type(e).__name__}")
            continue
        if all_items:
            break

    if not all_items:
        log.warning("东财板块资金流不可达（push2delay/push2 均失败），返回空")
        return []

    flows: list[SectorFundFlow] = []
    for item in all_items:
        name = str(item.get("f14", "") or "").strip()
        if not name:
            continue
        flows.append(SectorFundFlow(
            code=str(item.get("f12", "") or "").strip(),
            name=name,
            change_pct=_safe_float(item.get(change_key)),
            main_net=_safe_float(item.get(net_key)),
            main_pct=_safe_float(item.get(pct_key)),
            top_stock=str(item.get(top_key, "") or "").strip(),
        ))
    flows.sort(key=lambda s: (s.main_net or 0.0), reverse=True)
    return flows


# ============================================================
# 板块资金流排名兜底：东财 push2 被 IP 封锁时的本地缓存快照 + 妙想逐板块
# ============================================================

# 妙想逐板块兜底候选：东财行业名（Miaoxiang 能识别的常见行业子集）
_MX_SECTOR_FALLBACK_LIST = [
    "银行", "证券", "保险", "白酒", "医药生物", "医疗器械", "化学制药", "生物制品",
    "新能源", "光伏设备", "电池", "汽车整车", "汽车零部件", "半导体", "消费电子",
    "通信设备", "软件开发", "计算机设备", "军工", "电力", "房地产", "钢铁",
    "有色", "煤炭行业", "石油石化", "基础化工", "食品饮料", "家电",
]


def _sector_flow_cache_path() -> Path:
    return Path(__file__).resolve().parent.parent / "state" / "sector_flow_cache.json"


def _write_sector_flow_cache(flows: list[SectorFundFlow], indicator: str, sector_type: str) -> None:
    """东财实时板块资金流结果原子落盘，供 push2 被封时做缓存快照兜底（best-effort）。"""
    import json
    try:
        p = _sector_flow_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "_ts": time.time(),
            "_time_str": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "_date": datetime.now().strftime("%Y%m%d"),
            "indicator": indicator,
            "sector_type": sector_type,
            "items": [
                {
                    "code": f.code, "name": f.name,
                    "change_pct": f.change_pct, "main_net": f.main_net,
                    "main_pct": f.main_pct, "top_stock": f.top_stock,
                }
                for f in flows
            ],
        }
        tmp = p.with_name(p.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        tmp.replace(p)
    except Exception as e:
        log.debug(f"板块资金流缓存写失败: {e}")


def _read_sector_flow_cache(indicator: str, sector_type: str) -> tuple[list[SectorFundFlow], str]:
    """读缓存快照；匹配 indicator/sector_type 且未过期时返回 (flows, 时间串)，否则 ([], "")。"""
    import json
    try:
        p = _sector_flow_cache_path()
        if not p.exists():
            return [], ""
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("indicator") != indicator or data.get("sector_type") != sector_type:
            return [], ""
        ts = float(data.get("_ts") or 0)
        if ts <= 0:
            return [], ""
        if indicator == "今日":
            # 盘中快照仅当日有效
            if data.get("_date") != datetime.now().strftime("%Y%m%d"):
                return [], ""
        else:
            # 5日/10日多日聚合跨日仍可用，24h 内视为新鲜
            if time.time() - ts > 24 * 3600:
                return [], ""
        flows = [
            SectorFundFlow(
                code=str(it.get("code") or ""),
                name=str(it.get("name") or ""),
                change_pct=_safe_float(it.get("change_pct")),
                main_net=_safe_float(it.get("main_net")),
                main_pct=_safe_float(it.get("main_pct")),
                top_stock=str(it.get("top_stock") or ""),
            )
            for it in (data.get("items") or [])
        ]
        return flows, str(data.get("_time_str") or "")
    except Exception as e:
        log.debug(f"板块资金流缓存读失败: {e}")
        return [], ""


def _fetch_sector_flow_miaoxiang(indicator: str = "5日") -> list[SectorFundFlow]:
    """妙想逐板块兜底：逐个查主流行业主力净流入，按净流入降序返回子集排名。

    东财 push2 被 IP 封锁时，妙想走服务端转发（不受封锁）。注意妙想对「X板块资金流向」
    （不带周期）返回的是 headName 标注区间（如 2026-12-04至2026-12-11）的**区间累计**，
    rawTable 每个字段只有一个聚合值，并非逐日序列——原来按天切片会把「今日」错算成 6 日累计。
    故这里按 indicator 显式指定查询口径：今日→「今日」、5日→「近5日」、10日→「近10日」，
    返回的 vals 即该窗口合计，直接累加。涨跌幅/净占比/最大股不在此接口内，对应字段留空。
    需 .env 配置 MX_APIKEY，无 key 返回 []。
    """
    import os
    from concurrent.futures import ThreadPoolExecutor
    from app.miaoxiang import MXClient

    keys = [k for k in (os.environ.get("MX_APIKEY"), os.environ.get("MX_APIKEY_2")) if k]
    if not keys:
        return []
    client = MXClient(keys)
    # 按周期显式指定查询口径，避免「不带周期」查询返回区间累计被误当今日
    _suffix = {"今日": "板块资金流向 今日", "10日": "板块近10日资金流向"}
    q_suffix = _suffix.get(indicator, "板块近5日资金流向")

    def _query_one(sector: str) -> Optional[SectorFundFlow]:
        try:
            time.sleep(0.35)  # 降频，避免妙想限流
            result = client.query(f"{sector}{q_suffix}")
            if not result or result.get("status") != 0:
                return None
            dto_list = (
                (result.get("data") or {}).get("data", {})
                .get("searchDataResultDTO", {}).get("dataTableDTOList") or []
            )
            if not dto_list:
                return None
            dto = dto_list[0]
            # 定位「主力净流入资金」字段（returnSourceCode=INFLOWQ），拿对应 returnCode
            inflow_code = None
            for f in (dto.get("fieldSet") or []):
                if f.get("returnSourceCode") == "INFLOWQ" or "主力净流入" in str(f.get("returnName") or ""):
                    inflow_code = str(f.get("returnCode") or "")
                    break
            if not inflow_code:
                return None
            vals = (dto.get("rawTable") or {}).get(inflow_code)
            if not isinstance(vals, list) or not vals:
                return None
            # vals 已是该周期窗口的合计（单元素），直接累加以兼容可能的多元素返回
            total = 0.0
            got = 0
            for v in vals:
                n = _safe_float(v)
                if n is None:
                    continue
                total += n
                got += 1
            if not got:
                return None
            return SectorFundFlow(code="", name=sector, main_net=total)
        except Exception as e:
            log.debug(f"妙想板块资金流查询失败 {sector}: {e}")
            return None

    flows: list[SectorFundFlow] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_query_one, s) for s in _MX_SECTOR_FALLBACK_LIST]
        for fut in futures:
            try:
                r = fut.result(timeout=30)
                if r is not None:
                    flows.append(r)
            except Exception:
                pass

    flows.sort(key=lambda s: (s.main_net or 0.0), reverse=True)
    return flows


def fetch_sector_fund_flow_rank_with_fallback(
    indicator: str = "5日", sector_type: str = "行业资金流"
) -> tuple[list[SectorFundFlow], str]:
    """板块资金流排名 + 三级兜底，返回 (flows, source)。

    顺序：① 东财 push2 实时 → ② 本地缓存快照 → ③ 妙想逐板块（仅行业板块支持）。
    source 取值：'东财实时' / '缓存快照(时间)' / '妙想逐板块' / ''（全部失败）。
    """
    flows = fetch_sector_fund_flow_rank(indicator, sector_type)
    if flows:
        _write_sector_flow_cache(flows, indicator, sector_type)
        return flows, "东财实时"

    cached, ts = _read_sector_flow_cache(indicator, sector_type)
    if cached:
        return cached, f"缓存快照({ts})"

    # 妙想逐板块仅覆盖行业板块（概念/地域无对应子集清单）
    if sector_type == "行业资金流":
        mflows = _fetch_sector_flow_miaoxiang(indicator)
        if mflows:
            return mflows, "妙想逐板块"
    return [], ""


# 个股主力净流入字段（东财 clist）：今日 f62 / 5日 f164 / 10日 f174
_STOCK_FLOW_NET = {"今日": "f62", "5日": "f164", "10日": "f174"}
# 个股 clist 字段：代码/名称/现价/涨跌幅/成交额/换手率/量比/PE动/PB/总市值/流通市值
_STOCK_FLOW_FIELDS = "f12,f14,f2,f3,f6,f8,f10,f9,f23,f20,f21"


def fetch_board_constituent_flow(board_code: str, indicator: str = "10日") -> list[dict]:
    """获取板块成分股按主力净流入降序的列表（东财 clist b:板块代码）

    用于「资金强势选股」：在热门板块内按主力净流入取前 N% 个股。

    Args:
        board_code: 板块代码（如 BK0477，来自 SectorFundFlow.code）
        indicator: 回看周期 {"今日", "5日", "10日"}，默认 10日

    Returns:
        dict 列表（按主力净流入降序），每项含：
            code, name, price, change_pct, amount, turnover_rate, vol_ratio,
            pe, pb, total_mcap, float_mcap, main_net
        失败/无数据返回空列表
    """
    net_key = _STOCK_FLOW_NET.get(indicator, "f174")
    fields = _STOCK_FLOW_FIELDS + "," + net_key
    items = _fetch_em_clist(fs=f"b:{board_code}", fields=fields, fid=net_key, max_pages=8)
    if not items:
        return []

    rows: list[dict] = []
    for it in items:
        code = str(it.get("f12", "") or "").strip()
        if not code:
            continue
        rows.append({
            "code": code,
            "name": str(it.get("f14", "") or "").strip(),
            "price": _safe_float(it.get("f2")),
            "change_pct": _safe_float(it.get("f3")),
            "amount": _safe_float(it.get("f6")),
            "turnover_rate": _safe_float(it.get("f8")),
            "vol_ratio": _safe_float(it.get("f10")),
            "pe": _safe_float(it.get("f9")),
            "pb": _safe_float(it.get("f23")),
            "total_mcap": _safe_float(it.get("f20")),
            "float_mcap": _safe_float(it.get("f21")),
            "main_net": _safe_float(it.get(net_key)),
        })
    rows.sort(key=lambda r: (r["main_net"] or 0.0), reverse=True)
    return rows


def fetch_major_indices() -> list[Quote]:
    """批量获取核心大盘指数

    Returns:
        Quote 列表（上证、深证、创业板、科创50、沪深300、中证500、中证1000）
    """
    indices = [
        WatchItem(name="上证指数", code="000001", market="SH", type="指数"),
        WatchItem(name="深证成指", code="399001", market="SZ", type="指数"),
        WatchItem(name="创业板指", code="399006", market="SZ", type="指数"),
        WatchItem(name="创业板50", code="399673", market="SZ", type="指数"),
        WatchItem(name="科创50", code="000688", market="SH", type="指数"),
        WatchItem(name="沪深300", code="000300", market="SH", type="指数"),
        WatchItem(name="中证500", code="000905", market="SH", type="指数"),
        WatchItem(name="中证1000", code="000852", market="SH", type="指数"),
    ]
    try:
        return fetch_quotes_rich(indices)
    except Exception:
        return []


# 大盘指数K线缓存
_index_klines_cache: dict = {"_ts": 0, "_data": {}}
_INDEX_KLINES_TTL = 600  # 10分钟


def fetch_index_klines(codes: list[str]) -> dict[str, list]:
    """批量获取大盘指数60日K线（带缓存）"""
    global _index_klines_cache
    now = time.time()
    if now - _index_klines_cache["_ts"] < _INDEX_KLINES_TTL and _index_klines_cache["_data"]:
        return {k: v for k, v in _index_klines_cache["_data"].items() if k in codes}

    from app.technical import fetch_historical_kline
    result = {}
    for code in codes:
        market = "SH" if code.startswith(("0", "5", "6", "9")) else "SZ"
        try:
            kls = fetch_historical_kline(code, market, days=60)
            if kls:
                result[code] = kls
        except Exception:
            pass
    _index_klines_cache = {"_ts": now, "_data": result}
    return result


# 两融数据缓存
_margin_cache: dict = {"_ts": 0.0, "_data": None}
_MARGIN_CACHE_TTL = 1800  # 30分钟（两融是日频数据）


def fetch_margin_data(force_refresh: bool = False) -> Optional["MarginData"]:
    """获取全市场两融数据（融资融券余额，替代已停披露的北向资金）

    数据来源：上交所 + 深交所融资融券余额（AKShare）
    日频数据，带30分钟缓存。

    Returns:
        MarginData 或 None（获取失败）
    """
    global _margin_cache
    now = time.time()
    if (not force_refresh and _margin_cache["_data"] is not None
            and now - _margin_cache["_ts"] < _MARGIN_CACHE_TTL):
        return _margin_cache["_data"]

    try:
        import akshare as ak
        from datetime import datetime as _dt, timedelta

        # 上交所 + 深交所两融数据（两接口签名不同）
        end = _dt.now()
        start = end - timedelta(days=30)
        sh_df = ak.stock_margin_sse(start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"))
        # 深交所接口只接受单日 date，回溯找最近有数据的一天
        sz_df = None
        for back in range(0, 10):
            d = (end - timedelta(days=back)).strftime("%Y%m%d")
            try:
                sz_df = ak.stock_margin_szse(date=d)
                if sz_df is not None and not sz_df.empty:
                    break
            except Exception:
                continue
        if sz_df is None:
            sz_df = ak.stock_margin_szse()  # 默认日期兜底

        # 取最新一条（两市日期可能不同，用最新的一天）
        if sh_df.empty and sz_df.empty:
            return _margin_cache["_data"]

        # 上交所接口按日期倒序返回（最新在前），统一升序，避免 iloc[-1] 取到窗口内最早一天
        if not sh_df.empty and "信用交易日期" in sh_df.columns:
            sh_df = sh_df.sort_values("信用交易日期").reset_index(drop=True)

        # 上交所：数值单位是「元」，需除以 1e8 转亿
        sh_latest = sh_df.iloc[-1] if not sh_df.empty else None
        sh_prev = sh_df.iloc[-2] if len(sh_df) >= 2 else None
        # 深交所：数值单位已是「亿元」
        sz_latest = sz_df.iloc[-1] if (sz_df is not None and not sz_df.empty) else None

        fin_bal_yi = 0.0    # 融资余额（亿）
        prev_fin_bal_yi = 0.0
        sec_bal_yi = 0.0    # 融券余额（亿）
        date = ""

        # 上交所（元 → 亿）
        if sh_latest is not None:
            fin_bal_yi += float(sh_latest.get("融资余额", 0) or 0) / 1e8
            sec_bal_yi += float(sh_latest.get("融券余量金额", 0) or 0) / 1e8
            if sh_prev is not None:
                prev_fin_bal_yi += float(sh_prev.get("融资余额", 0) or 0) / 1e8
            date = str(sh_latest.get("信用交易日期", "")) or date

        # 深交所（已是亿元）
        if sz_latest is not None:
            fin_bal_yi += float(sz_latest.get("融资余额", 0) or 0)
            sec_bal_yi += float(sz_latest.get("融券余额", 0) or 0)

        # 融资净买入 = 两市今日融资余额 - 昨日融资余额
        sh_fin_today = 0.0
        sh_fin_prev = 0.0
        if sh_latest is not None:
            sh_fin_today = float(sh_latest.get("融资余额", 0) or 0) / 1e8
        if sh_prev is not None:
            sh_fin_prev = float(sh_prev.get("融资余额", 0) or 0) / 1e8
        net_buy = sh_fin_today - sh_fin_prev if sh_fin_prev > 0 else 0.0
        # 深交所按单日拉取，补拉上交所前一日以合成两市合计净买入
        if sh_prev is not None and sz_latest is not None:
            try:
                _prev_date = str(sh_prev.get("信用交易日期", "")).strip()
                sz_prev_df = ak.stock_margin_szse(date=_prev_date)
                if sz_prev_df is not None and not sz_prev_df.empty:
                    net_buy += (
                        float(sz_latest.get("融资余额", 0) or 0)
                        - float(sz_prev_df.iloc[0].get("融资余额", 0) or 0)
                    )
            except Exception:
                pass
        total = fin_bal_yi + sec_bal_yi

        data = MarginData(
            financing_balance=round(fin_bal_yi, 1),
            financing_net_buy=round(net_buy, 1),
            securities_lending_balance=round(sec_bal_yi, 1),
            total_balance=round(total, 1),
            date=date,
        )
        _margin_cache = {"_ts": now, "_data": data}
        return data
    except Exception as e:
        log.debug(f"两融数据获取失败: {e}")
        return _margin_cache["_data"]


# ============================================================
# 个股两融明细（融资融券，日频，T+1 披露）
# ============================================================

_stock_margin_cache: dict = {"_ts": 0.0, "_data": None}
_STOCK_MARGIN_CACHE_TTL = 1800  # 30分钟


def _margin_detail_sse(date: str):
    """上交所个股融资融券明细（AKShare）"""
    import akshare as ak
    return ak.stock_margin_detail_sse(date=date)


def _margin_detail_szse(date: str):
    """深交所个股融资融券明细（AKShare）"""
    import akshare as ak
    return ak.stock_margin_detail_szse(date=date)


def _latest_margin_detail(fetch_fn, days: int = 12):
    """回溯查找最近一个有数据的交易日，返回 (date, df) 或 ("", None)"""
    from datetime import datetime as _dt, timedelta
    end = _dt.now()
    for back in range(0, days):
        d = (end - timedelta(days=back)).strftime("%Y%m%d")
        try:
            df = fetch_fn(d)
            if df is not None and not df.empty:
                return d, df
        except Exception:
            continue
    return "", None


def _norm_margin_df(df):
    """归一化个股两融明细 DataFrame → dict[code, (name, 融资余额, 融券余额, 融券余量)]

    两接口（上交所/深交所）字段名与单位略有差异，此处统一为元/股。
    """
    result = {}
    if df is None or df.empty:
        return result

    def _col(*names):
        for n in names:
            if n in df.columns:
                return df[n]
        return None

    def _num(series, idx):
        if series is None:
            return 0.0
        try:
            v = float(series.iloc[idx])
            return v if v == v else 0.0  # NaN 防护
        except (ValueError, TypeError):
            return 0.0

    codes = _col("证券代码", "标的证券代码")
    names = _col("证券简称", "标的证券简称")
    fin_bal = _col("融资余额")
    sec_bal = _col("融券余额")
    sec_vol = _col("融券余量")

    for i in range(len(df)):
        raw = str(codes.iloc[i]).strip() if codes is not None else ""
        code = raw.zfill(6) if raw else ""
        if not code:
            continue
        name = str(names.iloc[i]).strip() if names is not None else ""
        result[code] = (name, _num(fin_bal, i), _num(sec_bal, i), _num(sec_vol, i))
    return result


def fetch_stock_margin_detail(force_refresh: bool = False) -> dict[str, "StockMarginData"]:
    """获取全市场个股两融明细（融资融券，最新可用日 + 前一日差额计算净买入）

    数据来源：上交所 + 深交所个股融资融券明细（AKShare），T+1 披露、日频。
    缓存 30 分钟。融资净买入 = 最新日融资余额 - 前一日融资余额（逐标的）。

    Returns:
        dict[code, StockMarginData]：仅含披露中有数据的标的。
    """
    global _stock_margin_cache
    now = time.time()
    if (not force_refresh and _stock_margin_cache["_data"] is not None
            and now - _stock_margin_cache["_ts"] < _STOCK_MARGIN_CACHE_TTL):
        return _stock_margin_cache["_data"]

    try:
        from datetime import datetime as _dt, timedelta
        result: dict[str, StockMarginData] = {}

        for fetch_fn in (_margin_detail_sse, _margin_detail_szse):
            date, df = _latest_margin_detail(fetch_fn)
            if not df:
                continue

            # 前一日（用于逐标的融资净买入差额）
            prev = {}
            dt0 = _dt.strptime(date, "%Y%m%d")
            for back in range(1, 12):
                d = (dt0 - timedelta(days=back)).strftime("%Y%m%d")
                try:
                    pdf = fetch_fn(d)
                    if pdf is not None and not pdf.empty:
                        prev = _norm_margin_df(pdf)
                        break
                except Exception:
                    continue

            latest = _norm_margin_df(df)
            for code, (name, fin_bal, sec_bal, sec_vol) in latest.items():
                prev_fin = prev.get(code, (None, 0.0, 0.0, 0.0))[1]
                net_buy = fin_bal - prev_fin if code in prev else 0.0
                result[code] = StockMarginData(
                    code=code,
                    name=name,
                    financing_balance=fin_bal,
                    financing_net_buy=net_buy,
                    securities_lending_balance=sec_bal,
                    securities_lending_volume=sec_vol,
                    date=date,
                )

        _stock_margin_cache = {"_ts": now, "_data": result}
        return result
    except Exception as e:
        log.debug(f"个股两融明细获取失败: {e}")
        return _stock_margin_cache["_data"] or {}

