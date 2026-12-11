"""
技术分析模块 —— 纯 Python 实现常见技术指标

不依赖 numpy/pandas，保持依赖最小。
提供 K线数据获取、RSI、MACD、KDJ、支撑/压力位计算。
"""

from __future__ import annotations
import enum
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import requests

from app.models import KlineData, Quote, TechnicalSummary
from app.http_client import sina_client
from app.utils import log


def estimate_full_day_volume(quote: Quote) -> Optional[float]:
    """估算全天成交量（用于午盘时段）

    午盘时 quote.volume 只有半天量，直接与历史全日均量对比会导致量比虚低。
    如果当前是午盘（< 12:30），将当前量乘以 2 作为全天量估算。

    Returns:
        估算的全天成交量，如果已是收盘后则返回原始 volume
    """
    if quote.volume is None or quote.volume <= 0:
        return None
    now = datetime.now()
    if now.hour < 12 or (now.hour == 12 and now.minute < 30):
        return quote.volume * 2
    return quote.volume


# ============================================================
# K线数据获取
# ============================================================

# 腾讯分钟K线（ifzq.gtimg.cn/appstock/app/kline/mkline）
_TENCENT_KLINE_API = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
_TENCENT_MINUTE_KEY = {1: "m1", 5: "m5", 15: "m15", 30: "m30", 60: "m60"}
_TENCENT_KLINE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://stockapp.finance.qq.com/",
}


def _tencent_symbol(code: str, market: str) -> str:
    """6 位代码 → 腾讯 K 线 symbol（sh601899 / sz159915）。"""
    m = str(market or "").lower()
    return f"{m}{code}" if m in ("sh", "sz") else f"sh{code}"


def _sina_kline_get(url: str, retries: int = 0):
    """新浪 K 线请求，可选指数退避 + 抖动重试（应对 456 限流）。

    日线不重试（失败立即走同花顺兜底，避免拖慢）；分钟线重试 2 次，
    因为分钟线无同花顺兜底，而 456 是临时限流，退避重试通常能救回。
    """
    resp = sina_client.get(url)
    for attempt in range(retries):
        if resp is not None:
            break
        delay = 2.0 * (2 ** attempt) + random.uniform(0, 1.0)
        log.warning(f"新浪K线请求失败(疑似456限流)，{delay:.1f}s 后重试({attempt + 1}/{retries})...")
        time.sleep(delay)
        resp = sina_client.get(url)
    return resp


# ============================================================
# 分钟 K 多源熔断池（懒切换）
# ============================================================

class _SrcResult(enum.Enum):
    """分钟 K 源单次 fetch 的结果分类。"""
    OK = "ok"              # 拿到数据
    THROTTLED = "throttled"  # 明确限流信号 → 熔断换源
    TRANSIENT = "transient"  # 网络超时/重置/5xx/坏 JSON → 同源重试后可放弃本标的
    EMPTY = "empty"          # 源响应正常但该标的无数据 → 不算限流


_COOLDOWN_BASE = 30.0   # 首次限流冷却（秒）
_COOLDOWN_CAP = 120.0   # 连续限流指数退避封顶（秒）


class _MinuteSource:
    """分钟 K 数据源。子类实现 fetch()，返回 (bars|None, _SrcResult)。

    throttled_until 用 time.monotonic() 秒，<=now 视为可用；连续限流按指数退避
    延长冷却（30→60→120s 封顶），成功一次即清零。新源只需实现 fetch 并按
    priority 注册进 _MINUTE_SOURCES，路由逻辑无需改动。
    """

    def __init__(self, name: str, priority: int, disabled: bool = False):
        self.name = name
        self.priority = priority
        self.disabled = disabled
        self._throttled_until = 0.0
        self._throttle_strikes = 0

    def fetch(self, code: str, market: str, scale: int, days: int):
        raise NotImplementedError

    def _is_throttled(self, now: float) -> bool:
        return self._throttled_until > now

    def _mark_throttled(self, now: float) -> None:
        self._throttle_strikes += 1
        self._throttled_until = now + min(
            _COOLDOWN_BASE * (2 ** (self._throttle_strikes - 1)), _COOLDOWN_CAP
        )

    def _reset(self) -> None:
        self._throttle_strikes = 0
        self._throttled_until = 0.0


# 分钟 K 专用无重试 session：requests.Retry 会把 456/429 吞成异常，需裸取状态码区分「限流」。
_minute_session = requests.Session()
_MINUTE_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
_SINA_MINUTE_HEADERS = {"User-Agent": _MINUTE_UA, "Referer": "https://finance.sina.com.cn"}


def _minute_get(url: str, headers: dict):
    """无自动重试 GET，返回 Response 或 None（仅网络层失败时为 None）。"""
    try:
        return _minute_session.get(url, headers=headers, timeout=10)
    except Exception:
        return None


class _SinaMinuteSource(_MinuteSource):
    """新浪 CN_MarketData.getKLineData 分钟 K。HTTP 456 为限流信号。"""

    def fetch(self, code, market, scale, days):
        prefix = {"SH": "sh", "SZ": "sz", "HK": "hk"}.get(market, "sh")
        sina_code = f"{prefix}{code}"
        bars_per_day = 240 // scale if scale else 48
        datalen = max(days * bars_per_day, 120)
        url = (
            f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"CN_MarketData.getKLineData?symbol={sina_code}&scale={scale}"
            f"&ma=no&datalen={datalen}"
        )
        for attempt in range(3):
            resp = _minute_get(url, _SINA_MINUTE_HEADERS)
            if resp is None:  # 网络超时/连接错误
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt) + random.uniform(0, 0.5))
                continue
            if resp.status_code in (456, 429, 403, 503):
                return None, _SrcResult.THROTTLED
            if resp.status_code != 200:
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt) + random.uniform(0, 0.5))
                continue
            try:
                data = resp.json()
            except Exception:
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt) + random.uniform(0, 0.5))
                continue
            if not data:
                return None, _SrcResult.EMPTY
            results: list[KlineData] = []
            for item in data:
                results.append(KlineData(
                    date=item.get("day", ""),
                    open=_sf(item.get("open")),
                    high=_sf(item.get("high")),
                    low=_sf(item.get("low")),
                    close=_sf(item.get("close")),
                    volume=_sf(item.get("volume")),
                ))
            return results, _SrcResult.OK
        return None, _SrcResult.TRANSIENT


class _TencentMinuteSource(_MinuteSource):
    """腾讯 ifzq.gtimg.cn 分钟 K（浏览器 UA + Referer）。"""

    def fetch(self, code, market, scale, days):
        key = _TENCENT_MINUTE_KEY.get(scale, "m5")
        bars_per_day = 240 // scale if scale else 48
        lmt = max(days * bars_per_day, 120)
        sym = _tencent_symbol(code, market)
        url = f"{_TENCENT_KLINE_API}?param={sym},{key},,{lmt}"
        for attempt in range(3):
            resp = _minute_get(url, _TENCENT_KLINE_HEADERS)
            if resp is None:
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt) + random.uniform(0, 0.8))
                continue
            if resp.status_code in (429, 403, 503):
                return None, _SrcResult.THROTTLED
            if resp.status_code != 200:
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt) + random.uniform(0, 0.8))
                continue
            try:
                payload = resp.json()
            except Exception:
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt) + random.uniform(0, 0.8))
                continue
            # 腾讯 code!=0 表示错误（含限流）；code==0 但无 bars 视作该标的无数据
            if payload.get("code") not in (0, "0"):
                return None, _SrcResult.THROTTLED
            node = ((payload.get("data") or {}).get(sym) or {})
            bars = node.get(key) or []
            if not bars:
                return None, _SrcResult.EMPTY
            results: list[KlineData] = []
            for bar in bars:
                if not isinstance(bar, (list, tuple)) or len(bar) < 6:
                    continue
                ts = str(bar[0])
                # 腾讯 m5 时间形如 YYYYMMDDHHmm，转成可读格式
                date = (
                    f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}:00"
                    if len(ts) >= 12 else ts
                )
                results.append(KlineData(
                    date=date, open=_sf(bar[1]), close=_sf(bar[2]),
                    high=_sf(bar[3]), low=_sf(bar[4]), volume=_sf(bar[5]),
                ))
            if results:
                return results, _SrcResult.OK
            return None, _SrcResult.EMPTY
        return None, _SrcResult.TRANSIENT


# 分钟 K 源池：按 priority 升序选择；disabled=True 表示已知不可用（如东财 push2his 被封）。
_MINUTE_SOURCES: list[_MinuteSource] = [
    _SinaMinuteSource("sina", 1),
    _TencentMinuteSource("tencent", 2),
    # 东财/AKShare 分钟源（push2his 本机被 TCP 重置）→ 恢复后把 disabled 改 False 即可
    # _MinuteSource("eastmoney", 3, disabled=True),  # 需实现 fetch
]
_MINUTE_POOL_LOCK = threading.RLock()
_current_minute_source: Optional[_MinuteSource] = None


def _pick_first_healthy(now: float) -> Optional[_MinuteSource]:
    """按优先级返回第一个未熔断、未禁用的源；全断返回 None。"""
    for src in sorted(_MINUTE_SOURCES, key=lambda s: s.priority):
        if not src.disabled and not src._is_throttled(now):
            return src
    return None


def _ensure_current(now: float) -> Optional[_MinuteSource]:
    """懒切换：当前源仍可用则继续用；否则按优先级重选（不主动回落到高优先级源）。"""
    global _current_minute_source
    cur = _current_minute_source
    if cur is not None and not cur.disabled and not cur._is_throttled(now):
        return cur
    _current_minute_source = _pick_first_healthy(now)
    return _current_minute_source


def _pick_next_healthy(tried: set, now: float) -> Optional[_MinuteSource]:
    """返回优先级最高、未在本轮试过、且未熔断/未禁用的源；无则 None。"""
    for src in sorted(_MINUTE_SOURCES, key=lambda s: s.priority):
        if id(src) in tried or src.disabled or src._is_throttled(now):
            continue
        return src
    return None


def _fetch_minute_pooled(code: str, market: str, scale: int, days: int) -> list[KlineData]:
    """分钟 K 多源懒切换入口。

    懒切换：一直用当前源；当前源限流（THROTTLED）才熔断并按优先级换下一个可用源；
    当前源「正常但无数据」（EMPTY，如新浪不支持 scale=1）则不熔断、落下一个源。
    全断则 fail-fast 返回空，冷却到期后由下一次调用自然重试（不阻塞调用方）。
    """
    global _current_minute_source
    with _MINUTE_POOL_LOCK:
        src = _ensure_current(time.monotonic())
    if src is None:
        return []

    tried: set = set()
    while src is not None and len(tried) <= len(_MINUTE_SOURCES):
        tried.add(id(src))
        bars, result = src.fetch(code, market, scale, days)

        if result == _SrcResult.OK:
            src._reset()
            return bars or []

        # 网络瞬时错误：本标的放弃（源内部已重试），不换源
        if result == _SrcResult.TRANSIENT:
            return []

        # THROTTLED（限流）记冷却并打日志；EMPTY（正常但无数据）不熔断。两者都落下一个源。
        if result == _SrcResult.THROTTLED:
            now = time.monotonic()
            src._mark_throttled(now)
            with _MINUTE_POOL_LOCK:
                nxt = _pick_next_healthy(tried, time.monotonic())
                _current_minute_source = nxt
            if nxt is None:
                log.warning(
                    f"[分钟K熔断] {src.name} 限流(冷却{src._throttled_until - now:.0f}s) → "
                    f"全源不可用，{code} scale={scale} 本次返回空"
                )
            else:
                log.warning(
                    f"[分钟K熔断] {src.name} 限流(冷却{src._throttled_until - now:.0f}s) → "
                    f"切换 {nxt.name}"
                )
            src = nxt
            continue

        # EMPTY：源正常但该标的无数据，不熔断，落下一个源
        src._reset()
        with _MINUTE_POOL_LOCK:
            src = _pick_next_healthy(tried, time.monotonic())
            _current_minute_source = src

    return []


def refresh_min5(code: str, market: str, days: int = 2) -> list[KlineData]:
    """强制从远端重拉 5 分钟 K 并覆盖写回本地缓存（收盘后补最后一根 bar 用）。

    与 ``fetch_historical_kline(..., scale=5)`` 的区别：后者先走
    ``min5_local.try_read_fresh``，非交易时段只要「最后一根是今天」就直接返回缓存，
    收盘 15:00 那根 bar 若当天没被扫描写入过就永远补不上（缓存不会自愈）。
    本函数绕过该判定直接打远端，再按 INSERT OR REPLACE 覆盖，可修正残缺/遗漏的 bar。

    远端全源不可用时返回空列表（不抛错），由调用方决定是否继续。
    """
    from app import min5_local
    remote = _fetch_minute_pooled(code, market, 5, days)
    if remote:
        min5_local.write(code, market, remote)
    return remote or []


def _fetch_hk_daily_kline(code: str, days: int = 30) -> list[KlineData]:
    """港股日 K 线：腾讯 fqkline（前复权）→ AKShare 东财港股兜底。

    新浪 CN_MarketData 与同花顺均无港股口径，故港股独立走腾讯/东财港股源。
    bar 顺序为 [日期, 开盘, 收盘, 最高, 最低, 成交量]。
    """
    code5 = str(code).zfill(5)
    sym = f"hk{code5}"

    # 腾讯日K（web.ifzq.gtimg.cn，前复权）
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{days},qfq"
    try:
        resp = sina_client._session.get(url, headers=_TENCENT_KLINE_HEADERS, timeout=10)
        if resp is not None:
            payload = resp.json()
            node = ((payload.get("data") or {}).get(sym) or {})
            bars = node.get("day") or node.get("qfqday") or []
            if bars:
                results = []
                for bar in bars:
                    if not isinstance(bar, (list, tuple)) or len(bar) < 6:
                        continue
                    results.append(KlineData(
                        date=str(bar[0]),
                        open=_sf(bar[1]),
                        close=_sf(bar[2]),
                        high=_sf(bar[3]),
                        low=_sf(bar[4]),
                        volume=_sf(bar[5]),
                    ))
                if results:
                    return results
    except Exception as e:
        log.warning(f"腾讯港股日K获取失败 {code}: {e}")

    # AKShare 东财港股日K兜底（前复权）
    try:
        import akshare as ak
        df = ak.stock_hk_hist(symbol=code5, period="daily", adjust="qfq")
        if df is not None and not df.empty:
            df = df.tail(days).reset_index(drop=True)
            results = []
            for _, row in df.iterrows():
                results.append(KlineData(
                    date=str(row.get("日期", "")),
                    open=_sf(row.get("开盘")),
                    high=_sf(row.get("最高")),
                    low=_sf(row.get("最低")),
                    close=_sf(row.get("收盘")),
                    volume=_sf(row.get("成交量")),
                ))
            if results:
                return results
    except ImportError:
        pass
    except Exception as e:
        log.warning(f"AKShare港股日K获取失败 {code}: {e}")

    log.warning(f"港股日K获取失败: {code}")
    return []


