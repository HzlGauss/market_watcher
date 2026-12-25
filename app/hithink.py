"""
同花顺官方金融数据服务 (fuyao.aicubes.cn) 客户端封装

直连 REST，复用 app.http_client 的 HttpClient（连接池/SSL/禁重定向；重试统一在 _get 内处理）。
返回纯 dict / list，不引入 pandas；所有函数在 key 缺失或请求失败时返回空，
供上层作为兜底源（新浪 → 同花顺 → AKShare）或主源（涨跌停/龙虎榜）使用。

API Key 从环境变量 HITHINK_FINANCE_API_KEY 按次读取（避免模块 import 时序问题）。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.http_client import hithink_client
from app.helpers import _detect_market
from app.utils import log

# 同花顺日期均为 Asia/Shanghai 00:00，统一用 +8 时区格式化，避免机器时区差异
_SH_TZ = timezone(timedelta(hours=8))

# 场内基金（ETF/LOF）代码号段：沪 51/56/58，深 15/16/18。
# 同花顺按资产域拆分端点——A 股行情与基金场内行情分属 a-share / fund 两套接口，
# ETF 代码传给 a-share 端点会报 1002 Unknown thscode，必须先按号段分流。
_ETF_CODE_PREFIXES = ("51", "56", "58", "15", "16", "18")


def _is_etf_code(code: str) -> bool:
    """6 位代码是否为场内基金（ETF/LOF），按号段判断。"""
    return str(code).strip().startswith(_ETF_CODE_PREFIXES)


def _api_key() -> str:
    """读取同花顺 API Key（空则上层直接短路）。"""
    return os.environ.get("HITHINK_FINANCE_API_KEY", "")


def thscode(code: str, market: str = "") -> str:
    """6 位代码 → 带交易所后缀 thscode（600519.SH / 002463.SZ）。"""
    c = str(code).strip()
    m = _detect_market(c, market)
    return f"{c}.{m}"


# 业务层瞬时错误重试码：429 限流 + 4001/5001/5002/5003（上游 DataAPI 超时/不可用/异常）。
# 这些通常退避重试即可恢复；其余业务错误（1002 参数非法、3001 代码不存在等）直接返回 None。
# 注意：code=4001 的 message 含 daily_limited 是「今日额度已用尽」，不重试并熔断至次日，
# 只有 rate_limited（或其他限流提示）才按瞬时错误退避重试。
_RETRY_CODES = {429, 4001, 5001, 5002, 5003}

# 账户限额（上游 2026-12-18.2 起：HTTP 429 + code=4001，message 区分 rate_limited / daily_limited）
_RETRY_AFTER_CAP = 30.0  # 对齐上游 CLI MAX_RETRY_AFTER_MS=30s，防 Retry-After 过长阻塞同步调用
_DAILY_LIMIT_LOCK = threading.Lock()
_DAILY_LIMIT_DAY = ""  # 当日触发 daily_limited 的上海日期(YYYY-MM-DD)；熔断至次日


def _sh_today() -> str:
    return datetime.now(_SH_TZ).strftime("%Y-%m-%d")


def _daily_limit_tripped() -> bool:
    """今日是否已触发同花顺日限额熔断（跨日自动解除）。"""
    return _DAILY_LIMIT_DAY == _sh_today()


def _trip_daily_limit(path: str, msg: str, request_id: str) -> None:
    """记录日限额熔断：当日不再调用同花顺接口，仅首次打 WARNING。"""
    global _DAILY_LIMIT_DAY
    with _DAILY_LIMIT_LOCK:
        first = _DAILY_LIMIT_DAY != _sh_today()
        _DAILY_LIMIT_DAY = _sh_today()
    if first:
        log.warning(
            f"同花顺账户今日额度已用尽(daily_limited)，停止自动重试至次日: "
            f"{path} request_id={request_id} msg={msg}"
        )


def _is_daily_limited(code, msg: str) -> bool:
    return code == 4001 and "daily_limited" in (msg or "")


def _retry_after_seconds(resp) -> Optional[float]:
    """解析 HTTP Retry-After 头（秒数或 HTTP-date），截断到 _RETRY_AFTER_CAP；无/非法返回 None。"""
    try:
        raw = resp.headers.get("Retry-After") if resp is not None else None
    except Exception:
        raw = None
    if not raw:
        return None
    raw = str(raw).strip()
    try:
        if raw.isdigit():
            secs = float(raw)
        else:
            from email.utils import parsedate_to_datetime

            dt = parsedate_to_datetime(raw)
            if dt is None:
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            secs = (dt - datetime.now(timezone.utc)).total_seconds()
    except Exception:
        return None
    return max(0.0, min(float(secs), _RETRY_AFTER_CAP))

# 盘前/非交易时段，A 股实时快照是上一交易日的陈旧数据，上游按「超过 30s 硬过期」返回
# 5003（A-share snapshot exceeded hard expiry PT30S）。秒级重试无法恢复 → 不重试；
# 同一端点日志加 60s 冷却，避免每轮扫描刷屏。连续竞价时段出现才升级为 WARNING。
_EXPIRY_LOG_TS: dict[str, float] = {}


def _log_snapshot_expired(path: str, msg: str) -> None:
    now = time.time()
    if now - _EXPIRY_LOG_TS.get(path, 0.0) < 60:
        return
    _EXPIRY_LOG_TS[path] = now
    t = datetime.now(_SH_TZ)
    minutes = t.hour * 60 + t.minute
    in_session = (570 <= minutes < 690) or (780 <= minutes < 900)  # 09:30-11:30 / 13:00-15:00
    text = f"同花顺快照已过期(code=5003, {msg})，跳过本轮："
    if in_session:
        log.warning(text + "连续竞价时段出现，疑似上游异常")
    else:
        log.info(text + "非连续竞价时段属正常，开盘后自动恢复")


def _get(path: str, params: Optional[dict] = None, _retries: int = 2):
    """带鉴权 GET，返回 payload 的 data 字段；key 缺失 / 失败 / 业务错误返回 None。

    重试统一在本函数处理（hithink_client 已关闭 urllib3 层重试，见 app/http_client.py）：
      - HTTP 429 / code=4001：message 含 daily_limited → 进程级熔断至次日、不重试；
        其余（rate_limited）→ 退避重试（优先 Retry-After，截断 ≤30s）。
      - code=5001/5002/5003 与网络/HTTP 异常 → 有限退避重试 _retries 次。
      - 快照硬过期（5003 hard expiry）确定性失败，不重试。
    """
    key = _api_key()
    if not key:
        return None
    if _daily_limit_tripped():
        return None
    for attempt in range(_retries + 1):
        resp = hithink_client.get(path, params=params, headers={"X-api-key": key})
        if resp is None:
            if attempt < _retries:
                wait = 1.5 * (attempt + 1)
                log.warning(f"同花顺接口请求失败（网络/HTTP 异常），{wait:.1f}s 后重试({attempt + 1}/{_retries})...")
                time.sleep(wait)
                continue
            return None
        status = getattr(resp, "status_code", 200)
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if not isinstance(payload, dict):
            if attempt < _retries:
                ra = _retry_after_seconds(resp)
                wait = ra if ra is not None else 1.5 * (attempt + 1)
                log.warning(
                    f"同花顺接口返回非 JSON 响应(HTTP {status})，{wait:.1f}s 后重试({attempt + 1}/{_retries})..."
                )
                time.sleep(wait)
                continue
            log.warning(f"同花顺接口返回非 JSON 响应(HTTP {status}): {path}")
            return None
        code = payload.get("code")
        if code == 0:
            return payload.get("data")
        msg = str(payload.get("message") or "")
        request_id = str(payload.get("request_id") or "-")
        # 日限额：停止自动重试，进程级熔断到次日（HTTP 429 与 HTTP 200 旧口径都覆盖）
        if _is_daily_limited(code, msg):
            _trip_daily_limit(path, msg, request_id)
            return None
        # 快照硬过期是确定性的（盘前/非交易时段拿不到新快照），重试只会白等 5.5s。
        if code == 5003 and "hard expiry" in msg:
            _log_snapshot_expired(path, msg)
            return None
        retryable = status == 429 or code in _RETRY_CODES
        if retryable and attempt < _retries:
            ra = _retry_after_seconds(resp)
            wait = ra if ra is not None else 1.5 * (attempt + 1)
            log.warning(
                f"同花顺接口瞬时错误(code={code}, HTTP {status}, request_id={request_id})，"
                f"{wait:.1f}s 后重试({attempt + 1}/{_retries})..."
            )
            time.sleep(wait)
            continue
        log.warning(f"同花顺接口返回错误: code={code} {msg} (request_id={request_id})")
        return None
    return None


def _fetch_all_pages(path: str, params: Optional[dict] = None) -> list[dict]:
    """分页接口拉全量（size=200，循环 pages）。"""
    items: list[dict] = []
    page = 1
    while True:
        p = dict(params or {})
        p["page"] = page
        p["size"] = 200
        data = _get(path, p)
        if not data:
            break
        items.extend(data.get("item", []) or [])
        pages = (data.get("pagination") or {}).get("pages") or 0
        if page >= pages:
            break
        page += 1
    return items


def _fmt_date(date_ms) -> str:
    """毫秒戳 → YYYY-MM-DD（Asia/Shanghai）。"""
    if not date_ms:
        return ""
    try:
        return datetime.fromtimestamp(int(date_ms) / 1000, tz=_SH_TZ).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _ymd_to_ms(date: str) -> int:
    """YYYYMMDD → Asia/Shanghai 00:00 毫秒戳。"""
    try:
        dt = datetime.strptime(str(date), "%Y%m%d")
        return int(dt.replace(tzinfo=_SH_TZ).timestamp() * 1000)
    except Exception:
        return 0


# 标的目录本地缓存（TTL 12h）：同花顺代码表几乎不变，本地缓存可省请求、抗限流。
# 缓存全量目录，search 先本地子串匹配，命中即返回；miss / 缓存过期再打远端。
_TICKERS_CACHE_PATH = Path(__file__).resolve().parents[1] / "data" / "tickers_cache.json"
_TICKERS_CACHE_TTL = 12 * 3600


def _load_tickers_cache() -> tuple[list[dict] | None, float | None]:
    try:
        if not _TICKERS_CACHE_PATH.exists():
            return None, None
        blob = json.loads(_TICKERS_CACHE_PATH.read_text(encoding="utf-8"))
        return list(blob.get("item") or []), float(blob.get("cached_at") or 0)
    except (json.JSONDecodeError, OSError, ValueError):
        return None, None


def _write_tickers_cache(items: list[dict]) -> None:
    try:
        _TICKERS_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _TICKERS_CACHE_PATH.write_text(
            json.dumps({"cached_at": time.time(), "item": items}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def fetch_tickers_list(asset_type: str = "", refresh: bool = False) -> list[dict]:
    """分页拉全量标的目录。asset_type 空=全部类型；refresh=True 时刷新本地缓存。

    返回 item 列表，字段含 thscode/ticker/name/exchange/asset_type/currency/list_date。
    """
    if not refresh:
        items, cached_at = _load_tickers_cache()
        if items and cached_at and (time.time() - cached_at) < _TICKERS_CACHE_TTL:
            return items
    out: list[dict] = []
    offset = 0
    limit = 1000
    while True:
        params: dict = {"limit": limit, "offset": offset}
        if asset_type:
            params["asset_type"] = asset_type
        data = _get("/api/meta/tickers/list", params)
        if not data:
            break
        items = list(data.get("item") or [])
        out.extend(items)
        if len(items) < limit:
            break
        offset += limit
    if out and refresh:
        _write_tickers_cache(out)
    return out


def _local_ticker_search(items: list[dict], q: str, asset_type: str, limit: int) -> list[dict]:
    ql = q.lower()
    asset_types = {t for t in (asset_type or "").split(",") if t}
    out: list[dict] = []
    for it in items:
        if asset_types and it.get("asset_type") not in asset_types:
            continue
        hay = " ".join(str(it.get(k) or "") for k in ("thscode", "ticker", "name")).lower()
        if ql in hay:
            out.append(it)
            if len(out) >= limit:
                break
    return out


def fetch_meta_search(q: str, asset_type: str = "", limit: int = 10) -> list[dict]:
    """标的检索/消歧：按 thscode/ticker/中文名/英文名 跨市场搜索。

    asset_type: a-share / a-share-index / fund-otc / fund-etf / fund-lof / ...（逗号分隔）。
    先走本地缓存（全量目录子串匹配），未命中或缓存缺失再打远端。
    缓存可用 fetch_tickers_list(refresh=True) 预热。
    """
    if not q:
        return []
    limit = max(1, min(int(limit), 50))
    items, cached_at = _load_tickers_cache()
    if items and cached_at and (time.time() - cached_at) < _TICKERS_CACHE_TTL:
        hits = _local_ticker_search(items, q, asset_type, limit)
        if hits:
            return hits
    params: dict = {"q": q, "limit": limit}
    if asset_type:
        params["asset_type"] = asset_type
    data = _get("/api/meta/tickers/search", params)
    return list(data.get("item") or []) if data else []


# ============================================================
# 行情快照
# ============================================================

def fetch_snapshot(thscodes: list[str]) -> dict[str, dict]:
    """批量实时快照，返回 {ticker: item}。

    A 股走 /api/a-share/prices/snapshot（批量）；ETF/LOF 走
    /api/fund/market/snapshot（仅支持单只，逐只请求后合并）。
    混传 ETF 到 a-share 快照会让整批 1002 失败，故按号段先分流。

    item 字段: thscode/ticker/last_price/price_change/price_change_ratio_pct/
               open_price/high_price/low_price/prev_price/volume/turnover
    """
    if not thscodes:
        return {}
    a_share = [ts for ts in thscodes if not _is_etf_code(str(ts).split(".", 1)[0])]
    etfs = [ts for ts in thscodes if _is_etf_code(str(ts).split(".", 1)[0])]

    out: dict[str, dict] = {}

    if a_share:
        data = _get("/api/a-share/prices/snapshot", {"thscodes": ",".join(a_share)})
        if data:
            for it in data.get("item") or []:
                out[str(it.get("ticker", ""))] = it

    for ts in etfs:
        data = _get("/api/fund/market/snapshot", {"thscode": ts})
        if data:
            for it in data.get("item") or []:
                out[str(it.get("ticker", ""))] = it

    return out


def fetch_all_market_snapshot(limit: int = 1000) -> list[dict]:
    """全市场 A 股实时快照（limit/offset 分页拉满），返回 item 列表。

    用于市场广度统计：prices/snapshot 的 total 给全市场总只数，逐页拉取直至拉满。
    每项含 ticker/last_price/price_change_ratio_pct/turnover(元)/volume，
    可本地重建涨跌家数、成交额合计。失败/断连返回空列表（调用方回退）。
    """
    out: list[dict] = []
    offset = 0
    limit = max(100, min(int(limit), 2000))
    while True:
        data = _get("/api/a-share/prices/snapshot", {"limit": limit, "offset": offset})
        if not data:
            break
        items = list(data.get("item") or [])
        out.extend(items)
        total = data.get("total") or 0
        if not items or len(out) >= total:
            break
        offset += limit
    return out


# ============================================================
# 历史日K线
# ============================================================

# 历史端点单次 [start, end] 最多跨 5 年（日历日），超出报 code=1003；拉更长历史需分片。
_MAX_SPAN_DAYS = 1825


def _fetch_hist_window(
    path: str, thscode_: str, interval: str,
    start_ms: int, end_ms: int, adjust: Optional[str] = None,
) -> list[dict]:
    """单窗口历史K线（升序 dict 列表），请求失败/无数据返回空。"""
    params = {"thscode": thscode_, "interval": interval, "start": int(start_ms), "end": int(end_ms)}
    if adjust:
        params["adjust"] = adjust
    data = _get(path, params)
    if not data:
        return []
    items = sorted((data.get("item") or []), key=lambda x: x.get("date_ms", 0))
    return [
        {
            "date": _fmt_date(it.get("date_ms")),
            "open": it.get("open_price"),
            "high": it.get("high_price"),
            "low": it.get("low_price"),
            "close": it.get("close_price"),
            "volume": it.get("volume"),
        }
        for it in items
    ]


def fetch_daily_kline(code: str, market: str = "", days: int = 60, adjust: str = "forward") -> list[dict]:
    """日K线（升序），返回 [{date, open, high, low, close, volume}]。

    同花顺仅支持 interval=1d（日线）；分钟线无此能力，勿调用。历史端点单次
    [start, end] 最多跨 5 年（超出报 code=1003），且基金（ETF）历史数据深度本身
    只保留约 5 年，故窗口直接收窄到最近 5 年，更早无数据、无需分片。
    """
    c = str(code).strip()
    # ETF/LOF/封闭基金号段（51/56/58/15/16/18 开头）走基金场内历史行情端点；
    # 该端点仅 ETF 支持历史、固定前复权且不接受 adjust 参数。
    is_etf = _is_etf_code(c)
    path = "/api/fund/market/historical" if is_etf else "/api/a-share/prices/historical"
    adjust_param = None if is_etf else adjust
    ts = thscode(code, market)

    end = datetime.now(_SH_TZ)
    start = end - timedelta(days=int(days) * 2 + 5)  # 覆盖周末/节假日冗余
    start = max(start, end - timedelta(days=_MAX_SPAN_DAYS))  # 单次跨度上限 5 年

    items = _fetch_hist_window(
        path, ts, "1d",
        start.timestamp() * 1000, end.timestamp() * 1000, adjust_param,
    )
    return items[-int(days):]


# ============================================================
# 批量历史 K 线 / 批量三表（原生批量端点，单批 ≤10 只）
# ============================================================

_BATCH_MAX = 10


def _ths6(c: str) -> str:
    """6 位代码（或已带后缀）→ 带交易所后缀 thscode；去掉可能的前导/重复后缀。"""
    return thscode(str(c).strip().split(".", 1)[0])


def _bar(it: dict) -> dict:
    """单根 K 线原始记录 → {date, open, high, low, close, volume}（date=YYYY-MM-DD）。"""
    return {
        "date": _fmt_date(it.get("date_ms")),
        "open": it.get("open_price"),
        "high": it.get("high_price"),
        "low": it.get("low_price"),
        "close": it.get("close_price"),
        "volume": it.get("volume"),
    }


def _batch_groups(data) -> dict[str, list[dict]]:
    """批量端点 data.item[] → {6位代码: [记录]}（保留原顺序，空组为 []）。"""
    out: dict[str, list[dict]] = {}
    if not data:
        return out
    for grp in data.get("item") or []:
        code6 = str(grp.get("thscode", "")).split(".", 1)[0]
        if code6:
            out[code6] = list(grp.get("item") or [])
    return out


def fetch_daily_kline_batch(codes: list[str], start_ms: int, end_ms: int,
                            adjust: str = "forward", interval: str = "1d") -> dict[str, list[dict]]:
    """批量日K（A 股，非 ETF），单批 ≤10 只自动分片，返回 {6位代码: [bar]（升序）}。

    ETF 号段不在此端点（混传整批 1002 失败），ETF 用 fetch_fund_kline_batch。
    """
    out: dict[str, list[dict]] = {}
    ts = [_ths6(c) for c in codes if _ths6(c)]
    for i in range(0, len(ts), _BATCH_MAX):
        chunk = ts[i:i + _BATCH_MAX]
        data = _get("/api/a-share/prices/historical-batch", {
            "thscodes": ",".join(chunk),
            "interval": interval,
            "start": int(start_ms),
            "end": int(end_ms),
            "adjust": adjust,
        })
        for code6, rows in _batch_groups(data).items():
            out[code6] = sorted([_bar(r) for r in rows], key=lambda b: b["date"])
    return out


def fetch_fund_kline_batch(codes: list[str], start_ms: int, end_ms: int) -> dict[str, list[dict]]:
    """场内基金（ETF/LOF）批量历史日线（固定前复权），单批 ≤10 只，返回 {6位代码: [bar]（升序）}。"""
    out: dict[str, list[dict]] = {}
    ts = [_ths6(c) for c in codes if _ths6(c)]
    for i in range(0, len(ts), _BATCH_MAX):
        chunk = ts[i:i + _BATCH_MAX]
        data = _get("/api/fund/market/historical-batch", {
            "thscodes": ",".join(chunk),
            "interval": "1d",
            "start": int(start_ms),
            "end": int(end_ms),
        })
        for code6, rows in _batch_groups(data).items():
            out[code6] = sorted([_bar(r) for r in rows], key=lambda b: b["date"])
    return out


def fetch_index_kline_batch(thscodes: list[str], start_ms: int, end_ms: int) -> dict[str, list[dict]]:
    """指数/板块批量历史日K（单批 ≤10），返回 {完整thscode(含 .SH/.SZ/.TI): [bar]（升序）}。

    指数无复权语义、无 adjust 参数；thscode 需带交易所/板块后缀（000001.SH、886042.TI）。
    """
    out: dict[str, list[dict]] = {}
    ts = [str(c).strip() for c in thscodes if str(c).strip()]
    for i in range(0, len(ts), _BATCH_MAX):
        chunk = ts[i:i + _BATCH_MAX]
        data = _get("/api/a-share-index/prices/historical-batch", {
            "thscodes": ",".join(chunk),
            "interval": "1d",
            "start": int(start_ms),
            "end": int(end_ms),
        })
        if not data:
            continue
        for grp in data.get("item") or []:
            k = str(grp.get("thscode", "")).strip()
            if k:
                out[k] = sorted([_bar(r) for r in (grp.get("item") or [])], key=lambda b: b["date"])
    return out


def _fetch_fin_batch(path: str, codes: list[str], period: str = "annual",
                     limit: int = 4) -> dict[str, list[dict]]:
    """批量三表（单批 ≤10 只），返回 {6位代码: [报表行]（报告期倒序，最新在前）}。

    行内补 report_date/period_end（YYYY-MM-DD），与单股版 fetch_*_statements 输出对齐。
    """
    out: dict[str, list[dict]] = {}
    ts = [_ths6(c) for c in codes if _ths6(c)]
    for i in range(0, len(ts), _BATCH_MAX):
        chunk = ts[i:i + _BATCH_MAX]
        data = _get(path, {
            "thscodes": ",".join(chunk),
            "period": period,
            "limit": int(limit),
        })
        for code6, rows in _batch_groups(data).items():
            for it in rows:
                it["report_date"] = _fmt_date(it.get("report_date_ms"))
                it["period_end"] = _fmt_date(it.get("period_end_ms"))
            out[code6] = rows
    return out


def fetch_income_statements_batch(codes: list[str], period: str = "annual", limit: int = 4) -> dict[str, list[dict]]:
    """批量利润表（单批 ≤10 只），返回 {6位代码: [利润表行]（报告期倒序）}。"""
    return _fetch_fin_batch("/api/a-share/financials/income-statements-batch", codes, period, limit)


def fetch_balance_sheets_batch(codes: list[str], period: str = "annual", limit: int = 4) -> dict[str, list[dict]]:
    """批量资产负债表（单批 ≤10 只），返回 {6位代码: [资产负债表行]（报告期倒序）}。"""
    return _fetch_fin_batch("/api/a-share/financials/balance-sheets-batch", codes, period, limit)


def fetch_cash_flow_statements_batch(codes: list[str], period: str = "annual", limit: int = 4) -> dict[str, list[dict]]:
    """批量现金流量表（单批 ≤10 只），返回 {6位代码: [现金流量表行]（报告期倒序）}。"""
    return _fetch_fin_batch("/api/a-share/financials/cash-flow-statements-batch", codes, period, limit)


# ============================================================
# 涨跌停 / 炸板池
# ============================================================

def fetch_limit_pool(kind: str, date: str = "") -> list[dict]:
    """涨停/跌停/炸板池，返回 item 列表。

    kind: 'limit_up' | 'limit_down' | 'limit_break'
    date: YYYYMMDD，空则取最近交易日。
    """
    path = {
        "limit_up": "/api/a-share/special-data/limit-up-pool",
        "limit_down": "/api/a-share/special-data/limit-down-pool",
        "limit_break": "/api/a-share/special-data/limit-break-pool",
    }.get(kind)
    if not path:
        return []
    params: dict = {}
    if date:
        params["date_ms"] = _ymd_to_ms(date)
    return _fetch_all_pages(path, params)


# ============================================================
# 龙虎榜
# ============================================================

def fetch_dragon_tiger(date: str = "", board_type: str = "all") -> tuple[list[dict], str]:
    """龙虎榜榜单，返回 (stock_items 列表, trade_date)。

    date: YYYY-MM-DD，空则取最近交易日；board_type: all/org/hot_money。
    trade_date: 龙虎榜真实交易日（YYYY-MM-DD），龙虎榜 T+1 披露，可能早于当前日期。
    """
    params: dict = {"board_type": board_type}
    if date:
        params["date"] = date
    data = _get("/api/a-share/special-data/dragon-tiger-list", params)
    if not data:
        return [], ""
    items = list(data.get("stock_items") or [])
    trade_date = str(data.get("trade_date") or "")
    return items, trade_date


# ============================================================
# 交易日历
# ============================================================

def fetch_trade_days() -> list[str]:
    """A 股近一年交易日列表（YYYYMMDD，升序）。"""
    data = _get("/api/a-share/calendar/trading-days")
    if not data:
        return []
    days = [str(it.get("date", "")) for it in (data.get("item") or [])]
    return [d for d in days if d]


# 交易日集合缓存（TTL 24h）：is_trading_time 每轮扫描都调用，不能次次打远端。
_TRADE_DAYS_CACHE: dict = {"set": None, "ts": 0.0}
_TRADE_DAYS_TTL = 24 * 3600


def trading_days_set() -> Optional[set]:
    """近一年交易日集合（YYYYMMDD），带 24h TTL；API 失败保留上次缓存（可能为 None）。"""
    now = time.time()
    if _TRADE_DAYS_CACHE["set"] is not None and now - _TRADE_DAYS_CACHE["ts"] < _TRADE_DAYS_TTL:
        return _TRADE_DAYS_CACHE["set"]
    days = fetch_trade_days()
    if not days:
        return _TRADE_DAYS_CACHE["set"]
    _TRADE_DAYS_CACHE["set"] = set(days)
    _TRADE_DAYS_CACHE["ts"] = now
    return _TRADE_DAYS_CACHE["set"]


def is_trading_day(d) -> bool:
    """是否 A 股交易日（datetime/date）。周末→False；节假日/调休→查日历；日历不可用→按「非周末即交易日」兜底。

    交易日历固定窗口为 [今日-1年, 今日]，故「今日」恒在窗口内、判定可靠。
    """
    if d.weekday() >= 5:
        return False
    s = trading_days_set()
    if s is None:
        return True  # 日历不可用（无 key / 接口失败），回退到「非周末即交易日」
    return d.strftime("%Y%m%d") in s


# ============================================================
# 估值快照
# ============================================================

def fetch_valuations_snapshot(thscodes: list[str]) -> list[dict]:
    """批量 A 股估值快照（PE-TTM/MRQ、PB、PS、PCF），一次最多 100 只。

    返回 item 列表，字段: thscode/ticker/name/pe_ttm/pe_mrq/pb_mrq/ps_ttm/pcf_ttm。
    估值允许为 null（未披露）或负数（亏损/负现金流），调用方不得补零或取绝对值。
    """
    codes = [thscode(c) for c in thscodes]
    if not codes:
        return []
    data = _get("/api/a-share/valuations/snapshot", {"thscodes": ",".join(codes)})
    return list(data.get("item") or []) if data else []


# ============================================================
# 财务报表（利润表 / 资产负债表 / 现金流量表 / 财务指标）
# ============================================================

def _fin_params(code: str, market: str, period: str, limit: int) -> dict:
    return {"thscode": thscode(code, market), "period": period, "limit": int(limit)}


def _fin_items(path: str, code: str, market: str, period: str, limit: int) -> list[dict]:
    """三张报表共用：拉最近 N 期序列（最新在前），附加可读 report_date/period_end 字段。"""
    data = _get(path, _fin_params(code, market, period, limit))
    if not data:
        return []
    items = data.get("item") or []
    for it in items:
        it["report_date"] = _fmt_date(it.get("report_date_ms"))
        it["period_end"] = _fmt_date(it.get("period_end_ms"))
    return items


def fetch_income_statements(code: str, market: str = "", period: str = "annual", limit: int = 4) -> list[dict]:
    """利润表多期序列（最新在前）。period: annual/quarterly；limit: 1–20。"""
    return _fin_items("/api/a-share/financials/income-statements", code, market, period, limit)


def fetch_balance_sheets(code: str, market: str = "", period: str = "annual", limit: int = 4) -> list[dict]:
    """资产负债表多期序列（最新在前）。"""
    return _fin_items("/api/a-share/financials/balance-sheets", code, market, period, limit)


def fetch_cash_flow_statements(code: str, market: str = "", period: str = "annual", limit: int = 4) -> list[dict]:
    """现金流量表多期序列（最新在前）。"""
    return _fin_items("/api/a-share/financials/cash-flow-statements", code, market, period, limit)


def _latest_report(code: str, market: str = "") -> str:
    """推导最新报告期 YYYY-N（用最近一期财报的期末月份映射季度）。"""
    items = fetch_income_statements(code, market, period="quarterly", limit=1)
    if not items:
        return ""
    end_ms = items[0].get("period_end_ms")
    if not end_ms:
        return ""
    dt = datetime.fromtimestamp(int(end_ms) / 1000, tz=_SH_TZ)
    n = ((dt.month - 1) // 3) + 1  # 3月→1 6月→2 9月→3 12月→4
    return f"{dt.year}-{n}"


def fetch_financial_indicators(code: str, market: str = "", report: str = "") -> dict[str, dict]:
    """单期财务指标（成长/盈利/偿债/运营/现金流五类），返回 {ability: {index_id: value}}。

    report: YYYY-N（如 2025-4 年报）；空则自动推导最新报告期。
    value 为字符串（含百分号/单位），缺失为 null；调用方按需解析。
    """
    if not report:
        report = _latest_report(code, market)
        if not report:
            return {}
    data = _get("/api/a-share/financials/indicators", {"thscode": thscode(code, market), "report": report})
    if not data:
        return {}
    out: dict[str, dict] = {}
    for ab in data.get("abilities") or []:
        name = str(ab.get("ability") or "")
        inds = {
            str(it.get("index_id") or ""): it.get("value")
            for it in (ab.get("indicators") or [])
            if isinstance(it, dict)
        }
        if name:
            out[name] = inds
    return out


# ============================================================
# 指数 / 板块
# ============================================================

def fetch_ths_index_list(tag: str = "cn_concept") -> list[dict]:
    """同花顺指数目录（cn_concept/region/tszs/industry），返回 [{thscode, name}]。"""
    data = _get("/api/a-share-index/catalog/ths-index-list", {"tag": tag})
    return list(data.get("item") or []) if data else []


def fetch_ths_constituents(index_thscode: str) -> list[dict]:
    """单个板块/标准指数的当前成分股，返回 [{thscode, ticker, name}]。

    index_thscode 需带后缀：886042.TI（同花顺板块）或 000300.SH（标准指数）。
    """
    data = _get("/api/a-share-index/constituents/ths-stock-list", {"thscode": index_thscode})
    return list(data.get("item") or []) if data else []


def fetch_index_snapshot(thscodes: list[str]) -> dict[str, dict]:
    """批量指数/板块行情快照，返回 {thscode: item}。"""
    if not thscodes:
        return {}
    data = _get("/api/a-share-index/prices/snapshot", {"thscodes": ",".join(thscodes)})
    out: dict[str, dict] = {}
    if data:
        for it in data.get("item") or []:
            ts = it.get("thscode") or it.get("ticker")
            if ts:
                out[str(ts)] = it
    return out


def fetch_index_kline(index_thscode: str, days: int = 250) -> list[dict]:
    """单只指数/板块历史日K（升序），返回 [{date, open, high, low, close, volume}]。

    指数无复权概念；index_thscode 需带后缀（.TI/.SH/.SZ）。
    """
    start = datetime.now(_SH_TZ) - timedelta(days=int(days) * 2 + 10)
    end = datetime.now(_SH_TZ)
    data = _get(
        "/api/a-share-index/prices/historical",
        {
            "thscode": index_thscode,
            "interval": "1d",
            "start": int(start.timestamp() * 1000),
            "end": int(end.timestamp() * 1000),
        },
    )
    if not data:
        return []
    items = sorted((data.get("item") or []), key=lambda x: x.get("date_ms", 0))
    out = [
        {
            "date": _fmt_date(it.get("date_ms")),
            "open": it.get("open_price"),
            "high": it.get("high_price"),
            "low": it.get("low_price"),
            "close": it.get("close_price"),
            "volume": it.get("volume"),
        }
        for it in items
    ]
    return out[-int(days):]


_ROMAN_TAIL = re.compile(r"(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+|II|III|IV|V|VI)$")


def _industry_base_name(name: str) -> str:
    """去掉申万行业名末尾的罗马数字等级后缀（白酒Ⅱ→白酒、保险Ⅱ→保险）。"""
    return _ROMAN_TAIL.sub("", str(name or "").strip()).strip()


def industry_index_catalog() -> dict[str, str]:
    """同花顺行业指数目录 {行业名: thscode}（约 320 个申万行业节点，随取随用）。"""
    out: dict[str, str] = {}
    for it in fetch_ths_index_list("industry"):
        name = str(it.get("name") or "").strip()
        code = str(it.get("thscode") or "").strip()
        if name and code:
            out[name] = code
    return out


def match_industry_index(industry_name: str) -> dict | None:
    """个股所属行业名（东财 f100，申万口径）→ 同花顺行业指数。

    匹配顺序：去罗马后缀精确 → 原始精确 → 双向包含（取指数名最短的最具体节点）。
    返回 {"thscode": ..., "index_name": ...}；无匹配返回 None。
    """
    name = str(industry_name or "").strip()
    if not name:
        return None
    catalog = industry_index_catalog()
    if not catalog:
        return None
    base = _industry_base_name(name)
    if base in catalog:
        return {"thscode": catalog[base], "index_name": base}
    if name in catalog:
        return {"thscode": catalog[name], "index_name": name}
    cands = [n for n in catalog if base in n or n in base]
    if cands:
        cands.sort(key=len)
        n = cands[0]
        return {"thscode": catalog[n], "index_name": n}
    return None


# ============================================================
# 特色数据（连板梯队 / 异动 / 飙升 / 热股）
# ============================================================

def fetch_limit_up_ladder() -> dict:
    """近 30 交易日连板梯队矩阵，返回原始 data（含 window/item）。"""
    return _get("/api/a-share/special-data/limit-up-ladder") or {}


def fetch_anomaly_list(tag_codes: str = "") -> list[dict]:
    """当日全市场个股异动原因。tag_codes: LIMIT_UP/LIMIT_DOWN/... 逗号分隔，空=全量。"""
    params: dict = {}
    if tag_codes:
        params["tag_codes"] = tag_codes
    data = _get("/api/a-share/special-data/anomaly-analysis-list", params)
    return list(data.get("item") or []) if data else []


def fetch_anomaly_stock(thscodes: list[str]) -> list[dict]:
    """按代码批量查询当日个股异动原因（1–50 只）。

    接受 6 位裸代码或带后缀的 thscode（002163 或 002163.SZ 均可），
    内部统一去后缀后重新拼 thscode，避免二次加后缀成 002163.SZ.SZ。
    """
    if not thscodes:
        return []
    codes = [thscode(str(c).split(".", 1)[0].strip()) for c in thscodes if str(c).split(".", 1)[0].strip()]
    if not codes:
        return []
    data = _get("/api/a-share/special-data/anomaly-analysis-stock", {"thscodes": ",".join(codes)})
    return list(data.get("item") or []) if data else []


def fetch_skyrocket_list(period: str = "day") -> list[dict]:
    """A 股飙升榜。period: day/hour。"""
    data = _get("/api/a-share/special-data/skyrocket-list", {"period": period})
    return list(data.get("item") or []) if data else []


def fetch_hot_stock_list(period: str = "day") -> list[dict]:
    """当前热股榜。period: day/hour。"""
    data = _get("/api/a-share/special-data/hot-stock-list", {"period": period})
    return list(data.get("item") or []) if data else []


def fetch_hot_stock_list_history(date: str) -> list[dict]:
    """指定日期历史热股排名。date: YYYY-MM-DD（最近一年窗口内）。"""
    data = _get("/api/a-share/special-data/hot-stock-list-history", {"date": date})
    return list(data.get("item") or []) if data else []


def fetch_hot_stock_rank_trend(code: str, market: str = "", start_date: str = "", end_date: str = "") -> list[dict]:
    """单只股票在日期区间内热榜排名走势。start/end: YYYY-MM-DD。"""
    params: dict = {"thscode": thscode(code, market)}
    if start_date:
        params["start_date"] = start_date
    if end_date:
        params["end_date"] = end_date
    data = _get("/api/a-share/special-data/hot-stock-rank-trend", params)
    return list(data.get("item") or []) if data else []


# ============================================================
# 集合竞价
# ============================================================

def fetch_auction_snapshot(thscodes: list[str], stage: str = "final") -> list[dict]:
    """A 股集合竞价快照（1–100 只）。stage: live/final。"""
    if not thscodes:
        return []
    codes = [thscode(c) for c in thscodes]
    data = _get("/api/a-share/auction/snapshot", {"thscodes": ",".join(codes), "stage": stage})
    return list(data.get("item") or []) if data else []


def fetch_auction_snapshot_meta(thscodes: list[str], stage: str = "final") -> dict:
    """竞价快照原始 data（含 data_status/auction_phase/timestamp + item），供判断数据是否就绪。"""
    if not thscodes:
        return {}
    codes = [thscode(c) for c in thscodes]
    data = _get("/api/a-share/auction/snapshot", {"thscodes": ",".join(codes), "stage": stage})
    return data or {}


def fetch_auction_benchmark(date: str = "") -> list[dict]:
    """集合竞价短线强弱基准（短线风向标）。date: YYYY-MM-DD，空=上海时区当日。"""
    params: dict = {}
    if date:
        params["date"] = date
    data = _get("/api/a-share/auction/short-term-benchmark", params)
    return list(data.get("item") or []) if data else []


# ============================================================
# 公募基金（场内 ETF/LOF + 场外开放式基金）
# ============================================================

def _fund_thscode(code: str, market: str = "") -> str:
    """基金代码 → thscode：场内(51/56/58/15/16/18)走交易所后缀，场外走 .OF。"""
    c = str(code).strip()
    if _is_etf_code(c):
        return thscode(c, market)
    return f"{c}.OF"


def fetch_fund_profile(code: str, market: str = "") -> list[dict]:
    """基金基本资料（含 manager_info/rate_info/trade_rule），返回 item 列表。"""
    data = _get("/api/fund/profile/detail", {"thscode": _fund_thscode(code, market)})
    return list(data.get("item") or []) if data else []


def fetch_fund_nav(code: str, market: str = "", rng: str = "year", nav_type: str = "unit,adj") -> list[dict]:
    """基金净值序列。rng: week/month/tmonth/hyear/year/twoyear/tyear/fyear，空=最新点。"""
    params: dict = {"thscode": _fund_thscode(code, market)}
    if rng:
        params["range"] = rng
    params["nav_type"] = nav_type
    data = _get("/api/fund/performance/nav", params)
    return list(data.get("item") or []) if data else []


def fetch_fund_returns(code: str, market: str = "") -> list[dict]:
    """基金区间收益（近月/季/半年/年/三年/五年/今年/成立以来 + 同类平均/名次）。"""
    data = _get("/api/fund/performance/returns", {"thscode": _fund_thscode(code, market)})
    return list(data.get("item") or []) if data else []


def fetch_fund_drawdowns(code: str, market: str = "") -> list[dict]:
    """基金固定区间最大回撤。"""
    data = _get("/api/fund/performance/drawdowns", {"thscode": _fund_thscode(code, market)})
    return list(data.get("item") or []) if data else []


# ============================================================
# 基金批量（净值快照 / 区间收益 / 最大回撤，单批 ≤20 只）
# ============================================================

_FUND_BATCH_MAX = 20


def _fund_ths_batch(codes: list[str]) -> str:
    """6 位基金代码列表 → 逗号分隔完整代码（.SH/.SZ/.OF）。"""
    return ",".join(_fund_thscode(str(c).strip()) for c in codes if str(c).strip())


def fetch_fund_nav_snapshot(codes: list[str]) -> list[dict]:
    """批量基金最新净值快照（1–20 只），返回 item 列表。

    字段：thscode / unit_nav / adj_nav + nav_date / chg_pct / chg_pct_date
    （后三项为 2026-12-23 新增，缺失时省略；nav_date/chg_pct_date 为毫秒时间戳）。
    """
    ths = _fund_ths_batch(codes)
    if not ths:
        return []
    data = _get("/api/fund/performance/nav-snapshot", {"thscodes": ths})
    return list(data.get("item") or []) if data else []


def fetch_fund_nav_volatility(codes: list[str]) -> list[dict]:
    """批量基金净值波动 RSI（1–20 只），返回 item 列表 [{thscode, rsi}]。

    注意 rsi 为上游原值 0–1 比例（四位小数），与历史业绩指标 rsi_pct 百分数口径差 100 倍。
    """
    ths = _fund_ths_batch(codes)
    if not ths:
        return []
    data = _get("/api/fund/performance/nav-volatility", {"thscodes": ths})
    return list(data.get("item") or []) if data else []


def fetch_fund_returns_batch(codes: list[str]) -> list[dict]:
    """批量基金区间收益（1–20 只），返回 item 列表（含 thscode + 区间收益/同类平均/名次）。"""
    ths = _fund_ths_batch(codes)
    if not ths:
        return []
    data = _get("/api/fund/performance/returns", {"thscodes": ths})
    return list(data.get("item") or []) if data else []


def fetch_fund_drawdowns_batch(codes: list[str]) -> list[dict]:
    """批量基金最大回撤（1–20 只），返回 item 列表。"""
    ths = _fund_ths_batch(codes)
    if not ths:
        return []
    data = _get("/api/fund/performance/drawdowns", {"thscodes": ths})
    return list(data.get("item") or []) if data else []


def fetch_fund_holdings(code: str, market: str = "") -> dict:
    """基金定期披露重仓股 + 汇总字段（股/债/基金占比、换手率、集中度），返回原始 data。"""
    return _get("/api/fund/portfolio/holdings", {"thscode": _fund_thscode(code, market)}) or {}


def fetch_fund_holders(code: str, market: str = "", merge_scope: str = "all") -> list[dict]:
    """基金持有人结构。merge_scope: all/merged/separate。"""
    data = _get("/api/fund/holders/detail", {"thscode": _fund_thscode(code, market), "merge_scope": merge_scope})
    return list(data.get("item") or []) if data else []


def fetch_fund_holders_top(code: str, market: str = "", limit: int = 10) -> list[dict]:
    """基金前十大持有人。"""
    data = _get("/api/fund/holders/top", {"thscode": _fund_thscode(code, market), "limit": min(int(limit), 10)})
    return list(data.get("item") or []) if data else []


def fetch_fund_industry_allocation(code: str, market: str = "") -> list[dict]:
    """基金行业配置。"""
    data = _get("/api/fund/portfolio/industry-allocation", {"thscode": _fund_thscode(code, market)})
    return list(data.get("item") or []) if data else []


def fetch_fund_dividends(code: str, market: str = "") -> dict:
    """基金分红记录 + 汇总，返回原始 data。"""
    return _get("/api/fund/corporate-actions/dividends", {"thscode": _fund_thscode(code, market)}) or {}


def fetch_fund_diagnostics(code: str, market: str = "") -> list[dict]:
    """基金诊断详情（维度/概率/区间/韧性）。"""
    data = _get("/api/fund/diagnostics/detail", {"thscode": _fund_thscode(code, market)})
    return list(data.get("item") or []) if data else []


def fetch_fund_manager_detail(manager_id: str) -> list[dict]:
    """基金经理详情与雷达对比。manager_id 来自 fetch_fund_profile 的 manager_info[].manager_id。"""
    data = _get("/api/fund/managers/detail", {"manager_id": manager_id})
    return list(data.get("item") or []) if data else []


def fetch_fund_manager_performance(manager_id: str, rng: str = "year") -> list[dict]:
    """基金经理业绩。rng: month/tmonth/year/nowyear/now。"""
    data = _get("/api/fund/managers/performance", {"manager_id": manager_id, "range": rng})
    return list(data.get("item") or []) if data else []


def fetch_fund_manager_style(manager_id: str) -> list[dict]:
    """基金经理投资风格。"""
    data = _get("/api/fund/managers/investment-style", {"manager_id": manager_id})
    return list(data.get("item") or []) if data else []


def fetch_fund_company(company_id: str) -> list[dict]:
    """基金公司详情。company_id 来自 fetch_fund_profile 的 company_id。"""
    data = _get("/api/fund/companies/detail", {"company_id": company_id})
    return list(data.get("item") or []) if data else []


# ============================================================
# 公募基金在线回测 / 通用指标 / QDII 额度
# ============================================================

def _json_param(v) -> Optional[str]:
    """对象/数组序列化为 JSON 字符串；字符串原样返回；None 返回 None。"""
    if v is None:
        return None
    return v if isinstance(v, str) else json.dumps(v)


def fetch_fund_backtest_indicators() -> list[dict]:
    """基金在线回测可用指标目录（indicator_code/indicator_name/support_operation 等）。"""
    data = _get("/api/fund/backtest/indicators")
    return data if isinstance(data, list) else []


def fetch_fund_backtest(code: str, market: str = "", buy_conditions=None, sell_conditions=None,
                        buy_frequency_type: str = "", max_buy_times=None, per_buy_amount=None) -> dict:
    """基金在线回测，返回原始 data（start_date/end_date/metrics/trades/curve_points）。

    buy_conditions/sell_conditions 为 dict/list（自动序列化）或已序列化的 JSON 字符串；
    指标编码与操作符以 fetch_fund_backtest_indicators 返回为准。
    """
    params: dict = {"thscode": _fund_thscode(code, market)}
    if buy_conditions is not None:
        params["buy_conditions"] = _json_param(buy_conditions)
    if sell_conditions is not None:
        params["sell_conditions"] = _json_param(sell_conditions)
    if buy_frequency_type:
        params["buy_frequency_type"] = buy_frequency_type
    if max_buy_times is not None:
        params["max_buy_times"] = max_buy_times
    if per_buy_amount is not None:
        params["per_buy_amount"] = per_buy_amount
    return _get("/api/fund/backtest/result", params) or {}


def fetch_fund_indicators_line(indexes, time_range) -> dict:
    """基金画线指标。indexes 为指标分组数组（每项含 thscodes 与 index_info），
    time_range 为时间范围对象（含 time_type 与可选 start/end/offset）；均可传对象自动序列化。
    返回原始 data（time_range/indexes/data 三段）。"""
    return _get("/api/fund/indicators/line",
                {"indexes": _json_param(indexes), "time_range": _json_param(time_range)}) or {}


def fetch_fund_indicators_table(code_selectors=None, indexes=None, page_info=None, sort=None) -> dict:
    """基金表格指标。各参数均为 JSON 对象/数组（可传对象自动序列化，省略不注入默认值）。"""
    params: dict = {}
    if code_selectors is not None:
        params["code_selectors"] = _json_param(code_selectors)
    if indexes is not None:
        params["indexes"] = _json_param(indexes)
    if page_info is not None:
        params["page_info"] = _json_param(page_info)
    if sort is not None:
        params["sort"] = _json_param(sort)
    return _get("/api/fund/indicators/table", params) or {}


def fetch_fund_quota_summary(tab) -> list[dict]:
    """QDII 额度汇总。tab 为分类数组（可传 list 自动序列化，如 ["nazhi100"]）。"""
    data = _get("/api/fund/quota/summary", {"tab": _json_param(tab)})
    return data if isinstance(data, list) else []


def fetch_fund_quota_list(tab, buy: Optional[bool] = None) -> list[dict]:
    """QDII 额度列表。tab 为分类数组；buy 可选可购状态过滤（省略不注入默认值）。"""
    params: dict = {"tab": _json_param(tab)}
    if buy is not None:
        params["buy"] = buy
    data = _get("/api/fund/quota/list", params)
    return data if isinstance(data, list) else []


# ============================================================
# 期货（商品价格作为 A 股行业的领先信号）
# ============================================================

def fetch_futures_daily(thscode_: str, days: int = 60) -> list[dict]:
    """主力连续合约日线（近约 100 交易日，取最近 days 根）。

    返回 [{date, close}]（date=YYYY-MM-DD，升序）。thscode 需带交易所后缀（如 SCZL.INE）。
    """
    data = _get("/api/futures/prices/daily", {"thscode": thscode_})
    items = list(data.get("item") or []) if data else []
    out: list[dict] = []
    for it in items:
        close = it.get("close_price")
        if close is None:
            continue
        out.append({"date": _fmt_date(it.get("timestamp")), "close": float(close)})
    return out[-days:] if days > 0 else out


def fetch_futures_variety_positions(date: str) -> list[dict]:
    """期货品种日持仓（全品种）。date: YYYY-MM-DD。

    返回 item 列表，字段: variety_code/variety_name/volume/volume_change/
    long_position/short_position/net_position 及各自 change、twenty_day_avg_price 等。
    """
    data = _get("/api/futures/positions/variety-daily", {"date": date})
    return list(data.get("item") or []) if data else []


def fetch_futures_company_variety_positions(date: str, varieties: str) -> list[dict]:
    """期货公司品种日持仓。varieties: 1~5 个大写品种代码逗号分隔（如 CU,AU）。"""
    data = _get("/api/futures/positions/company-variety-daily", {"date": date, "varieties": varieties})
    return list(data.get("item") or []) if data else []


def fetch_futures_contract_positions(thscode_: str, variety: str, date: str) -> dict:
    """期货公司合约日持仓，返回原始 data（含 position_item/average_item 两个独立序列）。"""
    return _get("/api/futures/positions/contract-daily",
                {"thscode": thscode_, "variety": variety, "date": date}) or {}


def fetch_futures_contract_position_history(thscode_: str, variety: str, company: str, start_date: str) -> dict:
    """期货公司合约历史持仓（start_date 至调用日，一年内），返回原始 data。"""
    return _get("/api/futures/positions/contract-historical",
                {"thscode": thscode_, "variety": variety, "company": company, "start_date": start_date}) or {}


def fetch_futures_position_companies() -> list[dict]:
    """期货公司列表，返回 [{company_id, company_name}]。"""
    data = _get("/api/futures/positions/company-list")
    return list(data.get("item") or []) if data else []


def fetch_futures_warehouse_receipts(thscode_: str, start_date: str, end_date: str) -> list[dict]:
    """期货历史仓单，返回 [{date, amount, amount_change, equivalent_lots}]。"""
    data = _get("/api/futures/warehouse-receipts/historical",
                {"thscode": thscode_, "start_date": start_date, "end_date": end_date})
    return list(data.get("item") or []) if data else []


def fetch_futures_latest_basis() -> list[dict]:
    """期货主连最新基差（全品种），返回 item 列表（含 close_basis/settle_basis/spot_price 等）。"""
    data = _get("/api/futures/basis/main-continuous-latest")
    return list(data.get("item") or []) if data else []


def fetch_futures_basis_history(thscode_: str, spot_indicator_id: str = "") -> list[dict]:
    """指定合约历史基差。spot_indicator_id 可选现货指标 ID，空则上游默认口径。"""
    params: dict = {"thscode": thscode_}
    if spot_indicator_id:
        params["spot_indicator_id"] = spot_indicator_id
    data = _get("/api/futures/basis/historical", params)
    return list(data.get("item") or []) if data else []


def fetch_futures_commodity_indexes() -> list[dict]:
    """商品指数合约列表，返回 [{thscode, ticker, name, list_date, end_date}]。"""
    data = _get("/api/futures/contracts/commodity-index-list")
    return list(data.get("item") or []) if data else []


# ============================================================
# 涨停统计 / 单股龙虎榜机构 / 营业部
# ============================================================

def _fetch_has_next_pages(path: str, params: Optional[dict] = None, size: int = 30,
                          max_pages: int = 1) -> list[dict]:
    """按 pagination.has_next 翻页的接口（size 有上限的端点）拉取 item 列表。

    与 _fetch_all_pages（用 pagination.pages）不同，这批新端点返回 has_next + size 上限，
    且部分 total 可达数千（营业部历史），默认只拉首页（max_pages=1）足够。
    """
    items: list[dict] = []
    page = 1
    while True:
        p = dict(params or {})
        p["page"] = page
        p["size"] = size
        data = _get(path, p)
        if not data:
            break
        items.extend(data.get("item") or [])
        pag = data.get("pagination") or {}
        if not pag.get("has_next") or page >= max_pages:
            break
        page += 1
    return items


def fetch_limit_up_statistics(date: str = "") -> dict:
    """涨停强度与晋级统计，返回原始 data。

    data 含 seal_rate（封板率，小数）、open_stock_count（打开家数）、
    limit_up_stock_count / touched_limit_up_stock_count（封板/触板家数）、
    page_boards[]（one/two/three/four/five_plus 档位家数 + promotion_rate 晋级率）、
    exact_boards[]（精确 N 板家数，N≥2）。
    """
    params: dict = {}
    if date:
        params["date"] = date
    return _get("/api/a-share/special-data/limit-up-statistics", params) or {}


def fetch_dragon_tiger_stock_institution(code: str, market: str = "", date: str = "",
                                         range_days: Optional[int] = None) -> dict:
    """单股龙虎榜机构交易详情（1日/3日区间），返回原始 data。

    data.item[] 含 org_buy/sell/net_value（机构买卖净额）、org_buy/sell_num（机构数）、
    org_net_rate（机构净买比例）、buy/sell_departments[]（席位 ID+名称）。
    range_days: 1 或 3；省略返回两类实际记录。
    """
    params: dict = {"thscode": thscode(code, market)}
    if date:
        params["date"] = date
    if range_days is not None:
        params["range_days"] = int(range_days)
    return _get("/api/a-share/special-data/dragon-tiger-stock-institution", params) or {}


def fetch_dragon_tiger_department_classic_record(department_id: str) -> dict:
    """营业部经典战绩，返回原始 data（department_name/classic_record，可能 null）。"""
    return _get("/api/a-share/special-data/dragon-tiger-department-classic-record",
                {"department_id": department_id}) or {}


def fetch_dragon_tiger_department_history(department_id: str, size: int = 30,
                                          min_net_buy_amount: Optional[int] = None,
                                          sort_field: str = "trade_date", sort_dir: str = "desc",
                                          max_pages: int = 1) -> list[dict]:
    """营业部历史上榜记录（分页），返回 item 列表（默认首页）。

    item[] 含 thscode/name/trade_date/change_ratio/net_buy_amount/rank_type。
    min_net_buy_amount 档位：5000000/30000000/50000000/100000000。
    """
    params: dict = {"department_id": department_id, "sort_field": sort_field, "sort_dir": sort_dir}
    if min_net_buy_amount is not None:
        params["min_net_buy_amount"] = int(min_net_buy_amount)
    return _fetch_has_next_pages("/api/a-share/special-data/dragon-tiger-department-history",
                                 params, size=max(1, min(int(size), 30)), max_pages=max_pages)


# ============================================================
# 新股 / 打新（A 股 + 港股）
# ============================================================

def fetch_ipo_calendar(market: str = "sh_sz", status: str = "subscribable") -> list[dict]:
    """A 股新股发行日历。market: sh_sz/bj；status: upcoming/subscribable/awaiting_listing。

    item[] 含 thscode/ticker/name/subscription_code/subscription_date/listing_date/issue_price。
    发行市盈率等破发判断字段此端点不提供，破发分析仍以 akshare stock_ipo_ths 为主。
    """
    data = _get("/api/a-share/ipo/calendar-list", {"market": market, "status": status})
    return list(data.get("item") or []) if data else []


def fetch_hk_ipo_application_list(page: int = 1, size: int = 50) -> dict:
    """港股新股递表记录，返回原始 data（item[] + pagination.has_next）。"""
    return _get("/api/hk-share/ipo/application-list",
                {"page": page, "size": max(1, min(int(size), 50))}) or {}


def fetch_hk_ipo_calendar_list(status: str = "subscribable") -> list[dict]:
    """港股认购/待上市日历。status: subscribable/awaiting_listing。

    item[] 含 issue_code/thscode/name/listing_date/issue_price/currency/
    subscription_end_date/entry_fee/issue_price_text（招股价区间文本）。
    """
    data = _get("/api/hk-share/ipo/calendar-list", {"status": status})
    return list(data.get("item") or []) if data else []


def fetch_hk_ipo_issue_detail(issue_code: str) -> dict:
    """港股新股发行详情，返回原始 data（issue_price_range/lot_size/entry_fee，均 HKD）。"""
    return _get("/api/hk-share/ipo/issue-detail", {"issue_code": issue_code}) or {}


# ============================================================
# 集合竞价机会 / 严重异动
# ============================================================

def fetch_auction_opportunity_dates() -> dict:
    """集合竞价机会可选交易日，返回原始 data（dates[]/latest_date）。"""
    return _get("/api/a-share/special-data/auction-opportunity-dates") or {}


def fetch_auction_stock_opportunities(date: str = "", warn_types: str = "", market: str = "a_share",
                                      exclude_st: bool = False, thscodes: str = "",
                                      sort_by: str = "warn_time", sort_order: str = "desc",
                                      size: int = 20, max_pages: int = 5) -> list[dict]:
    """集合竞价个股机会筛选（分页），返回 item 列表。

    item[] 含 thscode/ticker/name/warn_type/warn_name（如"涨停试盘"）/bid_price/
    bid_change_ratio/bid_amount/previous_amount/explain/grade/related_block。
    warn_types: 逗号分隔机会码（68710~68727）；date 须属于可用日期集合。
    """
    params: dict = {"market": market, "sort_by": sort_by, "sort_order": sort_order}
    if date:
        params["date"] = date
    if warn_types:
        params["warn_types"] = warn_types
    if exclude_st:
        params["exclude_st"] = "true"
    if thscodes:
        params["thscodes"] = thscodes
    return _fetch_has_next_pages("/api/a-share/special-data/auction-stock-opportunities",
                                 params, size=max(1, min(int(size), 20)), max_pages=max_pages)


def fetch_abnormal_monitor_list(state: str = "current", size: int = 30, max_pages: int = 1) -> list[dict]:
    """异动监控列表（严重异动/重点监控）。state: current/history。

    item[] 含 thscode/name/start_date_ms/end_date_ms/monitor_type/monitor_label
    （monitor_type 1/2=严重异动，其它=重点监控）。
    """
    return _fetch_has_next_pages("/api/a-share/special-data/abnormal-monitor-list",
                                 {"state": state}, size=max(1, min(int(size), 30)), max_pages=max_pages)


# ============================================================
# 资讯（快讯 / 公告解读 / 个股分时新闻 / 热门专题 / 异动解读）
# ============================================================

def fetch_news_article_detail(client_type: str, encoded_seq: str) -> dict:
    """资讯详情（正文 HTML）。client_type: WEB/WEB_ENCRYPTED/PC/PC_LIST。"""
    return _get("/api/news/article/detail",
                {"client_type": client_type, "encoded_seq": encoded_seq}) or {}


def fetch_news_notice_list(code: str, market: str = "", limit: int = 20,
                           classify: str = "all", max_pages: int = 1,
                           since_days: Optional[int] = None) -> list[dict]:
    """个股公告列表（分页），返回 items 列表（seq/title/date/type/pc_url）。

    每项 seq 可直接传给 fetch_news_notice_detail。首屏 ctime 传 "0"，
    后续原样回传 next_ctime；items 为空数组表示没有更多。
    since_days 给定时只保留最近 N 天（按公告 date），并在越过窗口后停止翻页。
    """
    params: dict = {"thscode": thscode(code, market), "classify": classify or "all",
                    "limit": max(1, min(int(limit), 100)), "ctime": "0"}
    cutoff = ""
    if since_days and int(since_days) > 0:
        cutoff = (datetime.now(_SH_TZ) - timedelta(days=int(since_days))).strftime("%Y-%m-%d")
    items: list[dict] = []
    for _ in range(max(1, int(max_pages))):
        data = _get("/api/news/notice/list", params)
        batch = list(data.get("items") or []) if data else []
        stop = False
        for it in batch:
            d = str(it.get("date") or "").strip()
            if cutoff and d and d < cutoff:
                stop = True
                continue
            items.append(it)
        nxt = data.get("next_ctime") if data else None
        # 已翻到窗口外，或没有更多，停止
        if stop or not batch or not nxt:
            break
        params["ctime"] = nxt
    return items


def fetch_news_notice_detail(seq: str) -> dict:
    """公告详情与结构化解读，返回原始 data（summary/monthly_report_interpretation）。"""
    return _get("/api/news/notice/detail", {"seq": seq}) or {}


def format_recent_notices(items, days: int = 7, skip_markets=("HK",)) -> str:
    """把一批标的的近期同花顺官方公告渲染成 Markdown 段（供报告/诊股复用）。

    items: 含 code/name/market 属性的对象或 dict（Holding/WatchItem 等）。
    仅普通 A 股（is_a_share_stock）查询；无 key 或全部无公告时返回空串。
    """
    from app.helpers import is_a_share_stock

    lines: list[str] = []
    for it in items:
        code = str(getattr(it, "code", "") if not isinstance(it, dict) else it.get("code", "")).strip()
        name = str(getattr(it, "name", "") if not isinstance(it, dict) else it.get("name", "")).strip()
        market = str(getattr(it, "market", "") if not isinstance(it, dict) else it.get("market", "")).strip()
        if not code or market in skip_markets or not is_a_share_stock(code, market):
            continue
        rows = fetch_news_notice_list(code, market=market, limit=10, max_pages=2, since_days=days)
        if not rows:
            continue
        lines.append(f"### {name}({code})")
        for r in rows[:5]:
            d = str(r.get("date") or "")[:10]
            ttl = str(r.get("title") or "").strip()
            lines.append(f"- ({d}) {ttl}")
        lines.append("")
    return "\n".join(lines).strip()


def fetch_news_topic_hot_list(cursor: str = "", limit: int = 10,
                              important_only: bool = False) -> dict:
    """热门深度专题（cursor 分页），返回原始 data（items[]/next_cursor/has_more）。"""
    params: dict = {"limit": max(1, min(int(limit), 10))}
    if cursor:
        params["cursor"] = cursor
    if important_only:
        params["important_only"] = "true"
    return _get("/api/news/topic/hot-list", params) or {}


def fetch_news_anomaly_analysis(begin_date: str, end_date: str, code: str = "", market: str = "") -> dict:
    """日期范围异动解读，返回原始 data（items[]/was_truncated）。code 省略=全量。"""
    params: dict = {"begin_date": begin_date, "end_date": end_date}
    if code:
        params["thscode"] = thscode(code, market)
    return _get("/api/news/anomaly/analysis", params) or {}


def fetch_news_stock_timeline(code: str, market: str = "", size: int = 20) -> list[dict]:
    """个股分时新闻（首页），返回 items 列表（id/type/title/author/source/summary/publish_time_ms）。"""
    params: dict = {"thscode": thscode(code, market), "offset": "first"}
    if size:
        params["size"] = max(1, min(int(size), 100))
    data = _get("/api/news/stock/timeline-list", params)
    return list(data.get("items") or []) if data else []


def fetch_news_flash_list(tag_id: int, seq: str = "0") -> list[dict]:
    """快讯列表（首页 seq 传 "0"），返回 items 列表（title/summary/tags/create_time_ms 等）。"""
    data = _get("/api/news/flash/list", {"tag_id": int(tag_id), "seq": seq})
    return list(data.get("items") or []) if data else []


def fetch_news_flash_refresh(tag_id: int, seq: str, create_time_ms: int) -> list[dict]:
    """快讯刷新（传入已知最新 seq + create_time_ms），返回 items 列表。"""
    data = _get("/api/news/flash/refresh",
                {"tag_id": int(tag_id), "seq": seq, "create_time_ms": int(create_time_ms)})
    return list(data.get("items") or []) if data else []
