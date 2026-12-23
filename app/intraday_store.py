"""
日内资金流时序落库（duckdb）

盯盘时 BackgroundDataCache 按「当日粘性主源」（app.flow_source_router）刷新资金流：
- 东财可用时拉**当日 1 分钟全量序列**，用 write_series 按分钟去重写入（一次成功即补齐全天）；
- 东财连续失败降级后改用新浪实时五档，用 write_snapshot 追加单点（source=sina_rt）；
- 盘后/按需回补可用腾讯分笔重算写整段分钟序列（source=tencent_tick）。
所有来源共用同一张表、按 source 分行落库；读取端用 pick_day_source 只取单一来源避免混口径。
每天清理一次过期数据。

依赖 duckdb（仅 miniconda python3.13 有），系统 python3 无 duckdb 时静默降级为 no-op。
"""

from __future__ import annotations
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from app.utils import log

_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "fund_flow_intraday.duckdb"
_PRUNE_DAYS = 7

# 多源共存时的来源优先级（去重分钟数并列时）：东财逐笔 > 妙想(东财口径) > 腾讯分笔重算 > 新浪实时
_SOURCE_PRIORITY = ("eastmoney", "miaoxiang", "tencent_tick", "sina_rt")
# 同属东财逐笔口径的来源家族（可与东财序列合并/对比；tencent_tick / sina_rt 是 3 秒快照法，不可混算）
EASTMONEY_FAMILY = ("eastmoney", "miaoxiang")
# 候选来源的最新时点比全库最新时点落后超过该分钟数 → 视为已停更（盘中封禁/降级后不再更新），改选跟得上最新时点的来源
STALE_GAP_MINUTES = 10


def source_rank(src: Optional[str]) -> int:
    """来源优先级序号（越小越优先；未知来源排最后）。"""
    s = (src or "eastmoney").strip().lower()
    try:
        return _SOURCE_PRIORITY.index(s)
    except ValueError:
        return len(_SOURCE_PRIORITY)


def pick_day_source(code: str, day=None, db_path=None,
                    complete_only: bool = True,
                    preferred_source: Optional[str] = None) -> Optional[str]:
    """选某 code 某日「单一来源」（避免同一天多口径序列混算）。

    规则：
      0. 新鲜度闸门：最新时点落后全库最新时点超过 STALE_GAP_MINUTES 的来源视为已停更
         （盘中东财被封后不再更新），不参与候选，避免拿着开盘几分钟的旧序列冒充当日；
      1. 若给定 preferred_source（当日主源降级后的序列主源，如 tencent_tick）且有完整行
         → 直接用它（粘性主源：当日锁定一个来源，不随分钟数变化翻来翻去）；
      2. 否则按去重分钟数最多 → 最后时间更晚 → 来源优先级（eastmoney > miaoxiang >
         tencent_tick > sina_rt）。
    默认只统计五档完整的行（与 flow_shape.read_series 同口径）。
    无 duckdb / 无数据 / 查询失败返回 None。
    """
    day = day or date.today()
    path = Path(db_path) if db_path else _DB_PATH
    if not path.exists():
        return None
    try:
        import duckdb
        con = duckdb.connect(str(path), read_only=True)
        try:
            cols = {r[0] for r in con.execute("DESCRIBE fund_flow_intraday").fetchall()}
            src_expr = "COALESCE(source, 'eastmoney')" if "source" in cols else "'eastmoney'"
            complete = (" AND large_net IS NOT NULL AND medium_net IS NOT NULL "
                        "AND small_net IS NOT NULL") if complete_only else ""
            rows = con.execute(
                f"SELECT {src_expr} AS src, "
                "COUNT(DISTINCT date_trunc('minute', ts)) AS n, MAX(ts) AS t1 "
                "FROM fund_flow_intraday "
                f"WHERE code = ? AND CAST(ts AS DATE) = ? AND main_net IS NOT NULL{complete} "
                "GROUP BY 1",
                [str(code).strip(), day],
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return None
    if not rows:
        return None

    # 新鲜度闸门：先剔除已停更的来源（最新时点落后全库最新时点超过 STALE_GAP_MINUTES）
    def _ts_val(v):
        if v is None:
            return None
        if hasattr(v, "timestamp"):
            return v.timestamp()
        try:
            return datetime.fromisoformat(str(v)).timestamp()
        except Exception:
            return None

    _ts_list = [t for t in (_ts_val(r[2]) for r in rows) if t is not None]
    _fresh = max(_ts_list) if _ts_list else None
    if _fresh is not None:
        _live_rows = [
            r for r in rows
            if _ts_val(r[2]) is not None
            and (_fresh - _ts_val(r[2])) <= STALE_GAP_MINUTES * 60
        ]
        if _live_rows:
            rows = _live_rows

    if preferred_source:
        pref = str(preferred_source).strip().lower()
        for r in rows:
            if (r[0] or "eastmoney").strip().lower() == pref:
                return r[0]

    def _key(r):
        ts = r[2]
        t_val = ts.timestamp() if hasattr(ts, "timestamp") else 0.0
        return (-int(r[1] or 0), -t_val, source_rank(r[0]))

    return min(rows, key=_key)[0]

_lock = threading.Lock()
_last_prune_day = ""


def _connect():
    import duckdb

    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(_DB_PATH))