def _fetch_hk_minute_kline(code: str, scale: int, days: int = 2) -> list[KlineData]:
    """港股分钟 K 线：仅 AKShare 东财源支持（新浪/腾讯分钟线均无港股口径）。"""
    try:
        import akshare as ak
    except ImportError:
        return []
    period = {5: "5", 15: "15", 30: "30", 60: "60"}.get(scale)
    if period is None:
        return []
    try:
        df = ak.stock_hk_hist_min_em(symbol=str(code).zfill(5), period=period)
        if df is None or df.empty:
            return []
        bars_per_day = 240 // scale if scale else 48
        df = df.tail(max(days * bars_per_day, 120)).reset_index(drop=True)
        results = []
        for _, row in df.iterrows():
            results.append(KlineData(
                date=str(row.get("时间", "")),
                open=_sf(row.get("开盘")),
                high=_sf(row.get("最高")),
                low=_sf(row.get("最低")),
                close=_sf(row.get("收盘")),
                volume=_sf(row.get("成交量")),
            ))
        if results:
            return results
    except Exception as e:
        log.warning(f"港股分钟K线获取失败 {code}: {e}")
    return []


def fetch_historical_kline(code: str, market: str, days: int = 30, scale: int = 240) -> list[KlineData]:
    """获取K线数据（多源兜底）

    日线：新浪 → 同花顺 → AKShare；分钟线（scale<240）：多源熔断池懒切换
    （新浪 ⇄ 腾讯，新浪 456 即熔断换源、全断 fail-fast）。

    Args:
        code: 股票代码
        market: 市场标识 (SH/SZ/HK)
        days: 获取多少天的数据
        scale: K线周期。240=日线, 60=60分钟, 30=30分钟, 15=15分钟, 5=5分钟

    Returns:
        K线数据列表（按时间升序）
    """
    # 5 分钟 K 线走本地 duckdb 缓存：先查库、只补增量、当天首次访问清理历史，
    # 避免盯盘线程 + 多个 skill 高频打远端分钟接口触发限流。
    if scale == 5:
        from app import min5_local
        cached = min5_local.try_read_fresh(code, market)
        if cached is not None:
            return cached
        remote = _fetch_minute_pooled(code, market, 5, 2)
        if remote:
            min5_local.write(code, market, remote)
        return remote

    # 港股：新浪/同花顺日K、腾讯分钟K均无港股口径，独立走港股源
    if market == "HK":
        if scale >= 240:
            return _fetch_hk_daily_kline(code, days)
        return _fetch_hk_minute_kline(code, scale, days)

    # 分钟线（scale<240，含 1/15/30/60）：走多源熔断池懒切换。
    if scale < 240:
        return _fetch_minute_pooled(code, market, scale, days)

    # 日线（scale>=240）：新浪 → 同花顺 → AKShare
    prefix = {"SH": "sh", "SZ": "sz", "HK": "hk"}.get(market, "sh")
    sina_code = f"{prefix}{code}"

    datalen = days

    url = (
        f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={sina_code}&scale={scale}"
        f"&ma=no&datalen={datalen}"
    )

    resp = _sina_kline_get(url, retries=0)
    if resp is not None:
        try:
            data = resp.json()
            if data:
                results: list[KlineData] = []
                for item in data:
                    results.append(KlineData(
                        date=item.get("day", ""),
                        open=_sf(item.get("open")),
                        high=_sf(item.get("high")),
                        low=_sf(item.get("low")),
                        close=_sf(item.get("close")),
                        volume=_sf(item.get("volume")),
                    ))
                if results:
                    return results
        except Exception as e:
            log.warning(f"K线数据解析失败 {code}: {e}")

    # 同花顺兜底（日线）
    try:
        from app import hithink
        ths_k = hithink.fetch_daily_kline(code, market, days=days)
        if ths_k:
            results = [
                KlineData(
                    date=it.get("date", ""),
                    open=_sf(it.get("open")),
                    high=_sf(it.get("high")),
                    low=_sf(it.get("low")),
                    close=_sf(it.get("close")),
                    volume=_sf(it.get("volume")),
                )
                for it in ths_k
            ]
            if results:
                return results
    except Exception as e:
        log.warning(f"同花顺K线数据获取失败 {code}: {e}")

    # 新浪/同花顺均失败，尝试 AKShare 日线兜底
    try:
        import akshare as ak
        # ETF/LOF 基金代码需用 fund_etf_* 接口（stock_zh_a_* 只支持股票，会报 NoneType 错误）
        is_etf = code.startswith(("51", "56", "58", "15", "16", "18"))
        # 日线兜底
        if is_etf:
            df = ak.fund_etf_hist_em(symbol=code, period="daily", adjust="qfq")
        else:
            df = ak.stock_zh_a_hist(symbol=code, period="daily", adjust="qfq", start_date="", end_date="")
        if df is not None and not df.empty:
            df = df.tail(days).reset_index(drop=True)
            results = []
            for _, row in df.iterrows():
                results.append(KlineData(
                    date=str(row.get("日期", "")),
                    open=_sf(row.get("开盘")),
                    high=_sf(row.get("最高")),
                    low=_sf(row.get("最低")),
                    close=_sf(row.get("收盘")),
                    volume=_sf(row.get("成交量")),
                ))
            if results:
                return results
    except ImportError:
        pass
    except Exception as e:
        log.warning(f"AKShare K线数据获取失败 {code}: {e}")

    log.warning(f"K线数据获取失败: {code}")
    return []


def _sf(val) -> Optional[float]:
    """安全浮点转换"""
    if val is None:
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


# ============================================================
# 近期走势计算
# ============================================================

@dataclass
class PeriodReturn:
    """指定周期涨跌幅"""
    label: str = ""
    days: int = 0
    return_pct: Optional[float] = None
    start_price: Optional[float] = None
    end_price: Optional[float] = None
    high_price: Optional[float] = None
    low_price: Optional[float] = None


def calc_period_returns(klines: list[KlineData], periods: list[tuple[int, str]] = None) -> list[PeriodReturn]:
    """计算多个周期的涨跌幅

    Args:
        klines: K线数据（按时间升序）
        periods: [(天数, 标签), ...] 如 [(5, "近1周"), (10, "近半月")]

    Returns:
        PeriodReturn 列表
    """
    if periods is None:
        periods = [
            (5, "近1周"),
            (10, "近半月"),
            (20, "近1月"),
            (40, "近两月"),
        ]

    results: list[PeriodReturn] = []

    for days, label in periods:
        if len(klines) < days + 1:
            continue

        # 取最近 days 个交易日的区间
        window = klines[-(days + 1):]
        start_kline = window[0]
        end_kline = window[-1]

        if start_kline.close is None or end_kline.close is None:
            continue

        # 计算区间最高/最低
        closes = [k.close for k in window if k.close is not None]
        high_price = max(closes) if closes else None
        low_price = min(closes) if closes else None

        return_pct = ((end_kline.close - start_kline.close) / start_kline.close) * 100

        results.append(PeriodReturn(
            label=label,
            days=days,
            return_pct=round(return_pct, 2),
            start_price=start_kline.close,
            end_price=end_kline.close,
            high_price=high_price,
            low_price=low_price,
        ))

    return results


# ============================================================
# EMA 辅助
# ============================================================

def _ema(values: list[float], period: int) -> list[float]:
    """计算 EMA（指数移动平均）"""
    if not values:
        return []
    multiplier = 2.0 / (period + 1)
    ema_vals = [values[0]]
    for i in range(1, len(values)):
        ema_vals.append(values[i] * multiplier + ema_vals[-1] * (1 - multiplier))
    return ema_vals


def calc_sma(values: list[float], period: int) -> list[float]:
    """计算 SMA（简单移动平均）

    Args:
        values: 价格序列（按时间升序）
        period: 均线周期

    Returns:
        SMA 值序列（长度与输入相同，前 period-1 个值为 None）
    """
    if not values or len(values) < period:
        return []
    sma_vals: list[Optional[float]] = [None] * (period - 1)
    # O(n) 滚动和：窗口 [i-period+1, i]，含 None 计数（停牌缺 K 时满周期才出值，否则置 None）。
    window_sum = 0.0
    none_count = 0
    for i in range(period):
        v = values[i]
        if v is None:
            none_count += 1
        else:
            window_sum += v
    for i in range(period - 1, len(values)):
        sma_vals.append(window_sum / period if none_count == 0 else None)
        if i + 1 < len(values):
            out_v = values[i - period + 1]
            in_v = values[i + 1]
            if out_v is None:
                none_count -= 1
            else:
                window_sum -= out_v
            if in_v is None:
                none_count += 1
            else:
                window_sum += in_v
    return sma_vals  # type: ignore[return-value]


# ============================================================
# MA Alignment —— 均线排列分析
# ============================================================

@dataclass
class MAAlignment:
    """均线排列分析结果"""
    ma5: Optional[float] = None
    ma10: Optional[float] = None
    ma20: Optional[float] = None
    ma60: Optional[float] = None
    alignment: str = "数据不足"  # 多头排列 / 空头排列 / 缠绕 / 多头回调 / 空头反弹 / 数据不足
    detail: str = ""

    @property
    def is_bullish(self) -> bool:
        """是否多头排列"""
        return self.alignment == "多头排列"

    @property
    def is_bearish(self) -> bool:
        """是否空头排列"""
        return self.alignment == "空头排列"

    @property
    def is_sideways(self) -> bool:
        """是否缠绕（无明显方向）"""
        return self.alignment == "缠绕"


def calc_ma_alignment(klines: list["KlineData"], periods: tuple = (5, 10, 20, 60)) -> MAAlignment:
    """计算均线排列状态

    使用 SMA 计算多条均线，判断排列方向：
    - 多头排列: MA5 > MA10 > MA20 > MA60 — 各级别均线依次向上
    - 空头排列: MA5 < MA10 < MA20 < MA60 — 各级别均线依次向下
    - 多头回调: MA20 向上（短均线跌破中均线但长均线仍向上）— 上升趋势中的回调
    - 空头反弹: MA20 向下（短均线上穿中均线但长均线仍向下）— 下降趋势中的反弹
    - 缠绕: 均线交错，无明显方向

    Args:
        klines: K线数据（按时间升序），需要足够的数据覆盖最大周期
        periods: 均线周期元组，默认 (5, 10, 20, 60)

    Returns:
        MAAlignment 对象，包含各均线值和排列状态
    """
    if not klines:
        return MAAlignment()

    closes = [k.close for k in klines if k.close is not None]
    if not closes:
        return MAAlignment()

    max_period = max(periods)
    if len(closes) < max_period:
        return MAAlignment(detail=f"数据不足（需要至少{max_period}根K线，当前{len(closes)}根）")

    # 计算各周期 SMA
    ma_values: dict[int, Optional[float]] = {}
    for p in periods:
        sma_series = calc_sma(closes, p)
        if sma_series:
            last_val = sma_series[-1]
            ma_values[p] = round(last_val, 3) if last_val is not None else None
        else:
            ma_values[p] = None

    ma5, ma10, ma20, ma60 = (ma_values.get(p) for p in periods)

    # 判断排列状态
    if any(v is None for v in [ma5, ma10, ma20]):
        return MAAlignment(
            ma5=ma5, ma10=ma10, ma20=ma20, ma60=ma60,
            alignment="数据不足",
            detail="均线数据不完整"
        )

    # 辅助：判断均线趋势方向（通过前一日对比）
    has_ma60 = ma60 is not None
    prev_closes = closes[:-1]

    # MA20 趋势（前一日 MA20 vs 当日 MA20）
    ma20_rising = False
    ma20_falling = False
    if len(prev_closes) >= 20:
        prev_sma = calc_sma(prev_closes, 20)
        if prev_sma and prev_sma[-1] is not None:
            ma20_rising = ma20 > prev_sma[-1]
            ma20_falling = ma20 < prev_sma[-1]

    # 主判断：均线排列（必须使用 assert 告知 type checker ma5/ma10/ma20 非 None）
    assert ma5 is not None and ma10 is not None and ma20 is not None

    if ma5 > ma10 > ma20:
        if has_ma60 and ma60 is not None and ma20 > ma60:
            alignment = "多头排列"
            detail = "MA5>MA10>MA20>MA60，各级均线顺向向上，趋势强劲"
        else:
            alignment = "多头排列"
            detail = "MA5>MA10>MA20，短期均线多头排列"
    elif ma5 < ma10 < ma20:
        if has_ma60 and ma60 is not None and ma20 < ma60:
            alignment = "空头排列"
            detail = "MA5<MA10<MA20<MA60，各级均线顺向向下，趋势疲弱"
        else:
            alignment = "空头排列"
            detail = "MA5<MA10<MA20，短期均线空头排列"
    elif ma5 < ma10 and ma20_rising:
        # 短均线在下方，但中长均线仍在上行 → 上升趋势中的回调
        alignment = "多头回调"
        detail = f"MA5({ma5})<MA10({ma10})，但MA20({ma20})仍在上行，上升趋势中的短期回调"
    elif ma5 > ma10 and ma20_falling:
        # 短均线上穿，但中长均线仍在下降 → 下降趋势中的反弹
        alignment = "空头反弹"
        detail = f"MA5({ma5})>MA10({ma10})，但MA20({ma20})仍在下行，下降趋势中的短期反弹"
    else:
        # 均线交错缠绕
        alignment = "缠绕"
        if ma20_rising:
            detail = "均线缠绕，MA20缓慢上行，偏多震荡"
        elif ma20_falling:
            detail = "均线缠绕，MA20缓慢下行，偏空震荡"
        else:
            detail = "均线缠绕，无明显方向"

    return MAAlignment(
        ma5=ma5, ma10=ma10, ma20=ma20, ma60=ma60,
        alignment=alignment,
        detail=detail,
    )


# ============================================================
# RSI —— 相对强弱指标
# ============================================================

def calc_rsi(closes: list[float], period: int = 14) -> Optional[float]:
    """计算 RSI

    Args:
        closes: 收盘价序列
        period: 周期（默认14）

    Returns:
        RSI 值 (0-100)，数据不足时返回 None
    """
    if len(closes) < period + 1:
        return None

    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    # 平滑处理后续值
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - 100.0 / (1 + rs), 2)


def rsi_signal(rsi: Optional[float]) -> str:
    """RSI 信号判断"""
    if rsi is None:
        return "数据不足"
    if rsi >= 80:
        return "严重超买"
    if rsi >= 70:
        return "超买"
    if rsi <= 20:
        return "严重超卖"
    if rsi <= 30:
        return "超卖"
    return "中性"


