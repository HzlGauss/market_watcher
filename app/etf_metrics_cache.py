"""ETF 五档资金流 + 估值分位 盘后落库缓存（data/etf_metrics.duckdb）。

妙想查五档资金流/估值分位逐只串行很慢（18 只 ~1 分钟），且这些数据在**盘后定盘**后
当日不再变。故把「已定盘交易日」的结果落库，主菜单 E、etf-holdings skill、其他调用方
读同一份缓存秒回；盘中（数据在变）不读缓存、照旧实时查妙想，避免拿到过期快照。

「定盘」判定（settled_trade_date）：A股收盘 15:00，五档资金流当日 15:00 后不再更新、
估值分位盘后发布。只有「当前 >= 今日 15:30 且今日是交易日」才认为今日数据已定盘、
缓存可写可读；否则认为当日仍在变，绕过缓存走实时。

两张表：
- fund_flow: (code, stat_date) → 五档净流入（元）
- valuation: (code, stat_date) → 跟踪指数 3年 PE 分位（0~100）

duckdb 为可选重依赖，惰性 import；库/环境不可用时所有读写静默降级（返回 None / no-op），
由调用方走实时妙想，不影响主流程。
"""
from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).resolve().parents[1]
_DB_PATH = _ROOT / "data" / "etf_metrics.duckdb"

_WRITE_LOCK = threading.Lock()


def db_path() -> Path:
    import os
    p = os.environ.get("ETF_METRICS_DB_PATH")
    if p:
        return Path(p).expanduser()
    return _DB_PATH


def _connect(read_only: bool = False):
    import duckdb
    db = db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(db), read_only=read_only)


def _ensure_schema(con) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fund_flow (
            code TEXT, stat_date TEXT,
            main DOUBLE, super_large DOUBLE, large DOUBLE, medium DOUBLE, small DOUBLE
        )
        """
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ff_uniq ON fund_flow(code, stat_date)"
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS valuation (
            code TEXT, stat_date TEXT, pct DOUBLE
        )
        """
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_val_uniq ON valuation(code, stat_date)"
    )


# ---------------------------------------------------------------- 定盘判定

def settled_trade_date(now: Optional[datetime] = None) -> Optional[str]:
    """返回「当前已定盘的最近交易日」YYYYMMDD；盘中/非交易日时机未到返回 None。

    规则：A股 15:00 收盘，资金流/估值盘后约 15:30 稳定。当前时刻 >= 今天 15:30 且今天
    是交易日 → 今天已定盘，返回今天；否则取「今天之前的最近交易日」，但只有当前时刻已过
    该交易日 15:30 才认为它定盘（跨日/次日盘前都成立）。
    """
    now = now or datetime.now()
    today = now.date()
    try:
        from app import hithink
        cal = hithink.trading_days_set()
    except Exception:
        cal = None

    def _is_td(d: date) -> bool:
        if cal is not None:
            return d.strftime("%Y%m%d") in cal
        return d.weekday() < 5  # 日历不可用：非周末即交易日兜底

    settle_hm = (15, 30)
    # 今天定盘了吗
    if _is_td(today) and (now.hour, now.minute) >= settle_hm:
        return today.strftime("%Y%m%d")

    # 否则往前找最近已过 15:30 的交易日的上一个交易日（今天尚未定盘 → 用昨日定盘数据）
    d = today - timedelta(days=1)
    for _ in range(15):
        if _is_td(d):
            return d.strftime("%Y%m%d")
        d -= timedelta(days=1)
    return None


def is_settled_now(now: Optional[datetime] = None) -> bool:
    """当前是否处于「今日已定盘」窗口（>= 今日 15:30 且今日交易日）。"""
    now = now or datetime.now()
    today = now.date()
    if (now.hour, now.minute) < (15, 30):
        return False
    try:
        from app import hithink
        return hithink.is_trading_day(now)
    except Exception:
        return today.weekday() < 5


def should_use_cache(now: Optional[datetime] = None) -> bool:
    """当前是否应读缓存（而非实时查妙想）。

    读缓存的窗口 = 「最近交易日数据已定盘且不在盘中实时博弈」：
    - 非交易日（周末/节假日）：最近交易日数据已定盘 → 用缓存 ✓
    - 交易日且 >= 15:30：今日数据已定盘 → 用缓存 ✓
    - 交易日盘中/盘前（< 15:30）：今日数据实时变动，用户要的是**今日实时**，
      缓存里只有昨日定盘数据 → **不用缓存**，走实时 ✗
    """
    now = now or datetime.now()
    today = now.date()
    try:
        from app import hithink
        is_td = hithink.is_trading_day(now)
    except Exception:
        is_td = today.weekday() < 5
    if not is_td:
        return True                      # 非交易日：最近交易日已定盘
    return (now.hour, now.minute) >= (15, 30)  # 交易日：仅盘后用缓存


# ---------------------------------------------------------------- 资金流读写

def get_flow_series(code: str, days: int = 6) -> Optional[list[dict]]:
    """读缓存的近 days 日五档资金流（按 stat_date 倒序），无数据返回 None。

    每项 {date, main, super, large, medium, small}（元）。
    """
    try:
        with _connect(read_only=True) as con:
            rows = con.execute(
                "SELECT stat_date, main, super_large, large, medium, small "
                "FROM fund_flow WHERE code = ? ORDER BY stat_date DESC LIMIT ?",
                [str(code).strip(), int(days)],
            ).fetchall()
    except Exception:
        return None
    if not rows:
        return None
    out = []
    for r in rows:
        out.append({
            "date": str(r[0]),
            "main": r[1], "super": r[2], "large": r[3], "medium": r[4], "small": r[5],
        })
    return out


def put_flow_rows(code: str, rows: list[dict]) -> None:
    """批量 upsert 资金流（rows: [{date, main, super, large, medium, small}]）。静默降级。"""
    if not rows:
        return
    clean = []
    for r in rows:
        d = str(r.get("date") or "")[:10].replace("-", "")
        if len(d) != 8 or not d.isdigit():
            continue
        clean.append((
            str(code).strip(), d,
            r.get("main"), r.get("super"), r.get("large"), r.get("medium"), r.get("small"),
        ))
    if not clean:
        return
    with _WRITE_LOCK:
        try:
            with _connect() as con:
                _ensure_schema(con)
                con.executemany(
                    "INSERT OR REPLACE INTO fund_flow "
                    "(code, stat_date, main, super_large, large, medium, small) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    clean,
                )
        except Exception:
            pass


# ---------------------------------------------------------------- 估值分位读写

def get_valuation(code: str, stat_date: str) -> Optional[float]:
    """读缓存的某交易日估值分位，无数据返回 None。"""
    try:
        with _connect(read_only=True) as con:
            row = con.execute(
                "SELECT pct FROM valuation WHERE code = ? AND stat_date = ?",
                [str(code).strip(), str(stat_date)],
            ).fetchone()
    except Exception:
        return None
    return float(row[0]) if row and row[0] is not None else None


def put_valuation(code: str, stat_date: str, pct: Optional[float]) -> None:
    """upsert 某交易日估值分位。pct None 时 no-op。静默降级。"""
    if pct is None:
        return
    d = str(stat_date or "")[:10].replace("-", "")
    if len(d) != 8 or not d.isdigit():
        return
    with _WRITE_LOCK:
        try:
            with _connect() as con:
                _ensure_schema(con)
                con.execute(
                    "INSERT OR REPLACE INTO valuation (code, stat_date, pct) VALUES (?, ?, ?)",
                    [str(code).strip(), d, float(pct)],
                )
        except Exception:
            pass