def _ensure_schema(con) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fund_flow_intraday (
            code VARCHAR,
            name VARCHAR,
            ts TIMESTAMP,
            main_net DOUBLE,
            super_large_net DOUBLE,
            large_net DOUBLE,
            medium_net DOUBLE,
            small_net DOUBLE,
            source VARCHAR,
            price DOUBLE,
            pre_close DOUBLE,
            change_pct DOUBLE,
            amount DOUBLE,
            turnover_rate DOUBLE,
            volume_ratio DOUBLE,
            main_pct DOUBLE,
            super_large_pct DOUBLE,
            large_pct DOUBLE,
            medium_pct DOUBLE,
            small_pct DOUBLE,
            bid_volume DOUBLE,
            ask_volume DOUBLE,
            bid_ask_ratio DOUBLE,
            bid_ask_diff DOUBLE
        )
        """
    )
    _migrate(con)


# 老库新增列（CREATE TABLE IF NOT EXISTS 不会补列，这里按需 ALTER 补齐）
_COL_TYPES = {
    "price": "DOUBLE",
    "pre_close": "DOUBLE",
    "change_pct": "DOUBLE",
    "amount": "DOUBLE",
    "turnover_rate": "DOUBLE",
    "volume_ratio": "DOUBLE",
    "main_pct": "DOUBLE",
    "super_large_pct": "DOUBLE",
    "large_pct": "DOUBLE",
    "medium_pct": "DOUBLE",
    "small_pct": "DOUBLE",
    "bid_volume": "DOUBLE",
    "ask_volume": "DOUBLE",
    "bid_ask_ratio": "DOUBLE",
    "bid_ask_diff": "DOUBLE",
}


def _migrate(con) -> None:
    """为已存在的旧表补齐缺失列（幂等）。"""
    try:
        existing = {r[0] for r in con.execute("DESCRIBE fund_flow_intraday").fetchall()}
    except Exception:
        return
    for col, typ in _COL_TYPES.items():
        if col not in existing:
            con.execute(f"ALTER TABLE fund_flow_intraday ADD COLUMN {col} {typ}")


def snapshot_from_detail(detail) -> dict:
    """FundFlowDetail → 增量计算用的快照 dict（含各档净流入 + source）。

    与 latest_snapshot() 返回同构，供 __main__ 跨扫描/跨进程统一比较。
    """
    return {
        "main": detail.main_net,
        "super_large": detail.super_large_net,
        "large": detail.large_net,
        "medium": detail.medium_net,
        "small": detail.small_net,
        "source": detail.source,
    }


def latest_snapshot(code: str, source: Optional[str] = None,
                    exclude_main: Optional[float] = None,
                    today_only: bool = False) -> Optional[dict]:
    """读某代码最近一条资金流快照（进程重启首轮扫描的内存兜底）。

    指定 source 时只取同源（东财/妙想口径不一致，不跨源比较）。duckdb 缺失或无记录返回 None。
    exclude_main 给定时，跳过 main_net 与其相等的最新快照（即本次扫描刚由后台
    write_snapshot 写入的自身快照），从而拿到「上一次」真实快照、算出有意义的增量。
    today_only=True 时只取今日快照，避免拿昨日收盘快照算出隔夜伪增量/伪转向。
    """
    try:
        with _lock:
            con = _connect()
            try:
                _ensure_schema(con)
                cols = "main_net, super_large_net, large_net, medium_net, small_net, source"
                limit = 3 if exclude_main is not None else 1
                day_filter = ""
                params: list = []
                if today_only:
                    day_filter = " AND ts >= ?"
                    params.append(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0))
                if source:
                    rows = con.execute(
                        f"SELECT {cols} FROM fund_flow_intraday "
                        "WHERE code = ? AND source = ?" + day_filter + " ORDER BY ts DESC LIMIT ?",
                        [code, source, *params, limit],
                    ).fetchall()
                else:
                    rows = con.execute(
                        f"SELECT {cols} FROM fund_flow_intraday "
                        "WHERE code = ?" + day_filter + " ORDER BY ts DESC LIMIT ?",
                        [code, *params, limit],
                    ).fetchall()
                for r in rows:
                    if exclude_main is not None and r[0] == exclude_main:
                        continue  # 跳过自身快照
                    return {
                        "main": r[0],
                        "super_large": r[1],
                        "large": r[2],
                        "medium": r[3],
                        "small": r[4],
                        "source": r[5],
                    }
                return None
            finally:
                con.close()
    except ImportError:
        return None  # 无 duckdb（系统 python3），静默降级
    except Exception as e:
        log.debug(f"读资金流快照失败: {e}")
        return None


def write_snapshot(code: str, name: str, detail, quote: Optional[dict] = None) -> None:
    """落一条资金流快照。

    detail: FundFlowDetail（五档净流入 + 各档净占比 + 来源）。
    quote:  腾讯行情缓存 dict（现价/昨收/涨跌幅/成交额/量比/换手率/内外盘/委比委差），
            可为 None 或缺失键（对应列为 NULL）。duckdb 缺失时静默跳过。
    """
    if detail is None:
        return
    q = quote or {}
    # 腾讯行情缓存里的成交额字段单位是「万元」，统一换算成「元」落库，与
    # main_net 等金额同口径；否则下游用 净流入/成交额 重算净占比会放大 1e4 倍
    # （曾出现主力占比 -32396% 的离谱值）。
    amount_yuan = q.get("amount")
    if amount_yuan is not None:
        amount_yuan *= 1e4
    try:
        with _lock:
            con = _connect()
            try:
                _ensure_schema(con)
                con.execute(
                    """
                    INSERT INTO fund_flow_intraday
                        (code, name, ts, main_net, super_large_net,
                         large_net, medium_net, small_net, source,
                         price, pre_close, change_pct, amount, turnover_rate, volume_ratio,
                         main_pct, super_large_pct, large_pct, medium_pct, small_pct,
                         bid_volume, ask_volume, bid_ask_ratio, bid_ask_diff)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        code,
                        name,
                        datetime.now(),
                        detail.main_net,
                        detail.super_large_net,
                        detail.large_net,
                        detail.medium_net,
                        detail.small_net,
                        detail.source or "eastmoney",
                        q.get("price"),
                        q.get("pre_close"),
                        q.get("change_pct"),
                        amount_yuan,
                        q.get("turnover_rate"),
                        q.get("volume_ratio"),
                        detail.main_pct,
                        detail.super_large_pct,
                        detail.large_pct,
                        detail.medium_pct,
                        detail.small_pct,
                        q.get("bid_volume"),
                        q.get("ask_volume"),
                        q.get("bid_ask_ratio"),
                        q.get("bid_ask_diff"),
                    ],
                )
            finally:
                con.close()
    except ImportError:
        pass  # 无 duckdb（系统 python3），静默跳过
    except Exception as e:
        log.debug(f"资金流落库失败: {e}")
    _maybe_prune()