# ============================================================
# MACD —— 指数平滑异同移动平均线
# ============================================================

@dataclass
class MACDResult:
    dif: Optional[float] = None
    dea: Optional[float] = None
    histogram: Optional[float] = None
    signal: str = ""


def calc_macd(closes: list[float], short: int = 12, long: int = 26, signal_period: int = 9) -> MACDResult:
    """计算 MACD

    Args:
        closes: 收盘价序列
        short: 快线周期
        long: 慢线周期
        signal_period: 信号线周期

    Returns:
        MACDResult 包含 DIF、DEA、柱状图和信号
    """
    if len(closes) < long + signal_period:
        return MACDResult(signal="数据不足")

    ema_short = _ema(closes, short)
    ema_long = _ema(closes, long)

    dif_vals = [s - l for s, l in zip(ema_short, ema_long)]
    dea_vals = _ema(dif_vals, signal_period)

    dif = round(dif_vals[-1], 4)
    dea = round(dea_vals[-1], 4)
    histogram = round(2 * (dif - dea), 4)

    # 金叉 / 死叉判断（比较前一日和当日）
    signal = "中性"
    if len(dif_vals) >= 2 and len(dea_vals) >= 2:
        prev_cross = dif_vals[-2] - dea_vals[-2]
        curr_cross = dif_vals[-1] - dea_vals[-1]
        if prev_cross <= 0 and curr_cross > 0:
            signal = "金叉"
        elif prev_cross >= 0 and curr_cross < 0:
            signal = "死叉"
        elif curr_cross > 0:
            signal = "多头"
        else:
            signal = "空头"

    return MACDResult(dif=dif, dea=dea, histogram=histogram, signal=signal)


# ============================================================
# MACD 背驰 —— 相邻两段同向走势的力度对比
# ============================================================

@dataclass
class MacdDivergence:
    """MACD 背驰（两段力度对比）结果"""
    direction: str = ""              # "顶背离" / "底背离" / "" 无背驰
    force0: float = 0.0              # 前一段力度（红/绿柱面积）
    force1: float = 0.0              # 后一段力度
    price0: Optional[float] = None   # 前一段端点价（高点/低点）
    price1: Optional[float] = None   # 后一段端点价
    weakening: Optional[float] = None  # 力度衰减比例（0~1，越大越背离）


def _find_close_pivots(values: list[float], left: int, right: int) -> list[tuple[int, float, int]]:
    """在收盘价序列上找局部极值点，返回 [(idx, val, kind)] 按时间升序。kind: +1 高点 / -1 低点。"""
    pivots: list[tuple[int, float, int]] = []
    n = len(values)
    for i in range(left, n - right):
        window = values[i - left:i + right + 1]
        if any(v is None for v in window):
            continue
        v = values[i]
        if v == max(window) and v == min(window):
            continue  # 平台/停牌，跳过
        if v == max(window):
            pivots.append((i, v, 1))
        elif v == min(window):
            pivots.append((i, v, -1))
    return pivots


def _filter_min_swing(
    pivots: list[tuple[int, float, int]], min_swing_pct: float
) -> list[tuple[int, float, int]]:
    """把极值序列合并成「有意义」的交替高低点。

    - 同类型相邻（前一个反向摆动被过滤掉导致）→ 保留更极端的一个。
    - 反向摆动幅度 < min_swing_pct(%) → 视为杂波丢弃，继续用上一极值作参照。

    等价于：先合并相邻同类，再按最小摆动幅度过滤；min_swing_pct<=0 时退化为纯合并。
    """
    out: list[tuple[int, float, int]] = []
    for idx, val, kind in pivots:
        if not out:
            out.append((idx, val, kind))
            continue
        last = out[-1]
        if kind == last[2]:
            if (kind == 1 and val >= last[1]) or (kind == -1 and val <= last[1]):
                out[-1] = (idx, val, kind)
            continue
        swing = abs(val - last[1]) / last[1] * 100.0 if last[1] else 0.0
        if swing >= min_swing_pct:
            out.append((idx, val, kind))
    return out


def _hist_area(hist: list[float], start: int, end: int, direction: int) -> float:
    """一段走势的 MACD 力度（柱面积）。direction +1 取红柱(>0)面积，-1 取绿柱(<0)面积。"""
    total = 0.0
    for j in range(max(0, start), min(len(hist), end + 1)):
        if direction == 1 and hist[j] > 0:
            total += hist[j]
        elif direction == -1 and hist[j] < 0:
            total += -hist[j]
    return total


def detect_macd_divergence(
    closes: list[float],
    dif_vals: list[float],
    lookback: int = 60,
    pivot_left: int = 2,
    pivot_right: int = 2,
    min_swing_pct: float = 2.5,
    min_leg: int = 3,
) -> MacdDivergence:
    """MACD 背驰检测（相邻两段同向走势力度对比，后一段可进行中）。

    缠论口径：比较最近两段同向走势的 MACD 柱面积（力度），而非单窗口内价格/指标高点错位。
    - 顶背离：后一段创新高，但红柱面积弱于前一段 → 上涨动能衰竭，见顶风险。
    - 底背离：后一段创新低，但绿柱面积弱于前一段 → 抛压衰竭，见底蓄力。

    后一段取「最后一个确认极值 → 当前 bar」这段进行中的走势，因此**无确认滞后**，可在创新高/新低
    当日就触发（配合逃顶组合的「当日股价新高」条件用）。前一段取上一个已确认的同向走势。

    Args:
        closes: 收盘价序列（时间升序，与 dif_vals 逐位对齐）。
        dif_vals: MACD DIF 序列（ema12 - ema26）。
        lookback: 只在最近 N 根内寻找两段走势（需足够容纳两段，默认 60）。
        pivot_left / pivot_right: 历史极值点左右确认根数（默认 2）。
        min_swing_pct: 最小摆动幅度(%)，小于此幅度的反向摆动视为杂波丢弃（默认 2.5）。
        min_leg: 单段走势最少包含的 K 线根数（默认 3），过滤过短的假「段」。

    Returns:
        MacdDivergence。无背驰时 direction 为空串。

    简化说明：分型用收盘价极值近似（未用最高/最低价），力度用 2*(DIF-DEA) 柱面积的累计。
    """
    if not closes or len(dif_vals) < len(closes):
        return MacdDivergence()
    window = min(lookback, len(closes))
    c = closes[-window:]
    d = dif_vals[-window:]

    dea = _ema(d, 9)
    if len(dea) != len(d):
        return MacdDivergence()
    hist = [2.0 * (dif - dea_v) for dif, dea_v in zip(d, dea)]

    pivots = _filter_min_swing(_find_close_pivots(c, pivot_left, pivot_right), min_swing_pct)
    if len(pivots) < 3:
        return MacdDivergence()

    n = len(c)
    end = n - 1  # 当前段终点 = 最新 bar
    last = pivots[-1]

    if last[2] == -1:
        # 最后一个确认极值是低点 → 当前段上涨；前一段上涨 = pivots[-3](低) → pivots[-2](高)
        if pivots[-2][2] != 1 or pivots[-3][2] != -1:
            return MacdDivergence()
        if end - last[0] + 1 < min_leg or pivots[-2][0] - pivots[-3][0] + 1 < min_leg:
            return MacdDivergence()  # 段太短，过滤
        cur_high = max(c[last[0]:end + 1])
        if c[end] < cur_high or cur_high <= pivots[-2][1]:
            return MacdDivergence()  # 当日未创本段新高，或未突破前高点
        force0 = _hist_area(hist, pivots[-3][0], pivots[-2][0], 1)  # 前段红柱面积
        force1 = _hist_area(hist, last[0], end, 1)                  # 当前段红柱面积
        if force0 <= 0 or force1 >= force0:
            return MacdDivergence()  # 力度未衰减
        return MacdDivergence(
            direction="顶背离",
            force0=round(force0, 4),
            force1=round(force1, 4),
            price0=pivots[-2][1],
            price1=cur_high,
            weakening=round(1.0 - force1 / force0, 4),
        )

    # 最后一个确认极值是高点 → 当前段下跌；前一段下跌 = pivots[-3](高) → pivots[-2](低)
    if pivots[-2][2] != -1 or pivots[-3][2] != 1:
        return MacdDivergence()
    if end - last[0] + 1 < min_leg or pivots[-2][0] - pivots[-3][0] + 1 < min_leg:
        return MacdDivergence()
    cur_low = min(c[last[0]:end + 1])
    if c[end] > cur_low or cur_low >= pivots[-2][1]:
        return MacdDivergence()  # 当日未创本段新低，或未跌破前低点
    force0 = _hist_area(hist, pivots[-3][0], pivots[-2][0], -1)  # 前段绿柱面积
    force1 = _hist_area(hist, last[0], end, -1)                  # 当前段绿柱面积
    if force0 <= 0 or force1 >= force0:
        return MacdDivergence()
    return MacdDivergence(
        direction="底背离",
        force0=round(force0, 4),
        force1=round(force1, 4),
        price0=pivots[-2][1],
        price1=cur_low,
        weakening=round(1.0 - force1 / force0, 4),
    )


# ============================================================
# KDJ —— 随机指标
# ============================================================

@dataclass
class KDJResult:
    k: Optional[float] = None
    d: Optional[float] = None
    j: Optional[float] = None
    signal: str = ""


def calc_kdj(highs: list[float], lows: list[float], closes: list[float], n: int = 9) -> KDJResult:
    """计算 KDJ

    Args:
        highs: 最高价序列
        lows: 最低价序列
        closes: 收盘价序列
        n: 周期（默认9）

    Returns:
        KDJResult 包含 K、D、J 和信号
    """
    length = min(len(highs), len(lows), len(closes))
    if length < n:
        return KDJResult(signal="数据不足")

    # 计算 RSV 序列
    rsv_vals = []
    for i in range(n - 1, length):
        hh = max(highs[i - n + 1: i + 1])
        ll = min(lows[i - n + 1: i + 1])
        if hh == ll:
            rsv_vals.append(50.0)
        else:
            rsv = (closes[i] - ll) / (hh - ll) * 100
            rsv_vals.append(rsv)

    if not rsv_vals:
        return KDJResult(signal="数据不足")

    # SMA 计算 K 和 D
    k_vals = [rsv_vals[0]]
    d_vals = [rsv_vals[0]]
    for rsv in rsv_vals[1:]:
        k_vals.append(2 / 3 * k_vals[-1] + 1 / 3 * rsv)
        d_vals.append(2 / 3 * d_vals[-1] + 1 / 3 * k_vals[-1])

    k = round(k_vals[-1], 2)
    d = round(d_vals[-1], 2)
    j = round(3 * k - 2 * d, 2)

    # 信号判断
    signal = "中性"
    if k >= 80 or j >= 100:
        signal = "超买"
    elif k <= 20 or j <= 0:
        signal = "超卖"
    elif len(k_vals) >= 2:
        if k_vals[-2] < d_vals[-2] and k_vals[-1] > d_vals[-1]:
            signal = "金叉"
        elif k_vals[-2] > d_vals[-2] and k_vals[-1] < d_vals[-1]:
            signal = "死叉"

    return KDJResult(k=k, d=d, j=j, signal=signal)


# ============================================================
# 支撑 / 压力位
# ============================================================

@dataclass
class SupportResistance:
    support: Optional[float] = None
    resistance: Optional[float] = None
    atr: Optional[float] = None
    swing_supports: list[float] = None
    swing_resistances: list[float] = None
    pivot_supports: list[float] = None
    pivot_resistances: list[float] = None
    volume_clusters: list[float] = None


def _calc_atr(klines: list[KlineData], period: int = 14) -> Optional[float]:
    """计算 ATR（平均真实波动幅度）

    Args:
        klines: K线数据
        period: 周期（默认14）

    Returns:
        ATR 值
    """
    if len(klines) < 2:
        return None

    true_ranges = []
    for i in range(1, len(klines)):
        h = klines[i].high
        l = klines[i].low
        prev_c = klines[i - 1].close
        if h is not None and l is not None and prev_c is not None:
            true_ranges.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))

    if not true_ranges:
        return None

    true_ranges = true_ranges[-period:]
    return round(sum(true_ranges) / len(true_ranges), 4)


def _find_swing_points(klines: list[KlineData], left: int = 3, right: int = 3) -> tuple[list[float], list[float]]:
    """寻找摆动高低点（Swing High/Low）

    摆动高点：左右各N天内都是最高点
    摆动低点：左右各N天内都是最低点

    Args:
        klines: K线数据（按时间升序）
        left: 左侧天数
        right: 右侧天数

    Returns:
        (swing_lows, swing_highs) 排序后的摆动低点和高点列表
    """
    if len(klines) < left + right + 1:
        return [], []

    swing_highs = []
    swing_lows = []

    for i in range(left, len(klines) - right):
        window = klines[i - left:i + right + 1]
        current = klines[i]

        if current.high is None or current.low is None:
            continue

        window_highs = [k.high for k in window if k.high is not None]
        window_lows = [k.low for k in window if k.low is not None]

        if not window_highs or not window_lows:
            continue

        if current.high == max(window_highs):
            swing_highs.append(current.high)

        if current.low == min(window_lows):
            swing_lows.append(current.low)

    swing_lows.sort()
    swing_highs.sort(reverse=True)

    return swing_lows, swing_highs


def _calc_pivot_points(high: float, low: float, close: float) -> tuple[list[float], list[float]]:
    """计算经典枢轴点（Pivot Points）

    Args:
        high: 昨日最高价
        low: 昨日最低价
        close: 昨日收盘价

    Returns:
        (supports, resistances) 支撑位和压力位列表
    """
    pivot = (high + low + close) / 3

    r1 = 2 * pivot - low
    s1 = 2 * pivot - high
    r2 = pivot + (high - low)
    s2 = pivot - (high - low)
    r3 = r1 + (high - low)
    s3 = s1 - (high - low)

    supports = sorted([s3, s2, s1])
    resistances = sorted([r1, r2, r3], reverse=True)

    return supports, resistances


