"""盘中候选面板（长期落库，duckdb）。

为什么不只记「触发的事件」：
  事件日志（state/*_events.jsonl）只记录**已触发**的信号，如果将来要调触发阈值/
  评分权重，历史事件集是「旧规则筛出来的」，新规则下的候选分布已经变了（选择偏差），
  无法离线重放。本模块把**每轮扫描的全量候选**都落到 data/intraday_panel.duckdb，
  这样任何新规则/阈值都可以在同一个候选集上离线重算，且不受 min5 15 天滚动影响。

表 candidate_panel —— 每 (kind, code, bar_key) 一行（同一 5min bar 内覆盖写最新一次扫描）：
  kind     t0（做T）/ top（日内顶部）/ bottom（日内底部）
  bar_key  5 分钟 bar 键 'YYYY-MM-DD HH:MM'（t0 按扫描时刻向上取整；顶底用 K 线 bar 时间）
  signal   触发的信号（t0: buy/sell；top: L1/L2/L3；bottom: B1/B2/B3；未触发为 none）
  label    未触发时的过滤原因（如 no_price/narrow_range/rr_filter_buy/no_signal）或等级名
  features JSON，该候选当时的全部因子字段（prob/counts/axes/trend/布林/RR...）
  factor_version  生成该行时的因子版本（调因子后递增，便于区分新旧口径）

表 candidate_outcomes —— 前向收益标签（原始方向，不打方向符号），由
tools/label_candidate_panel.py 收盘后用本地 min5 计算写入；min5 只保留 15 天，
所以必须每日补算。status: ok（已算出）/ unavailable（当日走完但尾盘窗口跨日算不出）/
expired（超过 min5 保留期仍无数据）；盘中/缺收盘 bar 时不落库，下次重试。

依赖 duckdb，缺失时静默降级（no-op）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from app.helpers import _detect_market
from app.utils import log

_ROOT = Path(__file__).resolve().parents[1]
_DB_PATH = _ROOT / "data" / "intraday_panel.duckdb"
_RETENTION_DAYS = 15  # 与 app/min5_local._RETENTION_DAYS 对齐

# 做T/顶底因子版本：事件日志里 t0 已带 factor_version=1，这里同口径
T0_FACTOR_VERSION = 1
TOP_FACTOR_VERSION = 1
BOTTOM_FACTOR_VERSION = 1

_HORIZON_BARS = {15: 3, 30: 6, 60: 12}

# 指数与个股同码时的市场判别（与 .claude/skills/t0-query/backtest_t0_events.py 一致）
_SZ_INDEX_PREFIX = "399"
_SH_INDEX_BY_NAME = {
    "000001": "上证指数", "000016": "上证50", "000300": "沪深300",
    "000905": "中证500", "000852": "中证1000", "000688": "科创50",
    "000510": "A股", "000922": "中证红利",
}

_lock = threading.Lock()


def _db_path() -> Path:
    env = os.environ.get("INTRADAY_PANEL_DB_PATH")
    if env:
        return Path(env).expanduser()
    return _DB_PATH


def resolve_market(code: str, name: str = "") -> str:
    """解析取 5 分钟 K 用的市场（指数代码与深市个股同码，需代码+名称双确认）。"""
    code = str(code or "")
    if code.startswith(_SZ_INDEX_PREFIX):
        return "SZ"
    index_name = _SH_INDEX_BY_NAME.get(code)
    if index_name:
        nm = str(name or "")
        if nm and (index_name in nm or nm in index_name or "指" in nm):
            return "SH"
    return _detect_market(code)


def bar_key_of(ts: float) -> str:
    """把扫描时间戳映射到所在 5 分钟 bar 的键（bar 以结束时间标注，向上取整）。

    09:34:10 → 09:35；09:35:00 → 09:35；09:35:01 → 09:40。
    """
    dt = datetime.fromtimestamp(float(ts))
    base = dt.replace(second=0, microsecond=0)
    rem = base.minute % 5
    if rem:
        base += timedelta(minutes=5 - rem)
    elif dt.second or dt.microsecond:
        base += timedelta(minutes=5)
    return base.strftime("%Y-%m-%d %H:%M")


def _connect():
    import duckdb

    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(path))


def _ensure_schema(con) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS candidate_panel (
            kind VARCHAR,
            code VARCHAR,
            name VARCHAR,
            bar_key VARCHAR,
            date VARCHAR,
            time VARCHAR,
            ts DOUBLE,
            price DOUBLE,
            signal VARCHAR,
            label VARCHAR,
            applicable BOOLEAN,
            features VARCHAR,
            factor_version INTEGER
        )
        """
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_panel_uniq "
        "ON candidate_panel(kind, code, bar_key)"
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS candidate_outcomes (
            kind VARCHAR,
            code VARCHAR,
            bar_key VARCHAR,
            date VARCHAR,
            status VARCHAR,
            fwd_ret_15 DOUBLE,
            fwd_ret_30 DOUBLE,
            fwd_ret_60 DOUBLE,
            mfe_30 DOUBLE,
            mae_30 DOUBLE,
            fwd_close_30 DOUBLE,
            computed_at VARCHAR
        )
        """
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_panel_outcome_uniq "
        "ON candidate_outcomes(kind, code, bar_key)"
    )


_PANEL_COLS = (
    "kind, code, name, bar_key, date, time, ts, price, signal, label, "
    "applicable, features, factor_version"
)
_PANEL_SQL = (
    f"INSERT OR REPLACE INTO candidate_panel ({_PANEL_COLS}) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _feat_json(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False, default=str)
    except Exception:
        return None


def write_rows(rows: list[dict]) -> int:
    """批量 upsert 候选行（同一 kind+code+bar_key 覆盖为最新）。返回写入条数。"""
    if not rows:
        return 0
    data = []
    for r in rows:
        try:
            data.append([
                str(r.get("kind") or ""),
                str(r.get("code") or ""),
                str(r.get("name") or ""),
                str(r.get("bar_key") or ""),
                str(r.get("date") or ""),
                str(r.get("time") or ""),
                float(r["ts"]) if r.get("ts") is not None else None,
                float(r["price"]) if r.get("price") is not None else None,
                str(r.get("signal") or "none"),
                str(r.get("label") or ""),
                r.get("applicable"),
                _feat_json(r.get("features")),
                int(r.get("factor_version") or 1),
            ])
        except Exception:
            continue
    if not data:
        return 0
    try:
        with _lock:
            con = _connect()
            try:
                _ensure_schema(con)
                con.executemany(_PANEL_SQL, data)
            finally:
                con.close()
        return len(data)
    except ImportError:
        return 0  # 无 duckdb（系统 python3），静默降级
    except Exception as e:
        log.debug(f"候选面板落库失败: {e}")
        return 0


def codes_for_date(day: str) -> list[tuple[str, str]]:
    """某日面板里出现过的 (code, name) 列表（供收盘后刷 min5 前用）。"""
    path = _db_path()
    if not path.exists():
        return []
    try:
        with _lock:
            import duckdb
            con = duckdb.connect(str(path), read_only=True)
            try:
                rows = con.execute(
                    "SELECT DISTINCT code, name FROM candidate_panel WHERE date = ?",
                    [day],
                ).fetchall()
            finally:
                con.close()
        return [(str(r[0]), str(r[1] or "")) for r in rows if r[0]]
    except Exception:
        return []


def _pending_rows(con, cutoff: str) -> list[tuple]:
    rows = con.execute(
        "SELECT p.kind, p.code, p.name, p.bar_key, p.date, p.ts, p.price, p.signal "
        "FROM candidate_panel p "
        "LEFT JOIN candidate_outcomes o "
        "  ON o.kind = p.kind AND o.code = p.code AND o.bar_key = p.bar_key "
        "WHERE o.bar_key IS NULL AND p.date >= ? "
        "ORDER BY p.date, p.bar_key",
        [cutoff],
    ).fetchall()
    return rows


def _bar_dt(bar):
    try:
        return datetime.fromisoformat(str(bar.date))
    except Exception:
        return None


def _compute_outcome(ts: float, price: float, bars: list) -> Optional[dict]:
    """按事件回测同口径算原始前向收益（不做方向符号）。

    入场价 = 候选记录的 price；前向窗口从「第一根 dt >= 扫描时刻」的 bar 起，
    不跨交易日；15/30/60 分钟 = 3/6/12 根 5 分钟 bar；MFE/MAE 取 30 分钟窗口内
    最高/最低价相对入场价的偏移（原始方向：涨为正）。

    MFE/MAE 窗口排除含信号的那根 bar（bars[idx]）：min5 以结束时间标注，该 bar 的
    high/low 含信号前价格，纳入即前视偏差；故窗口从 idx+1 起，仍是到 30 分钟终点
    （idx+_HORIZON_BARS[30]）为止。fwd_ret 用 bars[idx+n].close 无此问题，保持不变。
    """
    if not bars or not price or price <= 0:
        return None
    ev_dt = datetime.fromtimestamp(float(ts))
    idx = None
    for i, b in enumerate(bars):
        dt = _bar_dt(b)
        if dt and dt >= ev_dt:
            idx = i
            break
    if idx is None:
        return None
    ev_date = ev_dt.strftime("%Y-%m-%d")

    out = {}
    any_ok = False
    for h, n in _HORIZON_BARS.items():
        j = idx + n
        if j < len(bars):
            b = bars[j]
            dt = _bar_dt(b)
            close = float(b.close or 0)
            if dt and dt.strftime("%Y-%m-%d") == ev_date and close > 0:
                out[f"fwd_ret_{h}"] = round((close - price) / price * 100, 3)
                if h == 30:
                    out["fwd_close_30"] = round(close, 4)
                any_ok = True
                continue
        out[f"fwd_ret_{h}"] = None

    win = bars[idx + 1: idx + _HORIZON_BARS[30] + 1]
    same_day = all(
        (_bar_dt(b) or ev_dt).strftime("%Y-%m-%d") == ev_date for b in win
    )
    if same_day and win:
        highs = [float(b.high) for b in win if b.high]
        lows = [float(b.low) for b in win if b.low]
        if highs and lows:
            out["mfe_30"] = round((max(highs) - price) / price * 100, 3)
            out["mae_30"] = round((min(lows) - price) / price * 100, 3)
        else:
            out["mfe_30"] = out["mae_30"] = None
    else:
        out["mfe_30"] = out["mae_30"] = None
    out["_any_ok"] = any_ok
    return out


def _day_complete(bars: list, ev_date: str) -> bool:
    """该交易日的 5 分钟 K 是否已经走完（最后一根到 15:00，或已有次日 bar）。"""
    if not bars or not ev_date:
        return False
    last_dt = _bar_dt(bars[-1])
    if last_dt is None:
        return False
    last_day = last_dt.strftime("%Y-%m-%d")
    if last_day > ev_date:
        return True
    return last_day == ev_date and (last_dt.hour, last_dt.minute) >= (15, 0)


def label_pending(days_back: int = _RETENTION_DAYS) -> dict:
    """用本地 min5 给尚未打标签的候选行补算前向收益（只读本地库，不联网）。

    返回 {"checked","labeled","expired","pending","no_bars"}。窗口内数据还没走完的
    行不落库（下次再试）；超过 min5 保留期的标 expired，避免永久重试。
    """
    stats = {"checked": 0, "labeled": 0, "expired": 0, "pending": 0, "no_bars": 0}
    path = _db_path()
    if not path.exists():
        return stats
    cutoff = (date.today() - timedelta(days=days_back)).isoformat()
    expire_before = (date.today() - timedelta(days=_RETENTION_DAYS)).isoformat()
    try:
        from app import min5_local
    except Exception:
        return stats
    try:
        import duckdb
    except Exception:
        return stats

    try:
        with _lock:
            con = duckdb.connect(str(path))
            try:
                _ensure_schema(con)
                pending = _pending_rows(con, cutoff)
            finally:
                con.close()
    except Exception as e:
        log.debug(f"读候选面板待标签行失败: {e}")
        return stats

    stats["checked"] = len(pending)
    if not pending:
        return stats

    bars_cache: dict[tuple[str, str], Optional[list]] = {}
    out_rows = []
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for kind, code, name, bar_key, day, ts, price, _signal in pending:
        code = str(code or "")
        market = resolve_market(code, name or "")
        key = (code, market)
        if key not in bars_cache:
            bars = None
            if market in ("SH", "SZ"):
                try:
                    bars = min5_local.read_history(code, market)
                except Exception:
                    bars = None
            bars_cache[key] = bars
        bars = bars_cache[key]
        expired = str(day or "") < expire_before

        res = None
        if bars and ts is not None and price:
            res = _compute_outcome(float(ts), float(price), bars)

        if res and res.get("_any_ok"):
            if _day_complete(bars, str(day or "")):
                out_rows.append([
                    kind, code, bar_key, day, "ok",
                    res.get("fwd_ret_15"), res.get("fwd_ret_30"), res.get("fwd_ret_60"),
                    res.get("mfe_30"), res.get("mae_30"), res.get("fwd_close_30"),
                    now_str,
                ])
                stats["labeled"] += 1
            else:
                # 当日 bar 还没走完（盘中跑/缺收盘 bar）→ 先不落库，下次再标
                stats["pending"] += 1
        elif bars and _day_complete(bars, str(day or "")):
            # 当天已走完但前向窗口不可得（如尾盘 14:55 之后，30/60 分钟跨日）→ 标 unavailable
            out_rows.append([kind, code, bar_key, day, "unavailable",
                             res.get("fwd_ret_15") if res else None,
                             res.get("fwd_ret_30") if res else None,
                             res.get("fwd_ret_60") if res else None,
                             res.get("mfe_30") if res else None,
                             res.get("mae_30") if res else None,
                             res.get("fwd_close_30") if res else None,
                             now_str])
            stats["expired"] += 1
        elif not bars:
            stats["no_bars"] += 1
            if expired:
                out_rows.append([kind, code, bar_key, day, "expired",
                                 None, None, None, None, None, None, now_str])
                stats["expired"] += 1
        else:
            if expired:
                out_rows.append([kind, code, bar_key, day, "expired",
                                 None, None, None, None, None, None, now_str])
                stats["expired"] += 1
            else:
                stats["pending"] += 1

    if out_rows:
        try:
            with _lock:
                con = _connect()
                try:
                    _ensure_schema(con)
                    con.executemany(
                        "INSERT OR REPLACE INTO candidate_outcomes "
                        "(kind, code, bar_key, date, status, fwd_ret_15, fwd_ret_30, "
                        " fwd_ret_60, mfe_30, mae_30, fwd_close_30, computed_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        out_rows,
                    )
                finally:
                    con.close()
        except Exception as e:
            log.debug(f"写候选面板收益标签失败: {e}")
    return stats