_INSERT_SQL = """
INSERT INTO fund_flow_intraday
    (code, name, ts, main_net, super_large_net,
     large_net, medium_net, small_net, source,
     price, pre_close, change_pct, amount, turnover_rate, volume_ratio,
     main_pct, super_large_pct, large_pct, medium_pct, small_pct,
     bid_volume, ask_volume, bid_ask_ratio, bid_ask_diff)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def write_series(code: str, name: str, rows: list[dict],
                 source: str = "eastmoney") -> int:
    """批量写入当日 1 分钟资金流序列（按「分钟」去重），返回新增条数。

    rows: fetch_fund_flow_intraday_series 的返回值（ts/main/small/medium/large/
          super_large + 各档 pct）。重复调用只补缺失分钟，不会重复堆行。
    source 与 write_snapshot 保持同一取值，方便 skill 按源分组/去重。
    """
    if not rows:
        return 0
    try:
        with _lock:
            con = _connect()
            try:
                _ensure_schema(con)
                day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                existing = {
                    r[0].replace(second=0, microsecond=0)
                    for r in con.execute(
                        "SELECT ts FROM fund_flow_intraday WHERE code = ? AND source = ? AND ts >= ?",
                        [code, source, day_start],
                    ).fetchall()
                }
                new_rows = []
                for r in rows:
                    ts = r.get("ts")
                    if not isinstance(ts, datetime):
                        continue
                    key = ts.replace(second=0, microsecond=0)
                    if key in existing:
                        continue
                    existing.add(key)
                    new_rows.append([
                        code, name, ts,
                        r.get("main"), r.get("super_large"),
                        r.get("large"), r.get("medium"), r.get("small"),
                        source,
                        None, None, None, None, None, None,
                        r.get("main_pct"), r.get("super_large_pct"),
                        r.get("large_pct"), r.get("medium_pct"), r.get("small_pct"),
                        None, None, None, None,
                    ])
                if not new_rows:
                    return 0
                con.executemany(_INSERT_SQL, new_rows)
                return len(new_rows)
            finally:
                con.close()
    except ImportError:
        return 0  # 无 duckdb（系统 python3），静默降级
    except Exception as e:
        log.debug(f"资金流序列落库失败: {e}")
        return 0


def prune_old(days: int = _PRUNE_DAYS) -> int:
    """删除 N 天前的过期数据，返回删除条数。duckdb 缺失时返回 0。"""
    try:
        with _lock:
            con = _connect()
            try:
                _ensure_schema(con)
                cutoff = datetime.now() - timedelta(days=days)
                con.execute(
                    "DELETE FROM fund_flow_intraday WHERE ts < ?", [cutoff]
                )
            finally:
                con.close()
        return 0
    except ImportError:
        return 0
    except Exception as e:
        log.debug(f"资金流过期清理失败: {e}")
        return 0


def _maybe_prune() -> None:
    """每天最多清理一次过期数据（避免每次落库都全表扫描）。"""
    global _last_prune_day
    today = datetime.now().strftime("%Y-%m-%d")
    if _last_prune_day == today:
        return
    _last_prune_day = today
    prune_old(_PRUNE_DAYS)