def _find_volume_clusters(klines: list[KlineData], num_clusters: int = 3) -> list[float]:
    """寻找成交密集区（Volume Profile）

    按价格区间统计成交量，找到成交量最大的几个区间

    Args:
        klines: K线数据
        num_clusters: 返回的密集区数量

    Returns:
        成交密集区的价格列表（按成交量降序）
    """
    if not klines:
        return []

    valid_klines = [k for k in klines if k.high and k.low and k.volume and k.volume > 0]
    if not valid_klines:
        return []

    all_highs = [k.high for k in valid_klines]
    all_lows = [k.low for k in valid_klines]
    price_min = min(all_lows)
    price_max = max(all_highs)

    price_range = price_max - price_min
    if price_range == 0:
        return [price_max]

    num_bins = 20
    bin_width = price_range / num_bins
    bins = {i: 0.0 for i in range(num_bins)}

    for k in valid_klines:
        avg_price = (k.high + k.low) / 2
        bin_idx = int((avg_price - price_min) / bin_width)
        bin_idx = max(0, min(bin_idx, num_bins - 1))
        bins[bin_idx] += k.volume

    sorted_bins = sorted(bins.items(), key=lambda x: x[1], reverse=True)
    clusters = []

    for bin_idx, volume in sorted_bins[:num_clusters]:
        cluster_price = price_min + (bin_idx + 0.5) * bin_width
        clusters.append(round(cluster_price, 3))

    clusters.sort(reverse=True)
    return clusters


def calc_support_resistance(klines: list[KlineData], lookback: int = 20,
                            price: Optional[float] = None) -> SupportResistance:
    """计算支撑位、压力位和 ATR（增强版）

    综合多种方法：
    1. 摆动高低点（Swing High/Low）- 技术转折点
    2. 枢轴点（Pivot Points）- 日内关键位
    3. 成交密集区（Volume Profile）- 量价关键位
    4. 区间极值 - 简单参考

    Args:
        klines: K线数据（按时间升序）
        lookback: 回看天数
        price: 现价（可选）。给定后主支撑/压力取「现价下方最近支撑 / 上方最近压力」，
            而非 min/max 最宽区间（否则盈亏比、挂单价被最宽带系统性夸大）。

    Returns:
        SupportResistance 包含多种支撑压力位
    """
    if not klines:
        return SupportResistance()

    window = klines[-min(lookback, len(klines)):]

    # 1. ATR 计算
    atr = _calc_atr(window)

    # 2. 摆动高低点
    swing_lows, swing_highs = _find_swing_points(window, left=3, right=3)
    swing_supports = [round(p, 3) for p in swing_lows[-3:]] if swing_lows else []
    swing_resistances = [round(p, 3) for p in swing_highs[-3:]] if swing_highs else []

    # 3. 枢轴点（使用最后一根完整K线，排除当天）
    pivot_supports = []
    pivot_resistances = []
    if len(window) >= 2:
        prev_kline = window[-2]
        if prev_kline.high and prev_kline.low and prev_kline.close:
            p_supports, p_resistances = _calc_pivot_points(
                prev_kline.high, prev_kline.low, prev_kline.close
            )
            pivot_supports = [round(p, 3) for p in p_supports]
            pivot_resistances = [round(p, 3) for p in p_resistances]

    # 4. 成交密集区
    volume_clusters = _find_volume_clusters(window, num_clusters=3)

    # 5. 综合判断主支撑/压力位
    all_supports = swing_supports + pivot_supports + volume_clusters
    all_resistances = swing_resistances + pivot_resistances + volume_clusters

    valid_supports = [s for s in all_supports if s is not None]
    valid_resistances = [r for r in all_resistances if r is not None]

    support = min(valid_supports) if valid_supports else None
    resistance = max(valid_resistances) if valid_resistances else None

    # 给了现价则改用「最近可执行位」：下方最近支撑 / 上方最近压力，避免最宽带失真。
    if price and price > 0:
        below = [s for s in valid_supports if s < price]
        above = [r for r in valid_resistances if r > price]
        if below:
            support = max(below)
        if above:
            resistance = min(above)

    return SupportResistance(
        support=round(support, 3) if support else None,
        resistance=round(resistance, 3) if resistance else None,
        atr=atr,
        swing_supports=swing_supports,
        swing_resistances=swing_resistances,
        pivot_supports=pivot_supports,
        pivot_resistances=pivot_resistances,
        volume_clusters=volume_clusters,
    )


# ============================================================
# 布林带（Bollinger Bands）
# ============================================================

@dataclass
class BollingerResult:
    upper: Optional[float] = None
    middle: Optional[float] = None
    lower: Optional[float] = None
    width: Optional[float] = None
    signal: str = ""


def _stddev(values: list[float]) -> float:
    """计算总体标准差（布林带使用总体标准差，除以 n）"""
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    variance = sum((v - mean) ** 2 for v in values) / n
    return variance ** 0.5


def calc_bollinger(closes: list[float], period: int = 20, multiplier: float = 2.0) -> BollingerResult:
    """计算布林带

    Args:
        closes: 收盘价序列
        period: 周期（默认20）
        multiplier: 标准差倍数（默认2.0）

    Returns:
        BollingerResult 包含上轨、中轨、下轨、带宽和信号
    """
    if len(closes) < period:
        return BollingerResult(signal="数据不足")

    window = closes[-period:]
    middle = sum(window) / period

    std = _stddev(window)
    upper = middle + multiplier * std
    lower = middle - multiplier * std
    width = (upper - lower) / middle * 100 if middle > 0 else 0.0

    price = closes[-1]
    signal = "中性"
    if price >= upper:
        signal = "触及上轨"
    elif price <= lower:
        signal = "触及下轨"
    elif price > middle:
        signal = "偏强"
    else:
        signal = "偏弱"

    return BollingerResult(
        upper=round(upper, 3),
        middle=round(middle, 3),
        lower=round(lower, 3),
        width=round(width, 2),
        signal=signal,
    )


def calc_bollinger_squeeze(closes: list[float], period: int = 20,
                           quantile: float = 0.2) -> Optional[dict]:
    """日内布林带挤压检测（相对历史分位，非绝对带宽阈值）。

    布林带挤压 = 当前带宽处于近期滚动带宽分布的低分位，预示波动率收敛、临近变盘。
    用相对分位而非绝对阈值（如 <5%），因为短周期（5 分钟）K 线的带宽天然远小于日 K，
    绝对阈值会在短周期上几乎恒真，把「挤压变盘」降级成永久触发的噪声加分项。

    Args:
        closes: 收盘价序列（升序，最后 period 根算当前带宽，其余算滚动历史分布）
        period: 布林带窗口（默认 20，与 calc_bollinger 一致）
        quantile: 挤压分位阈值（默认 0.2，即当前带宽处于历史最低 20% 判定为挤压）

    Returns:
        {"squeeze": bool, "width": float, "percentile": float} 或 None（数据不足）
    """
    if not closes or len(closes) < period + 5:
        return None

    widths = []
    for i in range(len(closes) - period + 1):
        window = closes[i:i + period]
        middle = sum(window) / period
        if middle <= 0:
            continue
        std = _stddev(window)
        width = (4 * std) / middle * 100  # 上轨-下轨 = 4*std（multiplier=2.0）
        widths.append(width)

    if not widths:
        return None

    current = widths[-1]
    below = sum(1 for w in widths if w <= current)
    percentile = below / len(widths) * 100

    return {
        "squeeze": percentile <= quantile * 100,
        "width": round(current, 2),
        "percentile": round(percentile, 0),
    }


# ============================================================
# OBV —— 能量潮指标
# ============================================================

@dataclass
class OBVResult:
    obv: Optional[float] = None
    signal: str = ""


def _calc_linear_slope(series: list[float]) -> float:
    """用最小二乘法计算线性回归斜率，比首尾两点更稳健

    Args:
        series: 数值序列

    Returns:
        斜率值
    """
    n = len(series)
    if n < 2:
        return 0.0

    x_mean = (n - 1) / 2.0
    y_mean = sum(series) / n

    numerator = sum((i - x_mean) * (series[i] - y_mean) for i in range(n))
    denominator = sum((i - x_mean) ** 2 for i in range(n))

    return numerator / denominator if denominator > 0 else 0.0


def _price_trend(klines: list[KlineData], period: int) -> str:
    """判断价格在给定周期内的趋势

    Returns:
        "up", "down", 或 "flat"
    """
    if len(klines) < period:
        return "flat"

    recent = klines[-period:]
    start_price = recent[0].close
    end_price = recent[-1].close

    if start_price is None or end_price is None:
        return "flat"

    change_pct = (end_price - start_price) / start_price * 100

    if change_pct > 2:
        return "up"
    elif change_pct < -2:
        return "down"
    else:
        return "flat"


def calc_obv(klines: list[KlineData]) -> OBVResult:
    """计算 OBV（On Balance Volume，能量潮）

    OBV 将成交量与价格走势结合：
    - 当日收盘价 > 前日收盘价，OBV = 前日 OBV + 当日成交量
    - 当日收盘价 < 前日收盘价，OBV = 前日 OBV - 当日成交量
    - 当日收盘价 == 前日收盘价，OBV = 前日 OBV

    信号判断逻辑：
    1. 量价背离（最有价值）：价格上涨但 OBV 下降 → 顶背离/主力出货
                        价格下跌但 OBV 上升 → 底背离/主力吸筹
    2. OBV 趋势加速：资金加速流入/流出
    3. OBV 趋势拐点：资金流向发生变化

    Args:
        klines: K线数据（按时间升序）

    Returns:
        OBVResult 包含最新 OBV 值和趋势信号
    """
    if len(klines) < 2:
        return OBVResult(signal="数据不足")

    valid_klines = [k for k in klines if k.close is not None and k.volume is not None]
    if len(valid_klines) < 2:
        return OBVResult(signal="数据不足")

    obv = 0.0
    obv_series = [obv]

    for i in range(1, len(valid_klines)):
        prev_close = valid_klines[i - 1].close
        curr_close = valid_klines[i].close
        curr_volume = valid_klines[i].volume

        if curr_close > prev_close:
            obv += curr_volume
        elif curr_close < prev_close:
            obv -= curr_volume
        # 相等时不变

        obv_series.append(obv)

    # 需要足够的历史数据才能判断趋势
    signal = "中性"
    min_length = 15  # 至少需要 15 个交易日

    if len(obv_series) >= min_length:
        # 使用线性回归斜率，更稳健
        # 近期：最近 5 天，远期：前 10 天
        recent_period = 5
        earlier_period = 10

        recent_obv = obv_series[-recent_period:]
        earlier_obv = obv_series[-(recent_period + earlier_period): -recent_period]

        recent_slope = _calc_linear_slope(recent_obv)
        earlier_slope = _calc_linear_slope(earlier_obv)

        # 计算 OBV 变化百分比（避免绝对值大小影响判断）
        obv_mid = obv_series[-(recent_period + earlier_period)]
        obv_end = obv_series[-1]
        obv_change_pct = ((obv_end - obv_mid) / abs(obv_mid)) * 100 if obv_mid != 0 else 0

        # ========== 优先判断量价背离（最有价值的信号）==========
        recent_price_trend = _price_trend(valid_klines, recent_period)

        # 计算近期 OBV 的整体方向
        obv_recent_change = (obv_series[-1] - obv_series[-recent_period])
        obv_trend = "up" if obv_recent_change > 0 else "down"

        # 顶背离：价格上涨，但 OBV 下降
        if recent_price_trend == "up" and obv_trend == "down":
            signal = "顶背离⚠️"
        # 底背离：价格下跌，但 OBV 上升
        elif recent_price_trend == "down" and obv_trend == "up":
            signal = "底背离"

        # ========== 无量价背离时，判断 OBV 趋势 ==========
        else:
            # 使用斜率的方向和相对大小来判断
            recent_dir = 1 if recent_slope > 0 else -1
            earlier_dir = 1 if earlier_slope > 0 else -1

            recent_abs = abs(recent_slope)
            earlier_abs = abs(earlier_slope)

            # 加速：方向相同，近期斜率绝对值更大
            if recent_dir == earlier_dir and recent_abs > earlier_abs * 1.2:
                if recent_dir == 1:
                    signal = "资金加速流入"
                else:
                    signal = "资金加速流出"

            # 减速：方向相同，近期斜率绝对值更小
            elif recent_dir == earlier_dir and recent_abs < earlier_abs * 0.8:
                if recent_dir == 1:
                    signal = "资金流入放缓"
                else:
                    signal = "资金流出放缓"

            # 拐点：方向相反
            elif recent_dir != earlier_dir:
                if recent_dir == 1:
                    signal = "资金转向流入"
                else:
                    signal = "资金转向流出"

            # 持续：方向和强度都差不多
            elif recent_dir == 1:
                signal = "资金持续流入"
            else:
                signal = "资金持续流出"

    return OBVResult(
        obv=round(obv, 2),
        signal=signal,
    )


# ============================================================
# 辅助判断函数
# ============================================================

def is_stagflation(quote: Quote, klines: list[KlineData], price_threshold: float = 0.5, vol_threshold: float = 1.5) -> bool:
    """判断滞涨：涨幅小但放量

    价格上涨幅度很小但成交量明显放大，可能预示主力出货或上方抛压沉重。

    Args:
        quote: 当前行情
        klines: 历史K线
        price_threshold: 涨幅阈值（百分比），低于此值认为是小涨幅
        vol_threshold: 量比阈值，高于此值认为是放量

    Returns:
        True 表示存在滞涨现象
    """
    if quote.change_pct is None:
        return False

    if quote.change_pct < 0:
        return False

    if quote.change_pct > price_threshold:
        return False

    vol = estimate_full_day_volume(quote)
    if vol is None or vol <= 0:
        return False

    hist = [k.volume for k in klines[:-1] if k.volume and k.volume > 0][-10:]
    if len(hist) < 3:
        return False

    avg_vol = sum(hist) / len(hist)
    if avg_vol <= 0:
        return False

    ratio = vol / avg_vol
    return ratio >= vol_threshold


def is_above_ma_support(price: Optional[float], klines: list[KlineData], period: int = 20) -> bool:
    """判断股价站稳均线支撑

    检查当前价格是否站在 N 日均线之上，且均线呈上行趋势。

    Args:
        price: 当前价格
        klines: 历史K线
        period: 均线周期

    Returns:
        True 表示站稳均线支撑
    """
    if price is None or len(klines) < period + 1:
        return False

    closes = [k.close for k in klines if k.close is not None]
    if len(closes) < period + 1:
        return False

    # 计算当前均线和前一日均线
    curr_ma = sum(closes[-period:]) / period
    prev_ma = sum(closes[-(period + 1):-1]) / period

    # 价格在均线之上，且均线走平或向上
    return price >= curr_ma and prev_ma >= curr_ma * 0.998


def is_breakabove_bb_middle(price: Optional[float], klines: list[KlineData], period: int = 20) -> bool:
    """判断股价突破布林带中轨

    检查当前价格是否从下方突破布林带中轨（MA20），
    表示可能进入强势区间。

    Args:
        price: 当前价格
        klines: 历史K线
        period: 布林带中轨周期（MA20）

    Returns:
        True 表示从下方突破中轨
    """
    if price is None or len(klines) < period + 1:
        return False

    closes = [k.close for k in klines if k.close is not None]
    if len(closes) < period + 1:
        return False

    middle = sum(closes[-period:]) / period

    # 前一日价格在布林中轨下方，当日在上方
    prev_price = closes[-2]
    return prev_price < middle and price >= middle


