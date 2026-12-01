"""本地 DuckDB 沪市 ETF 份额缓存 —— 官方盘后申赎口径的唯一权威源。

深交所 2026-11-30 起停止实时申赎指标、盘后数据改 T+1 披露，上交所口径一致。
「申赎」的权威数字 = 交易所逐日公布的基金份额（TOT_VOL）。本模块把上交所
（51/52/53/55/56/58 号段）ETF 的逐日份额落进 data/etf_share.duckdb，由
tools/sync_etf_share.py 落盘；读时按「今日份额 - 昨日份额」算净申购/净赎回
（份额变化），这是东财/妙想「净申购额估算值」背后的原始数字，且支持任意历史
日期回填，不依赖 MX_APIKEY。

duckdb 为可选重依赖，此处惰性 import；库不存在 / 读取失败时静默降级返回 None，
由调用方走远端（妙想）兜底，绝不因此报错或卡住。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).resolve().parents[1]

_WRITE_LOCK = threading.Lock()


def db_path() -> Path:
    p = os.environ.get("ETF_SHARE_DB_PATH")
    if p:
        return Path(p).expanduser()
    return _ROOT / "data" / "etf_share.duckdb"


def _f(v) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # NaN


def _ensure_schema(con) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS etf_share_daily (
            code TEXT, stat_date TEXT, shares REAL
        )
        """
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_etf_share_uniq "
        "ON etf_share_daily(code, stat_date)"
    )


def write_batch(rows: list[tuple[str, str, float]]) -> None:
    """批量 upsert（code, stat_date, shares），失败静默降级。shares 单位：份。"""
    if not rows:
        return
    try:
        import duckdb
    except Exception:
        return

    clean = []
    for code, td, shares in rows:
        td = (td or "")[:10].replace("-", "")
        if not td or len(td) != 8 or shares is None:
            continue
        clean.append((str(code).strip(), td, float(shares)))
    if not clean:
        return

    with _WRITE_LOCK:
        try:
            with duckdb.connect(str(db_path())) as con:
                _ensure_schema(con)
                con.executemany(
                    "INSERT OR REPLACE INTO etf_share_daily (code, stat_date, shares) "
                    "VALUES (?, ?, ?)",
                    clean,
                )
        except Exception:
            pass


def read_series(code: str, days: int = 60) -> Optional[list[tuple[str, float]]]:
    """读本地份额序列（升序 [(stat_date, shares)]，最近 days 日），无数据返回 None。

    同步脚本以独立进程写库（每个 batch 开/关一次连接），读若恰逢写事务会撞 DuckDB
    文件锁（"file already open"）。这里短暂重试数次，绝大多数可等到锁释放。
    """
    db = db_path()
    if not db.exists():
        return None
    try:
        import duckdb
    except Exception:
        return None
    rows = None
    _backoff = (0.3, 0.5, 0.8, 1.0, 1.0)
    for attempt in range(len(_backoff) + 1):
        try:
            with duckdb.connect(str(db), read_only=True) as con:
                rows = con.execute(
                    "SELECT stat_date, shares FROM etf_share_daily "
                    "WHERE code = ? ORDER BY stat_date DESC LIMIT ?",
                    [str(code).strip(), int(days)],
                ).fetchall()
            break
        except Exception:
            if attempt < len(_backoff):
                time.sleep(_backoff[attempt])
            else:
                return None
    if not rows:
        return None
    rows = list(reversed(rows))  # 升序
    return [(str(r[0]), _f(r[1])) for r in rows if _f(r[1]) is not None]


def net_subscribe(code: str, days: int = 60) -> Optional[list[tuple[str, Optional[float], float, float]]]:
    """净申购/净赎回序列（升序）：(stat_date, prev_shares, shares, delta)。

    delta = 当日份额 - 上一交易日份额，单位：份；>0 净申购、<0 净赎回。
    首日 prev 为 None。无数据/不足两日返回 None（两日才可算首日 delta）。
    """
    series = read_series(code, days)
    if not series or len(series) < 2:
        return None
    out = []
    prev = None
    for td, shares in series:
        delta = (shares - prev) if prev is not None else None
        out.append((td, prev, shares, delta))
        prev = shares
    return out


def latest_date(code: str) -> Optional[str]:
    """本地已存最新交易日（YYYYMMDD），无数据返回 None。"""
    db = db_path()
    if not db.exists():
        return None
    try:
        import duckdb
    except Exception:
        return None
    try:
        with duckdb.connect(str(db), read_only=True) as con:
            row = con.execute(
                "SELECT MAX(stat_date) FROM etf_share_daily WHERE code = ?",
                [str(code).strip()],
            ).fetchone()
    except Exception:
        return None
    return str(row[0]) if row and row[0] else None


def latest_shares(code: str) -> Optional[tuple[str, float]]:
    """最新一条 (stat_date, shares)，无数据返回 None（供 SZSE 快照 dedup：值未变则跳过）。"""
    db = db_path()
    if not db.exists():
        return None
    try:
        import duckdb
    except Exception:
        return None
    try:
        with duckdb.connect(str(db), read_only=True) as con:
            row = con.execute(
                "SELECT stat_date, shares FROM etf_share_daily WHERE code = ? "
                "ORDER BY stat_date DESC LIMIT 1",
                [str(code).strip()],
            ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    return str(row[0]), _f(row[1])


def count(code: str) -> int:
    """本地已存 bar 数，无数据返回 0。"""
    db = db_path()
    if not db.exists():
        return 0
    try:
        import duckdb
    except Exception:
        return 0
    try:
        with duckdb.connect(str(db), read_only=True) as con:
            row = con.execute(
                "SELECT COUNT(*) FROM etf_share_daily WHERE code = ?",
                [str(code).strip()],
            ).fetchone()
    except Exception:
        return 0
    return int(row[0]) if row and row[0] else 0


def all_codes() -> list[str]:
    """库中所有已落盘的 ETF 代码（升序），库不存在返回 []。"""
    db = db_path()
    if not db.exists():
        return []
    try:
        import duckdb
    except Exception:
        return []
    try:
        with duckdb.connect(str(db), read_only=True) as con:
            rows = con.execute("SELECT DISTINCT code FROM etf_share_daily ORDER BY code").fetchall()
    except Exception:
        return []
    return [str(r[0]) for r in rows]