def is_low_volume(klines: list[KlineData], lookback: int = 20) -> bool:
    """判断地量：成交量创近期新低

    检查当日成交量是否为近期 lookback 天内的最低值附近。

    Args:
        klines: 历史K线（含当日）
        lookback: 回看天数

    Returns:
        True 表示成交量处于近期地量水平
    """
    if len(klines) < lookback:
        return False

    volumes = [k.volume for k in klines[-lookback:] if k.volume is not None and k.volume > 0]
    if len(volumes) < 5:
        return False

    curr_volume = volumes[-1]
    min_volume = min(volumes)

    # 当日成交量在近期最低量的 1.2 倍以内
    return curr_volume <= min_volume * 1.2


# ============================================================
# 量价关系分析
# ============================================================

def analyze_volume_price(quote: Quote, klines: list[KlineData]) -> str:
    """分析量价关系

    对比今日成交量与 N 日均量，判断放量/缩量/平量，
    结合涨跌方向给出量价关系标注。

    Args:
        quote: 当前行情
        klines: 历史K线（含当日）

    Returns:
        量价关系描述字符串，如 "放量上涨", "缩量下跌", "平量震荡" 等
    """
    if not klines:
        return "数据不足"
    vol = estimate_full_day_volume(quote)
    if vol is None or vol <= 0:
        return "数据不足"

    # 取近 10 日（不含当日）的平均成交量作为基准
    hist = [k.volume for k in klines[:-1] if k.volume and k.volume > 0][-10:]
    if len(hist) < 3:
        return "数据不足"

    avg_vol = sum(hist) / len(hist)
    ratio = vol / avg_vol if avg_vol > 0 else 1.0
    change_pct = quote.change_pct or 0

    # 量比标注
    if ratio >= 1.5:
        vol_label = "放量"
    elif ratio <= 0.6:
        vol_label = "缩量"
    else:
        vol_label = "平量"

    # 结合方向
    if change_pct > 0.5:
        return f"{vol_label}上涨（量比{ratio:.2f}）"
    elif change_pct < -0.5:
        return f"{vol_label}下跌（量比{ratio:.2f}）"
    else:
        return f"{vol_label}震荡（量比{ratio:.2f}）"


# ============================================================
# 汇总
# ============================================================

def get_technical_summary(quote: Quote, klines: list[KlineData]) -> TechnicalSummary:
    """汇总所有技术指标

    Args:
        quote: 当前行情
        klines: 历史K线数据

    Returns:
        TechnicalSummary 包含所有指标和文字信号
    """
    closes = [k.close for k in klines if k.close is not None]
    highs = [k.high for k in klines if k.high is not None]
    lows = [k.low for k in klines if k.low is not None]

    rsi = calc_rsi(closes)
    macd = calc_macd(closes)
    kdj = calc_kdj(highs, lows, closes)
    sr = calc_support_resistance(klines)
    bb = calc_bollinger(closes)
    obv = calc_obv(klines)
    ma = calc_ma_alignment(klines)

    signals = []
    if rsi and rsi_signal(rsi) in ("超买", "严重超买"):
        signals.append(f"RSI超买({rsi})")
    elif rsi and rsi_signal(rsi) in ("超卖", "严重超卖"):
        signals.append(f"RSI超卖({rsi})")

    if macd.signal in ("金叉", "死叉"):
        signals.append(f"MACD{macd.signal}")
    if kdj.signal in ("金叉", "死叉", "超买", "超卖"):
        signals.append(f"KDJ{kdj.signal}")
    if bb.signal == "触及上轨":
        signals.append(f"布林触及上轨(带宽{bb.width}%)")
    elif bb.signal == "触及下轨":
        signals.append(f"布林触及下轨(带宽{bb.width}%)")
    if obv.signal and obv.signal not in ("中性", "数据不足"):
        signals.append(f"OBV{obv.signal}")

    # 均线排列信号
    if ma.alignment == "多头排列":
        signals.append("均线多头排列")
    elif ma.alignment == "多头回调":
        signals.append("均线多头回调(回踩中)")
    elif ma.alignment == "空头排列":
        signals.append("均线空头排列")
    elif ma.alignment == "空头反弹":
        signals.append("均线空头反弹(反压中)")

    # ---- 跳空缺口检测 ----
    gap = detect_gap(klines, quote.price or 0, quote.open or 0)
    if gap.has_gap:
        if gap.gap_type == "向上跳空":
            if gap.is_filled:
                signals.append(f"向上跳空{gap.gap_pct:+.1f}%(已回补)")
            elif gap.filled_pct >= 30:
                signals.append(f"向上跳空{gap.gap_pct:+.1f}%(回补{gap.filled_pct:.0f}%)")
            else:
                signals.append(f"向上跳空{gap.gap_pct:+.1f}%(未回补)")
        else:
            if gap.is_filled:
                signals.append(f"向下跳空{gap.gap_pct:+.1f}%(已回补)")
            elif gap.filled_pct >= 30:
                signals.append(f"向下跳空{gap.gap_pct:+.1f}%(回补{gap.filled_pct:.0f}%)")
            else:
                signals.append(f"向下跳空{gap.gap_pct:+.1f}%(未回补)")

    # ---- 关键位突破检测 ----
    breakout = check_key_level_breakout(klines, quote.price or 0, period=20)
    if breakout.has_breakout:
        signals.append(breakout.detail)

    # ---- 关键位动态行为分析 ----
    key_level = analyze_key_level_behavior(
        klines,
        quote.price or 0,
        support=sr.support,
        resistance=sr.resistance,
        atr=sr.atr,
        swing_supports=sr.swing_supports,
        swing_resistances=sr.swing_resistances,
        pivot_supports=sr.pivot_supports,
        pivot_resistances=sr.pivot_resistances,
        volume_clusters=sr.volume_clusters,
    )
    if key_level.has_resistance_rejection:
        signals.append(f"🔴 受压回落: {key_level.resistance_rejection_detail}")
    if key_level.has_support_confirmation:
        signals.append(f"🟢 支撑确认: {key_level.support_confirmation_detail}")
    if key_level.has_support_breakdown:
        signals.append(f"🚨 跌破支撑: {key_level.support_breakdown_detail}")
    if key_level.has_breakout_retest:
        signals.append(f"✅ 突破回踩确认: {key_level.breakout_retest_detail}")
    if key_level.support_strength in ("强", "中"):
        signals.append(f"📊 支撑{key_level.support_strength}度: {key_level.strength_summary}")
    if key_level.resistance_strength in ("强", "中"):
        signals.append(f"📊 压力{key_level.resistance_strength}度: {key_level.strength_summary}")

    return TechnicalSummary(
        rsi=rsi,
        rsi_signal=rsi_signal(rsi),
        macd_dif=macd.dif,
        macd_dea=macd.dea,
        macd_histogram=macd.histogram,
        macd_signal=macd.signal,
        kdj_k=kdj.k,
        kdj_d=kdj.d,
        kdj_j=kdj.j,
        kdj_signal=kdj.signal,
        support=sr.support,
        resistance=sr.resistance,
        swing_supports=sr.swing_supports or [],
        swing_resistances=sr.swing_resistances or [],
        pivot_supports=sr.pivot_supports or [],
        pivot_resistances=sr.pivot_resistances or [],
        volume_clusters=sr.volume_clusters or [],
        atr=sr.atr,
        bb_upper=bb.upper,
        bb_middle=bb.middle,
        bb_lower=bb.lower,
        bb_width=bb.width,
        bb_signal=bb.signal,
        obv=obv.obv,
        obv_signal=obv.signal,
        ma5=ma.ma5,
        ma10=ma.ma10,
        ma20=ma.ma20,
        ma60=ma.ma60,
        ma_alignment=ma.alignment,
        ma_alignment_detail=ma.detail,
        has_gap=gap.has_gap,
        gap_type=gap.gap_type,
        gap_pct=gap.gap_pct,
        gap_detail=gap.detail,
        gap_filled_pct=gap.filled_pct,
        breakout_type=breakout.breakout_type,
        breakout_detail=breakout.detail,
        has_resistance_rejection=key_level.has_resistance_rejection,
        resistance_rejection_detail=key_level.resistance_rejection_detail,
        has_support_confirmation=key_level.has_support_confirmation,
        support_confirmation_detail=key_level.support_confirmation_detail,
        has_support_breakdown=key_level.has_support_breakdown,
        support_breakdown_detail=key_level.support_breakdown_detail,
        has_breakout_retest=key_level.has_breakout_retest,
        breakout_retest_detail=key_level.breakout_retest_detail,
        support_strength=key_level.support_strength,
        resistance_strength=key_level.resistance_strength,
        strength_summary=key_level.strength_summary,
        signals=signals,
    )


# ============================================================
# 跳空缺口 & 关键位突破分析
# ============================================================

@dataclass
class GapInfo:
    """跳空缺口信息"""
    has_gap: bool = False
    gap_type: str = ""          # "向上跳空" / "向下跳空" / ""
    gap_pct: float = 0.0        # 跳空幅度(%)
    gap_upper: float = 0.0      # 缺口上沿 = max(今开, 昨收)
    gap_lower: float = 0.0      # 缺口下沿 = min(今开, 昨收)
    gap_size: float = 0.0       # 缺口宽度(绝对值)
    filled_pct: float = 0.0     # 回补进度(0-100%)
    is_filled: bool = False     # 是否已完全回补
    detail: str = ""


def detect_gap(klines: list[KlineData], current_price: float, current_open: float) -> GapInfo:
    """检测今日是否存在跳空缺口并计算回补进度

    判断逻辑：
    - 今日开盘价 vs 昨日收盘价
    - 向上跳空: 今开 > 昨收（缺口区间 = 昨收 ~ 今开）
    - 向下跳空: 今开 < 昨收（缺口区间 = 今开 ~ 昨收）

    Args:
        klines: K线数据（至少2根，最后一根为今日）
        current_price: 当前价格
        current_open: 今日开盘价

    Returns:
        GapInfo 对象
    """
    if len(klines) < 2 or current_open <= 0:
        return GapInfo()

    # 「昨收」应为上一交易日的收盘：日线即 klines[-2]；分钟线需跳过当日 bar，
    # 找昨日最后一根（否则连续两根 5 分钟 bar 会被误判成跳空）。
    today = (klines[-1].date or "")[:10]
    yesterday = None
    for k in reversed(klines[:-1]):
        if (k.date or "")[:10] != today:
            yesterday = k
            break
    if yesterday is None or yesterday.close is None or yesterday.close <= 0:
        return GapInfo()

    prev_close = yesterday.close
    gap_pct = (current_open - prev_close) / prev_close * 100

    info = GapInfo()

    if gap_pct >= 0.5:  # 向上跳空 ≥ 0.5%
        info.gap_type = "向上跳空"
        info.gap_lower = prev_close
        info.gap_upper = current_open
        info.gap_size = current_open - prev_close
        info.gap_pct = round(gap_pct, 2)
        info.has_gap = True
    elif gap_pct <= -0.5:  # 向下跳空 ≥ 0.5%
        info.gap_type = "向下跳空"
        info.gap_lower = current_open
        info.gap_upper = prev_close
        info.gap_size = prev_close - current_open
        info.gap_pct = round(gap_pct, 2)
        info.has_gap = True
    else:
        return info

    # 计算回补进度
    if info.has_gap and current_price > 0:
        if info.gap_type == "向上跳空":
            # 现价越接近缺口下沿(昨收)，回补越多
            if current_price <= info.gap_lower:
                info.filled_pct = 100.0
                info.is_filled = True
            else:
                filled = (info.gap_upper - current_price) / info.gap_size * 100
                info.filled_pct = round(max(0, filled), 1)
            info.detail = (
                f"{info.gap_type} {info.gap_pct:+.1f}% "
                f"(缺口{info.gap_lower:.2f}~{info.gap_upper:.2f}), "
                f"回补{info.filled_pct:.0f}%"
            )
        else:  # 向下跳空
            if current_price >= info.gap_upper:
                info.filled_pct = 100.0
                info.is_filled = True
            else:
                filled = (current_price - info.gap_lower) / info.gap_size * 100
                info.filled_pct = round(max(0, filled), 1)
            info.detail = (
                f"{info.gap_type} {info.gap_pct:+.1f}% "
                f"(缺口{info.gap_lower:.2f}~{info.gap_upper:.2f}), "
                f"回补{info.filled_pct:.0f}%"
            )

    return info


@dataclass
class BreakoutInfo:
    """关键位突破信息"""
    has_breakout: bool = False
    breakout_type: str = ""     # "突破近期高点" / "跌破近期低点" / ""
    level: float = 0.0          # 被突破的关键价位
    level_desc: str = ""        # 关键位描述（如"N日最高"）
    detail: str = ""


def check_key_level_breakout(
    klines: list[KlineData],
    current_price: float,
    period: int = 20,
) -> BreakoutInfo:
    """检查当前价是否突破近期关键高低点

    检测：
    - 突破 N 日最高点（看多信号）
    - 跌破 N 日最低点（看空信号）

    Args:
        klines: K线数据（不含今日，或今日为非最后一根）
        current_price: 当前价格
        period: 回看天数

    Returns:
        BreakoutInfo 对象
    """
    if len(klines) < period or current_price <= 0:
        return BreakoutInfo()

    # 取最近 N 日（不含今日）的 K 线
    window = klines[-period-1:-1] if len(klines) > period else klines[:-1]
    if len(window) < 5:
        return BreakoutInfo()

    highs = [k.high for k in window if k.high is not None]
    lows = [k.low for k in window if k.low is not None]
    if not highs or not lows:
        return BreakoutInfo()

    period_high = max(highs)
    period_low = min(lows)
    n_days = len(window)

    info = BreakoutInfo()

    if current_price > period_high:
        info.has_breakout = True
        info.breakout_type = "突破近期高点"
        info.level = period_high
        info.level_desc = f"{n_days}日最高"
        info.detail = (
            f"当前价{current_price:.2f}突破{n_days}日高点{period_high:.2f}"
        )
    elif current_price < period_low:
        info.has_breakout = True
        info.breakout_type = "跌破近期低点"
        info.level = period_low
        info.level_desc = f"{n_days}日最低"
        info.detail = (
            f"当前价{current_price:.2f}跌破{n_days}日低点{period_low:.2f}"
        )

    return info


# ============================================================
# 支撑/压力位动态行为分析
# ============================================================

@dataclass
class KeyLevelBehavior:
    """支撑/压力位动态行为分析结果

    检测价格在关键位（支撑/压力位）上的动态行为：
    受压回落、支撑确认、跌破支撑、突破后回踩确认、关键位强度。
    """
    # 压力位受阻回落
    has_resistance_rejection: bool = False
    resistance_rejection_level: Optional[float] = None
    resistance_rejection_detail: str = ""

    # 支撑位有效确认
    has_support_confirmation: bool = False
    support_confirmation_level: Optional[float] = None
    support_confirmation_detail: str = ""

    # 跌破支撑位
    has_support_breakdown: bool = False
    support_breakdown_level: Optional[float] = None
    support_breakdown_detail: str = ""

    # 突破后回踩确认
    has_breakout_retest: bool = False
    breakout_retest_level: Optional[float] = None
    breakout_retest_detail: str = ""

    # 支撑/压力位强度
    support_strength: str = ""       # "强" / "中" / "弱"
    resistance_strength: str = ""    # "强" / "中" / "弱"
    support_tests: int = 0
    resistance_tests: int = 0
    strength_summary: str = ""


def _merge_nearby_levels(levels: list[float], atr: float, zone_mult: float = 0.5) -> list[float]:
    """合并距离过近的关键位，返回去重后的关键位列表

    两个价位在 ATR * zone_mult 范围内视为同一个区域，
    取平均值作为合并后的价位。
    """
    if not levels or atr <= 0:
        return list(levels)

    merged: list[float] = []
    zone = atr * zone_mult
    remaining = sorted(set(levels))

    while remaining:
        pivot_level = remaining.pop(0)
        group = [pivot_level]
        # 收集所有在 zone 内的价位
        i = 0
        while i < len(remaining):
            if abs(remaining[i] - pivot_level) <= zone:
                group.append(remaining.pop(i))
            else:
                i += 1
        merged.append(round(sum(group) / len(group), 3))

    merged.sort()
    return merged


def _count_level_tests(
    klines: list[KlineData],
    level: float,
    atr: float,
    is_support: bool = True,
    zone_mult: float = 0.5,
) -> tuple[int, float]:
    """统计历史K线中关键位被测试的次数，带时间衰减

    Args:
        klines: K线数据
        level: 关键价位
        atr: ATR
        is_support: True=支撑位(看低点)，False=压力位(看高点)
        zone_mult: 接近区域的ATR倍数

    Returns:
        (weighted_tests, raw_tests) 时间衰减后的测试次数和原始次数
    """
    if atr <= 0 or level <= 0:
        return 0, 0

    zone = atr * zone_mult
    n = len(klines)
    total_weight = 0.0
    raw_count = 0

    for idx, k in enumerate(klines):
        if is_support:
            price = k.low
        else:
            price = k.high
        if price is None:
            continue

        if abs(price - level) <= zone:
            raw_count += 1
            # 时间衰减：最近 5 根权重 1.0，5-10 根 0.5，>10 根 0.25
            bars_ago = n - 1 - idx
            if bars_ago <= 5:
                weight = 1.0
            elif bars_ago <= 10:
                weight = 0.5
            else:
                weight = 0.25
            total_weight += weight

    return round(total_weight, 1), raw_count


def _calc_level_confluence(
    level: float,
    all_levels: list[float],
    atr: float,
    zone_mult: float = 0.5,
) -> int:
    """计算有多少个不同方法的关键位收敛在同一区域

    Returns:
        收敛的方法数 (≥3 → 强, 2 → 中, 1 → 弱)
    """
    if atr <= 0 or level <= 0:
        return 1
    zone = atr * zone_mult
    count = sum(1 for lv in all_levels if abs(lv - level) <= zone)
    return count


def _assess_level_strength(
    klines: list[KlineData],
    support: Optional[float],
    resistance: Optional[float],
    atr: Optional[float],
    all_supports: list[float],
    all_resistances: list[float],
) -> tuple[str, str, int, int, str]:
    """评估支撑位和压力位的强度

    Returns:
        (support_strength, resistance_strength, support_tests, resistance_tests, summary)
    """
    if atr is None or atr <= 0:
        return "", "", 0, 0, ""

    sup_strength = ""
    res_strength = ""
    sup_tests = 0
    res_tests = 0
    parts: list[str] = []

    # 支撑位强度
    if support is not None and support > 0:
        weighted, _ = _count_level_tests(klines, support, atr, is_support=True)
        sup_tests = max(1, round(weighted)) if weighted > 0 else 0
        confluence = _calc_level_confluence(support, all_supports, atr)
        if confluence >= 3 and weighted >= 3:
            sup_strength = "强"
        elif confluence >= 2 and weighted >= 2:
            sup_strength = "中"
        elif weighted >= 0.5:
            sup_strength = "弱"
        parts.append(f"支撑{support:.3f}: {sup_strength}({confluence}法共振,{weighted:.0f}次测试)")

    # 压力位强度
    if resistance is not None and resistance > 0:
        weighted, _ = _count_level_tests(klines, resistance, atr, is_support=False)
        res_tests = max(1, round(weighted)) if weighted > 0 else 0
        confluence = _calc_level_confluence(resistance, all_resistances, atr)
        if confluence >= 3 and weighted >= 3:
            res_strength = "强"
        elif confluence >= 2 and weighted >= 2:
            res_strength = "中"
        elif weighted >= 0.5:
            res_strength = "弱"
        parts.append(f"压力{resistance:.3f}: {res_strength}({confluence}法共振,{weighted:.0f}次测试)")

    return sup_strength, res_strength, sup_tests, res_tests, "; ".join(parts)


def analyze_key_level_behavior(
    klines: list[KlineData],
    current_price: float,
    support: Optional[float],
    resistance: Optional[float],
    atr: Optional[float],
    swing_supports: Optional[list[float]] = None,
    swing_resistances: Optional[list[float]] = None,
    pivot_supports: Optional[list[float]] = None,
    pivot_resistances: Optional[list[float]] = None,
    volume_clusters: Optional[list[float]] = None,
) -> KeyLevelBehavior:
    """分析价格在支撑/压力位上的动态行为

    检测 5 类信号：
    1. 压力位受阻回落：近期高点接近压力位后回落
    2. 支撑位有效确认：近期低点接近支撑位后反弹
    3. 跌破支撑位：当前价跌破关键支撑
    4. 突破后回踩确认：突破压力位后回落并站稳原压力位上方
    5. 支撑/压力位强度：多方法共振 + 历史测试次数评估

    Args:
        klines: 历史K线数据（至少 10 根）
        current_price: 当前价格
        support: 主支撑位
        resistance: 主压力位
        atr: ATR 值
        swing_supports: 摆动低点支撑位列表
        swing_resistances: 摆动高点压力位列表
        pivot_supports: 枢轴支撑位列表
        pivot_resistances: 枢轴压力位列表
        volume_clusters: 成交密集区列表

    Returns:
        KeyLevelBehavior 对象
    """
    result = KeyLevelBehavior()

    if not klines or len(klines) < 5 or current_price <= 0:
        return result

    if atr is None or atr <= 0:
        atr = current_price * 0.02  # 回退：假设 2% ATR

    # 收集所有支撑和压力位
    swing_supports = swing_supports or []
    swing_resistances = swing_resistances or []
    pivot_supports = pivot_supports or []
    pivot_resistances = pivot_resistances or []
    volume_clusters = volume_clusters or []
    all_sups = swing_supports + pivot_supports + volume_clusters
    all_res = swing_resistances + pivot_resistances + volume_clusters

    # 接近阈值
    proximity_zone = atr * 0.8       # "接近" 关键位的区域
    meaningful_move = atr * 0.4      # "有效" 反弹/回落的最小幅度
    retest_zone = atr * 0.6          # 回踩确认的容忍区域
    lookback_bars = min(15, len(klines) - 1)

    recent_bars = klines[-lookback_bars - 1:]  # 包含最近 lookback 根K线（不含可能的当日）

    # ---- 1. 压力位受阻回落 ----
    if resistance is not None and resistance > 0:
        recent_highs = [(k.high, k.date) for k in recent_bars if k.high is not None]
        for high, date in recent_highs:
            if abs(high - resistance) <= proximity_zone:
                # 高点接近压力位，检查是否有回落
                decline = high - current_price
                if decline >= meaningful_move and current_price < resistance:
                    decline_pct = (decline / high) * 100
                    result.has_resistance_rejection = True
                    result.resistance_rejection_level = resistance
                    result.resistance_rejection_detail = (
                        f"价格在{date}触及压力{resistance:.3f}(高点{high:.3f})后回落，"
                        f"当前{current_price:.3f}低于该高点{decline_pct:.1f}%，压力有效"
                    )
                    break

    # ---- 2. 支撑位有效确认 ----
    if support is not None and support > 0:
        recent_lows = [(k.low, k.date) for k in recent_bars if k.low is not None]
        for low, date in recent_lows:
            if abs(low - support) <= proximity_zone:
                # 低点接近支撑位，检查是否有反弹
                bounce = current_price - low
                if bounce >= meaningful_move and current_price > support:
                    bounce_pct = (bounce / low) * 100
                    result.has_support_confirmation = True
                    result.support_confirmation_level = support
                    result.support_confirmation_detail = (
                        f"价格在{date}回踩支撑{support:.3f}(低点{low:.3f})后反弹，"
                        f"当前{current_price:.3f}高于该低点{bounce_pct:.1f}%，支撑有效"
                    )
                    break

    # ---- 3. 跌破支撑位 ----
    if support is not None and support > 0 and current_price < support:
        breakdown_pct = (support - current_price) / support * 100
        # 跌破幅度需要有意义（超过 0.3 × ATR 的百分比）
        if breakdown_pct >= (atr / current_price * 30):  # at least 30% of daily ATR as %
            result.has_support_breakdown = True
            result.support_breakdown_level = support
            result.support_breakdown_detail = (
                f"当前价{current_price:.3f}跌破主支撑{support:.3f}，"
                f"偏离{breakdown_pct:.1f}%，支撑可能失效"
            )

    # ---- 4. 突破压力位后回踩确认 ----
    if resistance is not None and resistance > 0 and current_price > resistance:
        # 1) 先找是否有近期突破（高点 > 压力位）
        breakout_found = False
        breakout_bar_idx = -1
        for i, k in enumerate(recent_bars):
            if k.high is not None and k.high > resistance:
                breakout_found = True
                breakout_bar_idx = i
                break

        if breakout_found:
            # 2) 突破后是否有回踩（低点回到原压力位 ± retest_zone）
            for j in range(breakout_bar_idx + 1, len(recent_bars)):
                k = recent_bars[j]
                if k.low is not None and abs(k.low - resistance) <= retest_zone:
                    # 回踩确认：低点触及原压力位（现为支撑），且当前价站稳上方
                    result.has_breakout_retest = True
                    result.breakout_retest_level = resistance
                    result.breakout_retest_detail = (
                        f"突破压力{resistance:.3f}后在{k.date}回踩确认"
                        f"(低点{k.low:.3f})，当前{current_price:.3f}站稳上方，突破有效"
                    )
                    break

    # ---- 5. 支撑/压力位强度 ----
    sup_str, res_str, sup_t, res_t, str_summary = _assess_level_strength(
        klines, support, resistance, atr, all_sups, all_res
    )
    result.support_strength = sup_str
    result.resistance_strength = res_str
    result.support_tests = sup_t
    result.resistance_tests = res_t
    result.strength_summary = str_summary

    return result


# ============================================================
# 市场状态识别 + 多信号共振评分
# ============================================================

@dataclass
class MarketRegime:
    """市场状态评估"""
    regime: str = ""          # "趋势上涨"/"趋势下跌"/"震荡偏多"/"震荡偏空"/"窄幅震荡"
    confidence: str = ""      # "高"/"中"/"低"
    suggestion: str = ""      # 策略建议
    trend_strength: float = 0.0  # 趋势强度 0-100
    bb_squeeze: bool = False  # 布林带收窄（变盘前兆）


def detect_market_regime(
    tech: TechnicalSummary,
    price: float,
    atr: Optional[float] = None,
) -> MarketRegime:
    """识别当前市场状态（趋势/震荡），指导策略选择

    规则：
    - 均线多头/空头 + BB 带宽 > 中位值 → 趋势市
    - 均线缠绕 + BB 带宽 < 中位值 → 震荡市
    - 趋势强度 = |price - MA20| / ATR，> 2 为强趋势
    """
    result = MarketRegime()

    if not price or price <= 0:
        return result

    ma_align = tech.ma_alignment
    bb_width = tech.bb_width
    rsi = tech.rsi

    # 趋势强度
    if tech.ma20 and tech.ma20 > 0 and atr and atr > 0:
        result.trend_strength = round(abs(price - tech.ma20) / atr, 1)
    else:
        result.trend_strength = 1.0

    # BB 收窄检测
    if bb_width and bb_width < 5.0:
        result.bb_squeeze = True

    # 状态判断
    if ma_align in ("多头排列",):
        if result.trend_strength >= 2.0:
            result.regime = "趋势上涨"
            result.confidence = "高"
        else:
            result.regime = "趋势上涨"
            result.confidence = "中"
    elif ma_align in ("空头排列",):
        if result.trend_strength >= 2.0:
            result.regime = "趋势下跌"
            result.confidence = "高"
        else:
            result.regime = "趋势下跌"
            result.confidence = "中"
    elif ma_align in ("多头回调",) and rsi and rsi < 50:
        result.regime = "震荡偏多"
        result.confidence = "中"
    elif ma_align in ("空头反弹",) and rsi and rsi > 50:
        result.regime = "震荡偏空"
        result.confidence = "中"
    elif result.bb_squeeze:
        result.regime = "窄幅震荡"
        result.confidence = "高"
    else:
        result.regime = "震荡"
        result.confidence = "低"

    # 策略建议
    if result.regime.startswith("趋势上涨"):
        result.suggestion = "顺势做多，回调买入，不逆势做空"
    elif result.regime.startswith("趋势下跌"):
        result.suggestion = "反弹减仓，不抄底"
    elif result.regime.startswith("震荡"):
        result.suggestion = "高抛低吸，支撑买压力卖"
    elif result.regime == "窄幅震荡":
        result.suggestion = "观望等突破，做T空间小"

    return result


@dataclass
class StageDetection:
    """价格周期阶段识别结果（7 阶段全周期分类器）

    由 detect_stage() 计算，供 stock-analysis 与报告共用。
    三轴交叉：趋势轴（均线排列/MA20 斜率） + 量能轴（量比） + 动量轴（RSI/KDJ J 值），
    可选叠加资金轴（主力净流入，判断价量背离）。
    """
    stage: str = "数据不足"          # 下跌期 / 磨底期 / 启动期 / 主升浪 / 赶顶期 / 派发期 / 震荡市(方向未明)
    confidence: int = 0              # 0-100
    trend_axis: str = ""             # 趋势轴描述
    volume_axis: str = ""            # 量能轴描述
    momentum_axis: str = ""          # 动量轴描述
    fund_axis: str = ""              # 资金轴描述（未传入资金数据时为空）
    action: str = ""                 # 对应操作建议
    reasons: list[str] = None        # 命中判据（供展示/LLM）


def detect_stage(
    klines: list[KlineData],
    tech: Optional[TechnicalSummary] = None,
    main_inflow_1d: Optional[float] = None,   # 最新一日主力净流入（亿元）
    main_inflow_5d: Optional[float] = None,   # 近5日主力累计净流入（亿元）
    price_change_1d: Optional[float] = None,  # 最新一日涨跌幅（%）
) -> StageDetection:
    """识别当前价格周期阶段（7 阶段）

    阶段：下跌期 / 磨底期 / 启动期 / 主升浪 / 赶顶期 / 派发期 / 震荡市(方向未明)

    判定规则（三轴交叉，趋势轴定方向，量能/动量轴细化，资金轴做背离覆盖）：
    - 趋势轴：均线排列（多头/空头/缠绕/多头回调/空头反弹）+ 现价 vs MA20/MA60
    - 量能轴：量比 = 当日量 / 前5日均量（放量 ≥1.2 / 缩量 ≤0.8 / 温和）
    - 动量轴：RSI + KDJ J 值（超卖 J≤10 或 RSI≤30 / 超买 J≥90 或 RSI≥70）
    - 资金轴（可选）：价涨主力净流出 = 背离（派发/赶顶信号），价跌主力净流入 = 逆势吸筹（磨底确认）

    主要给 stock-analysis ②/③ 段与报告做「当前处于哪个阶段」的一等判断，
    替代此前由 AI 在数据包上临时合成的阶段归位。
    """
    result = StageDetection()
    result.reasons = []

    closes = [k.close for k in klines if k.close is not None]
    if len(closes) < 20:
        result.reasons.append("需至少 20 根 K 线")
        return result

    price = closes[-1]
    highs = [k.high for k in klines if k.high is not None]
    lows = [k.low for k in klines if k.low is not None]

    # ---- MA（直接算，不依赖 calc_ma_alignment 的 60 根硬门槛，≥20 根即可）----
    def _sma_last(series: list[float], period: int) -> Optional[float]:
        sma = calc_sma(series, period)
        return sma[-1] if sma and sma[-1] is not None else None

    ma5 = _sma_last(closes, 5)
    ma10 = _sma_last(closes, 10)
    ma20 = _sma_last(closes, 20)
    ma60 = _sma_last(closes, 60)  # <60 根时为 None

    ma20_prev = _sma_last(closes[:-1], 20)
    ma20_rising = ma20_prev is not None and ma20 is not None and ma20 > ma20_prev
    ma20_falling = ma20_prev is not None and ma20 is not None and ma20 < ma20_prev

    if ma5 is not None and ma10 is not None and ma20 is not None:
        if ma5 > ma10 > ma20 and (ma60 is None or ma20 > ma60):
            ma_align = "多头排列"
        elif ma5 < ma10 < ma20 and (ma60 is None or ma20 < ma60):
            ma_align = "空头排列"
        elif ma5 < ma10 and ma20_rising:
            ma_align = "多头回调"
        elif ma5 > ma10 and ma20_falling:
            ma_align = "空头反弹"
        else:
            ma_align = "缠绕"
    else:
        ma_align = "缠绕"

    # ---- 动量指标（tech 传入且有效时复用，否则自算）----
    if tech is not None and tech.rsi is not None and tech.kdj_j is not None and tech.macd_signal:
        rsi = tech.rsi
        j = tech.kdj_j
        macd_signal = tech.macd_signal
    else:
        rsi = calc_rsi(closes)
        kdj = calc_kdj(highs, lows, closes)
        j = kdj.j
        macd = calc_macd(closes)
        macd_signal = macd.signal

    # ---- 量能轴：量比 = 当日量 / 前5日均量 ----
    vols = [k.volume for k in klines if k.volume is not None]
    vol_ratio: Optional[float] = None
    if len(vols) >= 6 and vols[-1] and sum(vols[-6:-1]) > 0:
        vol_ratio = vols[-1] / (sum(vols[-6:-1]) / 5)

    # ---- 趋势轴 ----
    if ma_align == "多头排列":
        trend_axis = "多头排列"
    elif ma_align == "空头排列":
        trend_axis = "空头排列"
    elif ma_align == "多头回调":
        trend_axis = "多头回调"
    elif ma_align == "空头反弹":
        trend_axis = "空头反弹"
    else:
        trend_axis = "缠绕(无方向)"

    bias20 = (price - ma20) / ma20 * 100 if ma20 else 0.0

    # ---- 动量轴 ----
    overbought = (j is not None and j >= 90) or (rsi is not None and rsi >= 70)
    oversold = (j is not None and j <= 10) or (rsi is not None and rsi <= 30)
    if overbought:
        momentum_axis = "超买"
    elif oversold:
        momentum_axis = "超卖"
    else:
        momentum_axis = "中性"

    # ---- 量能轴描述 ----
    if vol_ratio is None:
        volume_axis = "—"
    elif vol_ratio >= 1.2:
        volume_axis = f"放量({vol_ratio:.2f}倍)"
    elif vol_ratio <= 0.8:
        volume_axis = f"缩量({vol_ratio:.2f}倍)"
    else:
        volume_axis = f"温和({vol_ratio:.2f}倍)"

    # ---- 阶段判定（决策树）----
    stage = "震荡市(方向未明)"
    confidence = 40

    recent_high_20 = max(closes[-20:])
    drawdown_high = (recent_high_20 - price) / recent_high_20 * 100 if recent_high_20 else 0.0

    if ma_align in ("空头排列", "空头反弹"):
        if vol_ratio is not None and vol_ratio <= 0.8 and oversold:
            stage = "磨底期"
            confidence = 65
            result.reasons.append("空头末期 + 缩量 + 超卖，抛压衰竭，左侧埋伏区")
        else:
            stage = "下跌期"
            confidence = 70 if ma_align == "空头排列" else 55
            result.reasons.append("均线空头，仍在下杀，别接飞刀")

    elif ma_align == "缠绕":
        if vol_ratio is not None and vol_ratio <= 0.8 and (oversold or (rsi is not None and rsi <= 40)):
            stage = "磨底期"
            confidence = 55
            result.reasons.append("均线缠绕 + 缩量 + 偏超卖，疑似底部横盘")
        else:
            stage = "震荡市(方向未明)"
            confidence = 45
            result.reasons.append("均线缠绕，方向未明，宜观望")

    elif ma_align in ("多头排列", "多头回调"):
        if overbought and (bias20 >= 15 or (vol_ratio is not None and vol_ratio >= 1.3)):
            stage = "赶顶期"
            confidence = 60
            result.reasons.append("超买 + 乖离过大/放天量，加速见顶，警惕止盈")
        elif vol_ratio is not None and vol_ratio >= 1.2 and macd_signal in ("金叉", "多头") and drawdown_high < 8:
            stage = "启动期"
            confidence = 60
            result.reasons.append("放量 + MACD 转多 + 距近期高点近，刚突破启动")
        else:
            stage = "主升浪"
            confidence = 65
            result.reasons.append("均线多头，趋势中继，持有为主")

    # 派发期：跌破 MA20 + 从近期高点回落 8%~25%（刚从高位回落，非深跌成空头）
    if ma20 and price < ma20 and 8 <= drawdown_high < 25 and ma_align != "空头排列":
        if vol_ratio is None or vol_ratio >= 0.9:
            stage = "派发期"
            confidence = 55
            result.reasons.append("跌破 MA20 + 高位回落 + 量能未缩，疑似派发出货")

    # ---- 资金轴（可选）：价量背离覆盖 ----
    if main_inflow_1d is not None:
        if main_inflow_1d < 0:
            if price_change_1d is not None and price_change_1d > 0:
                result.fund_axis = f"主力净流出 {main_inflow_1d:+.2f}亿(价涨背离)"
                if stage in ("主升浪", "启动期") and overbought:
                    stage = "赶顶期"
                    confidence = max(confidence, 70)
                    result.reasons.append("价涨但主力净流出，高位派发背离")
                elif stage == "主升浪":
                    result.reasons.append("价涨但主力净流出，动能存疑，追高需谨慎")
            else:
                result.fund_axis = f"主力净流出 {main_inflow_1d:+.2f}亿"
        else:
            result.fund_axis = f"主力净流入 {main_inflow_1d:+.2f}亿"
            if stage == "磨底期":
                confidence = max(confidence, 70)
                result.reasons.append("主力逆势净流入，磨底吸筹确认")
    elif main_inflow_5d is not None:
        if main_inflow_5d > 0:
            result.fund_axis = f"5日主力净流入 {main_inflow_5d:+.2f}亿"
            if stage == "磨底期":
                confidence = max(confidence, 70)
                result.reasons.append("5日主力净流入，磨底吸筹确认")
        else:
            result.fund_axis = f"5日主力净流出 {main_inflow_5d:+.2f}亿"

    result.stage = stage
    result.confidence = min(confidence, 95)
    result.trend_axis = trend_axis
    result.volume_axis = volume_axis
    result.momentum_axis = momentum_axis

    action_map = {
        "下跌期": "空仓观望，别接飞刀",
        "磨底期": "左侧分批埋伏，破位止损",
        "启动期": "右侧确认，可试仓追入",
        "主升浪": "持有为主，移动止盈",
        "赶顶期": "止盈减仓，不追高",
        "派发期": "离场/减仓，警惕补跌",
        "震荡市(方向未明)": "观望等方向",
    }
    result.action = action_map.get(stage, "观望")

    return result


@dataclass
class BoxRegime:
    """箱体震荡 + 网格适用性诊断结果

    由 detect_box_regime() 计算，供报告与 etf-grid skill 共用。
    """
    regime: str = ""               # 强箱体震荡 / 箱体震荡（偏中性）/ 弱箱体/方向未明 / 趋势市（不利网格）
    score: int = 0                 # 箱体震荡加权评分
    reasons: list[str] = None      # 命中理由（供展示/LLM）
    lower: Optional[float] = None  # 近60日低（箱体下沿）
    upper: Optional[float] = None  # 近60日高（箱体上沿）
    pos_pct: float = 50.0          # 现价在箱体中的百分位（0%下沿 / 100%上沿）
    avg_amp: Optional[float] = None  # 近20日平均日振幅 %
    atr_pct: Optional[float] = None
    is_box: bool = False           # 是否箱体震荡阶段（score >= 3）
    grid_verdict: str = ""         # 开启 / 观望 / 关闭
    grid_verdict_reason: str = ""
    grid_step: Optional[float] = None
    grid_step_pct: Optional[float] = None
    grid_grids: Optional[int] = None
    grid_base_pct: Optional[int] = None
    grid_stop: Optional[float] = None


def detect_box_regime(klines: list[KlineData], price: Optional[float] = None) -> BoxRegime:
    """诊断箱体震荡阶段 + 网格适用性（单一事实来源）

    与 .claude/skills/etf-grid/analyze_etf_grid.py 的箱体评分逻辑一致：
    加权评分 = 均线排列 + 区间涨跌幅 + 布林带宽 + 趋势斜率，映射为箱体档位；
    再结合近20日平均日振幅给出确定性网格判定（开启/观望/关闭）。

    Args:
        klines: 日 K 线（按时间升序，建议 >= 60 根）
        price: 现价，缺省时用最后一根 K 线收盘价

    Returns:
        BoxRegime 诊断结果
    """
    result = BoxRegime()
    if not klines:
        result.regime = "数据不足"
        return result

    closes = [k.close for k in klines if k.close is not None]
    highs = [k.high for k in klines if k.high is not None]
    lows = [k.low for k in klines if k.low is not None]
    if not closes:
        result.regime = "数据不足"
        return result

    # 现价兜底
    if price is None or price <= 0:
        price = closes[-1]

    ma_align = calc_ma_alignment(klines)
    bb = calc_bollinger(closes)
    sr = calc_support_resistance(klines, lookback=20)
    atr = sr.atr

    # 箱体上下沿（近60日高低）
    hi60 = max(highs[-60:]) if highs else None
    lo60 = min(lows[-60:]) if lows else None

    ret60 = (closes[-1] / closes[0] - 1) * 100 if closes[0] else None
    ret20 = (closes[-1] / closes[-21] - 1) * 100 if len(closes) >= 21 and closes[-21] else None

    atr_pct = atr / price * 100 if atr and price else None

    # 近20日平均日振幅
    amps = [
        (k.high - k.low) / k.close * 100
        for k in klines[-20:]
        if k.high and k.low and k.close and k.close > 0
    ]
    avg_amp = sum(amps) / len(amps) if amps else None

    # 趋势斜率（近60日，%/日）
    seg = closes[-60:] if len(closes) >= 60 else closes
    slope60 = _calc_linear_slope(seg) / seg[0] * 100 if seg and seg[0] else 0.0

    # 现价在箱体中的位置
    pos_pct = (price - lo60) / (hi60 - lo60) * 100 if hi60 is not None and lo60 is not None and hi60 > lo60 and price else 50.0

    # ---- 箱体震荡评分 ----
    score, reasons = 0, []
    if ma_align.alignment == "缠绕":
        score += 2
        reasons.append("均线缠绕（无明确趋势）")
    elif ma_align.alignment in ("多头排列", "空头排列"):
        score -= 2
        reasons.append(f"均线{ma_align.alignment}（趋势市，不利网格）")
    if ret60 is not None:
        if abs(ret60) < 5:
            score += 2
            reasons.append(f"近60日涨跌幅仅{ret60:+.2f}%（窄幅）")
        elif abs(ret60) < 10:
            score += 1
            reasons.append(f"近60日涨跌幅{ret60:+.2f}%（较窄）")
        elif abs(ret60) >= 20:
            score -= 2
            reasons.append(f"近60日涨跌幅{ret60:+.2f}%（单边趋势）")
    if bb.width is not None:
        if bb.width < 8:
            score += 1
            reasons.append(f"布林带宽{bb.width:.1f}%（收窄震荡）")
    if ret20 is not None and abs(ret20) < 4:
        score += 1
        reasons.append(f"近20日涨跌幅{ret20:+.2f}%（近期走平）")
    if abs(slope60) < 0.03:
        score += 1
        reasons.append(f"趋势斜率{slope60:+.3f}%/日（近水平）")

    if score >= 5:
        regime = "强箱体震荡"
    elif score >= 3:
        regime = "箱体震荡（偏中性）"
    elif score >= 1:
        regime = "弱箱体/方向未明"
    else:
        regime = "趋势市（不利网格）"

    # ---- 确定性网格判定（对应 etf-grid 三前提：箱体 + 波动率1%~4% + 非趋势）----
    is_box = score >= 3
    if score < 1:
        grid_verdict = "关闭"
        grid_verdict_reason = "趋势市，不利于网格"
    elif score < 3:
        grid_verdict = "观望"
        grid_verdict_reason = "弱箱体/方向未明"
    elif avg_amp is None:
        grid_verdict = "观望"
        grid_verdict_reason = "波动率数据不足"
    elif avg_amp < 1.0:
        grid_verdict = "观望"
        grid_verdict_reason = f"日均振幅{avg_amp:.2f}%过低，吃不到价差"
    elif avg_amp > 4.0:
        grid_verdict = "观望"
        grid_verdict_reason = f"日均振幅{avg_amp:.2f}%过高，破位风险大"
    else:
        grid_verdict = "开启"
        grid_verdict_reason = f"箱体震荡+日均振幅{avg_amp:.2f}%适中"

    # ---- 网格参数参考值 ----
    grid_step = grid_step_pct = grid_grids = grid_base_pct = grid_stop = None
    if hi60 is not None and lo60 is not None and hi60 > lo60 and price and price > 0:
        step_pct = max(1.2, min(3.0, (atr_pct or 1.5) * 1.5))
        step = round(price * step_pct / 100, 3)
        grids = max(1, round((hi60 - lo60) / step))
        if pos_pct < 33:
            base_pct = 60
        elif pos_pct <= 67:
            base_pct = 50
        else:
            base_pct = 40
        grid_step = step
        grid_step_pct = round(step_pct, 2)
        grid_grids = grids
        grid_base_pct = base_pct
        grid_stop = round(lo60 - step, 3)

    result.regime = regime
    result.score = score
    result.reasons = reasons
    result.lower = round(lo60, 3) if lo60 is not None else None
    result.upper = round(hi60, 3) if hi60 is not None else None
    result.pos_pct = round(pos_pct, 1)
    result.avg_amp = round(avg_amp, 2) if avg_amp is not None else None
    result.atr_pct = round(atr_pct, 2) if atr_pct is not None else None
    result.is_box = is_box
    result.grid_verdict = grid_verdict
    result.grid_verdict_reason = grid_verdict_reason
    result.grid_step = grid_step
    result.grid_step_pct = grid_step_pct
    result.grid_grids = grid_grids
    result.grid_base_pct = grid_base_pct
    result.grid_stop = grid_stop

    return result


def calc_composite_score(tech: TechnicalSummary, price: float, flow_pct: Optional[float] = None) -> dict:
    """多信号共振加权评分（0-100）

    权重分配：
    - 趋势（MA 排列）: 25分
    - 动量（RSI + KDJ）: 25分
    - 量价（量比 + OBV）: 20分
    - 资金（主力流向）: 15分
    - 关键位（支撑/压力）: 15分

    Args:
        tech: 技术指标汇总
        price: 当前价格
        flow_pct: 主力净流入占成交额%，None 时资金维度为0

    Returns:
        {"score": int, "label": str, "breakdown": dict, "signals": list}
    """
    score = 50  # 中性起始
    breakdown: dict[str, int] = {"趋势": 0, "动量": 0, "量价": 0, "资金": 0, "关键位": 0}
    signals: list[str] = []

    # 趋势 30分（回测：上升趋势均收益1.1%，权重应最高）
    ma = tech.ma_alignment
    if ma == "多头排列":
        breakdown["趋势"] = 25
        signals.append("MA多头")
    elif ma == "多头回调":
        breakdown["趋势"] = 12
        signals.append("MA多头回调(回踩)")
    elif ma == "空头反弹":
        breakdown["趋势"] = -12
        signals.append("MA空头反弹(反压)")
    elif ma == "空头排列":
        breakdown["趋势"] = -25
        signals.append("MA空头")
    # MA20 斜率辅助
    if tech.ma5 and tech.ma20 and tech.ma5 > tech.ma20:
        breakdown["趋势"] += 5 if breakdown["趋势"] > 0 else -5

    # 动量 25分（RSI + KDJ）
    rsi = tech.rsi
    if rsi is not None:
        if 40 <= rsi <= 60:
            breakdown["动量"] = 0  # 中性
        elif 30 <= rsi < 40:
            breakdown["动量"] = 10
            signals.append("RSI偏低(超卖边缘)")
        elif 60 < rsi <= 70:
            breakdown["动量"] = -10
            signals.append("RSI偏高(超买边缘)")
        elif rsi < 30:
            breakdown["动量"] = 15
            signals.append("RSI超卖")
        elif rsi > 70:
            breakdown["动量"] = -15
            signals.append("RSI超买")
    # KDJ 交叉
    kdj_sig = tech.kdj_signal
    if "金叉" in kdj_sig:
        breakdown["动量"] += 10 if breakdown["动量"] >= 0 else 5
    elif "死叉" in kdj_sig:
        breakdown["动量"] -= 10

    # 量价 20分
    obv_sig = tech.obv_signal
    bb_sig = tech.bb_signal
    if obv_sig and obv_sig not in ("中性", "数据不足"):
        if "加速流入" in obv_sig or "底背离" in obv_sig:
            breakdown["量价"] += 10
        elif "持续流入" in obv_sig or "转向流入" in obv_sig:
            breakdown["量价"] += 7
        elif "流入放缓" in obv_sig:
            breakdown["量价"] += 3
        elif "加速流出" in obv_sig or "顶背离" in obv_sig:
            breakdown["量价"] -= 10
        elif "持续流出" in obv_sig or "转向流出" in obv_sig:
            breakdown["量价"] -= 7
        elif "流出放缓" in obv_sig:
            breakdown["量价"] -= 3
        if breakdown["量价"] != 0:
            signals.append(f"OBV{obv_sig}")
    # BB 位置 + 带宽
    if "下轨" in bb_sig:
        breakdown["量价"] += 5
        signals.append("BB下轨(超跌)")
    elif "上轨" in bb_sig:
        breakdown["量价"] -= 5
        signals.append("BB上轨(超涨)")
    if tech.bb_width is not None and tech.bb_width < 5.0:
        breakdown["量价"] += 3
        signals.append("BB挤压(变盘临近)")

    # 均线乖离（中期极端）
    if tech.ma60 and price and tech.ma60 > 0:
        dev = (price - tech.ma60) / tech.ma60 * 100
        if dev > 25:
            breakdown["趋势"] -= 10
            signals.append(f"MA60乖离+{dev:.0f}%(顶部)")
        elif dev < -20:
            breakdown["趋势"] += 10
            signals.append(f"MA60乖离{dev:.0f}%(底部)")

    # 关键位 15分（各信号独立，不互斥）
    key_score = 0
    if tech.has_support_confirmation:
        key_score += 8
        signals.append("支撑确认")
    if tech.has_resistance_rejection:
        key_score -= 8
        signals.append("压力受阻")
    if tech.has_breakout_retest:
        key_score += 7
        signals.append("突破回踩")
    if tech.has_support_breakdown:
        key_score -= 8
        signals.append("跌破支撑")
    breakdown["关键位"] = max(-20, min(15, key_score))

    # 资金 15分（外部传入）
    if flow_pct is not None:
        if flow_pct >= 15:
            breakdown["资金"] = 12
            signals.append(f"主力大幅流入{flow_pct:.0f}%")
        elif flow_pct >= 8:
            breakdown["资金"] = 8
            signals.append(f"主力流入{flow_pct:.0f}%")
        elif flow_pct >= 3:
            breakdown["资金"] = 4
        elif flow_pct <= -12:
            breakdown["资金"] = -12
            signals.append(f"主力大幅流出{abs(flow_pct):.0f}%")
        elif flow_pct <= -7:
            breakdown["资金"] = -8
            signals.append(f"主力流出{abs(flow_pct):.0f}%")
        elif flow_pct <= -3:
            breakdown["资金"] = -4
        # else: 0 = 中性

    # 汇总
    for v in breakdown.values():
        score += v
    score = max(0, min(100, score))

    # 回测校准（中证1000 × 12 日）：本评分是 5~10 日动量信号，20日档反向——
    # ≥75 反而是最差档（-1.1%）、<35 反而 +1.2%，故标签只描述短线动量强度、不预测方向。
    if score >= 75:
        label = "🟢 短线强势"
    elif score >= 60:
        label = "🟢 短线偏强"
    elif score >= 45:
        label = "⚪ 中性"
    elif score >= 35:
        label = "🟡 短线偏弱"
    else:
        label = "🔴 短线弱势"

    return {"score": score, "label": label, "breakdown": breakdown, "signals": signals}


# ============================================================
# K线形态识别（纯 Python，不依赖 TA-Lib）
# ============================================================

def detect_candlestick_patterns(klines: list[KlineData]) -> list[str]:
    """检测最近3根K线的经典形态

    Returns:
        形态信号列表（中文标签）
    """
    if len(klines) < 3:
        return []
    patterns = []
    k1 = klines[-1]  # 最新
    k2 = klines[-2]
    k3 = klines[-3]

    if not all(k.open and k.close and k.high and k.low
               for k in [k1, k2, k3]):
        return []

    body1 = abs(k1.close - k1.open)
    body2 = abs(k2.close - k2.open)
    body3 = abs(k3.close - k3.open)
    upper1 = k1.high - max(k1.open, k1.close)
    lower1 = min(k1.open, k1.close) - k1.low
    upper2 = k2.high - max(k2.open, k2.close)
    lower2 = min(k2.open, k2.close) - k2.low

    is_bullish1 = k1.close > k1.open
    is_bearish1 = k1.close < k1.open
    is_bullish2 = k2.close > k2.open
    is_bearish2 = k2.close < k2.open

    # 1. 锤子线（底部反转）
    if is_bullish1 and lower1 > body1 * 2 and upper1 < body1 * 0.3 and body1 > 0:
        # 趋势确认：前两根是阴线
        if k3.close < k3.open or k2.close < k2.open:
            patterns.append("🔨 锤子线(底部反转)")

    # 2. 射击之星（顶部反转）
    if is_bearish1 and upper1 > body1 * 2 and lower1 < body1 * 0.3 and body1 > 0:
        if k3.close > k3.open or k2.close > k2.open:
            patterns.append("💫 射击之星(顶部反转)")

    # 3. 看涨吞没
    if is_bullish1 and is_bearish2 and k1.open < k2.close and k1.close > k2.open:
        patterns.append("🟢 看涨吞没(底部反转)")

    # 4. 看跌吞没
    if is_bearish1 and is_bullish2 and k1.open > k2.close and k1.close < k2.open:
        patterns.append("🔴 看跌吞没(顶部反转)")

    # 5. 十字星（变盘信号）
    if body1 < (k1.high - k1.low) * 0.15 and (k1.high - k1.low) > 0:
        direction = "底部" if k3.close < k3.open and k2.close < k2.open else ("顶部" if k3.close > k3.open and k2.close > k2.open else "")
        if direction:
            patterns.append(f"✝️ 十字星({direction}变盘)")
        else:
            patterns.append("✝️ 十字星(变盘信号)")

    # 6. 三连阳/三连阴
    if is_bullish1 and is_bullish2 and k3.close > k3.open:
        if body1 > body2 and body2 > body3:
            patterns.append("🟢 三连阳(强势)")
    if is_bearish1 and is_bearish2 and k3.close < k3.open:
        if body1 > body2 and body2 > body3:
            patterns.append("🔴 三连阴(弱势)")

    return patterns


# ============================================================
# TD Sequential（汤姆·迪马克 九转序列 / 序列低九·高九）
# ============================================================

@dataclass
class TDSequentialResult:
    """TD Sequential 结构计数结果（九转序列）。

    buy_counts / sell_counts：逐日运行中的结构计数（封顶 9，与同花顺/通达信九转数字一致）。
    buy_nines / sell_nines：已完成「9」的 bar 索引（每个连续段只记首个到 9 的位置）。
    cur_buy / cur_sell：最新一根 bar 的运行计数（0 = 当前无进行中的结构）。
    """
    buy_counts: list[int] = field(default_factory=list)
    sell_counts: list[int] = field(default_factory=list)
    buy_nines: list[int] = field(default_factory=list)
    sell_nines: list[int] = field(default_factory=list)
    cur_buy: int = 0
    cur_sell: int = 0


def td_sequential(closes: list[float]) -> TDSequentialResult:
    """汤姆·迪马克 TD Sequential 结构计数（九转序列），纯价格、仅依赖收盘价序列。

    规则（买入结构 / 序列低9）：逐日比较「收盘价 vs 4 根前收盘价」——
        close[i] < close[i-4] → 买入结构计数 +1（连续累计）
        否则 → 计数清零重来
    连续数到 9 记为一次「低9」（下跌动能衰竭、短线反弹的潜在信号）。
    卖出结构 / 高9 完全对称：close[i] > close[i-4] 连续数到 9。

    ETF / 指数 / 个股通用（只吃收盘价序列），不依赖 K 线高低点。
    """
    n = len(closes)
    buy_raw = [0] * n
    sell_raw = [0] * n
    for i in range(n):
        if i < 4 or closes[i] is None or closes[i - 4] is None:
            continue
        c, c4 = closes[i], closes[i - 4]
        if c < c4:
            buy_raw[i] = buy_raw[i - 1] + 1
        if c > c4:
            sell_raw[i] = sell_raw[i - 1] + 1
    return TDSequentialResult(
        buy_counts=[min(x, 9) for x in buy_raw],
        sell_counts=[min(x, 9) for x in sell_raw],
        buy_nines=[i for i in range(n) if buy_raw[i] == 9],
        sell_nines=[i for i in range(n) if sell_raw[i] == 9],
        cur_buy=min(buy_raw[-1], 9) if n else 0,
        cur_sell=min(sell_raw[-1], 9) if n else 0,
    )


def td_countdown(closes: list[float], highs: list[float], lows: list[float],
                 setup9_idx: int, direction: str = "buy") -> dict:
    """迪马克倒计时 13（简化版）：结构 9 完成后的二次确认计数。

    买入结构 9 完成后，逐日数「close[i] <= low[i-2]」（下跌动能仍未完全衰竭）到 13 根，
    作为底部反转的进一步确认；卖出结构 9 对称用「close[i] >= high[i-2]」。

    非严格迪马克口径（未实现 recycle / 反向结构 9 取消等规则），仅供结构 9 之后参考，
    不作为独立买卖信号。
    """
    count = 0
    bars_after = 0
    n = len(closes)
    for i in range(setup9_idx + 1, n):
        bars_after += 1
        if i - 2 < 0 or closes[i] is None:
            continue
        c = closes[i]
        if direction == "buy":
            ref = lows[i - 2] if lows and lows[i - 2] is not None else None
            if ref is not None and c <= ref:
                count += 1
        else:
            ref = highs[i - 2] if highs and highs[i - 2] is not None else None
            if ref is not None and c >= ref:
                count += 1
    return {"count": min(count, 13), "need": 13, "done": count >= 13, "bars_after": bars_after}
