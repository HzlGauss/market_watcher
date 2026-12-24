"""候选面板（app/intraday_panel.py）与 T0MonitorThread 落库钩子测试。"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

import pytest

from app import intraday_panel
from app.models import KlineData, Quote, WatchItem


@pytest.fixture
def panel_db(tmp_path, monkeypatch):
    db = tmp_path / "panel.duckdb"
    monkeypatch.setenv("INTRADAY_PANEL_DB_PATH", str(db))
    return db


def _row(kind="t0", code="588200", bar_key="2026-12-24 09:35", price=0.85,
         ts=None, signal="none", label="no_signal", **kw):
    day = bar_key[:10]
    row = {
        "kind": kind, "code": code, "name": "科创芯片ETF",
        "bar_key": bar_key, "date": day, "time": "09:34:10",
        "ts": ts if ts is not None else _dt.datetime(2026, 12, 24, 9, 34, 10).timestamp(),
        "price": price, "signal": signal, "label": label,
        "applicable": True, "features": {"prob": 50, "buy_count": 3},
        "factor_version": 1,
    }
    row.update(kw)
    return row


def _query(db, sql):
    import duckdb
    con = duckdb.connect(str(db), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_bar_key_of_rounds_up_to_5min():
    def ts(h, m, s=0):
        return _dt.datetime(2026, 12, 24, h, m, s).timestamp()

    assert intraday_panel.bar_key_of(ts(9, 34, 10)) == "2026-12-24 09:35"
    assert intraday_panel.bar_key_of(ts(9, 35, 0)) == "2026-12-24 09:35"
    assert intraday_panel.bar_key_of(ts(9, 35, 1)) == "2026-12-24 09:40"
    assert intraday_panel.bar_key_of(ts(11, 29, 0)) == "2026-12-24 11:30"
    assert intraday_panel.bar_key_of(ts(14, 59, 59)) == "2026-12-24 15:00"


def test_write_rows_upserts_same_bar(panel_db):
    n = intraday_panel.write_rows([
        _row(price=0.85, label="no_signal"),
        _row(price=0.86, label="signal", signal="buy"),
    ])
    assert n == 2
    rows = _query(panel_db, "SELECT price, signal, label, features FROM candidate_panel")
    assert len(rows) == 1  # 同一 kind+code+bar_key 覆盖写
    price, signal, label, feats = rows[0]
    assert price == pytest.approx(0.86)
    assert signal == "buy" and label == "signal"
    assert json.loads(feats)["prob"] == 50

    # 不同 kind 同键互不覆盖
    intraday_panel.write_rows([_row(kind="top", code="588200", bar_key="2026-12-24 09:35")])
    kinds = _query(panel_db, "SELECT kind FROM candidate_panel ORDER BY kind")
    assert [k[0] for k in kinds] == ["t0", "top"]


def test_t0_monitor_records_candidate_on_early_reject(panel_db):
    from app.t0_monitor import T0MonitorThread

    th = T0MonitorThread(watch_items=[], data_pool=None)
    item = WatchItem(name="科创芯片ETF", code="588200", market="SH")
    quote = Quote(code="588200", name="科创芯片ETF", price=None, pre_close=None)
    assert th._evaluate_signal(item, quote, []) is None
    assert len(th._panel_rows) == 1
    row = th._panel_rows[0]
    assert row["kind"] == "t0"
    assert row["code"] == "588200"
    assert row["signal"] == "none"
    assert row["label"] == "no_price"
    assert row["features"]["reject_reason"] == "no_price"
    assert row["bar_key"].endswith((":30", ":35", ":40", ":45", ":50", ":55", ":00", ":05", ":10", ":15", ":20", ":25"))


def test_flush_panel_rows_writes_and_clears(panel_db):
    from app.t0_monitor import T0MonitorThread

    th = T0MonitorThread(watch_items=[], data_pool=None)
    th._panel_rows = [_row()]
    th._flush_panel_rows()
    assert th._panel_rows == []
    assert _query(panel_db, "SELECT COUNT(*) FROM candidate_panel")[0][0] == 1


def test_record_level_candidate_top_and_bottom(panel_db):
    from app.intraday_top import BottomState, TopState
    from app.t0_monitor import T0MonitorThread

    th = T0MonitorThread(watch_items=[], data_pool=None)
    st = TopState(code="588200", name="科创芯片ETF", applicable=True, level="",
                  price=0.851, time="10:00", day_high=0.86, vwap=0.845)
    th._record_level_candidate("top", st, "2026-12-24")
    bs = BottomState(code="588200", name="科创芯片ETF", applicable=True, level="B2",
                     price=0.84, time="10:05", day_low=0.83, vwap=0.835,
                     upside_pct=2.1, rr=1.8, space_ok=True)
    th._record_level_candidate("bottom", bs, "2026-12-24")

    top_row, bot_row = th._panel_rows
    assert top_row["kind"] == "top" and top_row["signal"] == "none"
    assert top_row["bar_key"] == "2026-12-24 10:00"
    assert top_row["label"] == "无信号"
    assert bot_row["kind"] == "bottom" and bot_row["signal"] == "B2"
    assert bot_row["bar_key"] == "2026-12-24 10:05"
    assert json.loads(json.dumps(bot_row["features"]))["space_ok"] is True


def _fake_bars(day: str, closes: list[float], start="09:35"):
    """造一整天的 5 分钟 K（09:35~11:30 + 13:05~15:00 共 48 根），closes 不足补平盘。"""
    d = _dt.datetime(int(day[:4]), int(day[5:7]), int(day[8:10]), 0, 0)
    times = []
    t = d.replace(hour=9, minute=35)
    while t <= d.replace(hour=11, minute=30):
        times.append(t)
        t += _dt.timedelta(minutes=5)
    t = d.replace(hour=13, minute=5)
    while t <= d.replace(hour=15, minute=0):
        times.append(t)
        t += _dt.timedelta(minutes=5)
    out = []
    for i, t in enumerate(times):
        c = closes[i] if i < len(closes) else (closes[-1] if closes else 1.0)
        out.append(KlineData(date=t.strftime("%Y-%m-%d %H:%M:%S"), open=c, high=c * 1.001,
                             low=c * 0.999, close=c, volume=100.0))
    return out


def test_label_pending_computes_forward_returns(panel_db, monkeypatch):
    today = _dt.date.today().isoformat()
    # 入场 09:35 收 1.0；09:50(idx+3)=1.03；10:05(idx+6)=1.04；10:35(idx+12)=1.02
    closes = [1.0, 1.01, 1.02, 1.03, 1.02, 1.01, 1.04, 1.03, 1.02, 1.01, 1.00, 1.01, 1.02]
    bars = _fake_bars(today, closes)
    from app import min5_local
    monkeypatch.setattr(min5_local, "read_history", lambda code, market: bars)

    ts = _dt.datetime.fromisoformat(f"{today} 09:34:10").timestamp()
    intraday_panel.write_rows([
        _row(code="588200", bar_key=f"{today} 09:35", price=1.0, ts=ts),
    ])
    stats = intraday_panel.label_pending(days_back=15)
    assert stats["checked"] == 1
    assert stats["labeled"] == 1
    out = _query(panel_db, "SELECT status, fwd_ret_15, fwd_ret_30, fwd_ret_60, mfe_30, mae_30 "
                           "FROM candidate_outcomes")
    status, r15, r30, r60, mfe, mae = out[0]
    assert status == "ok"
    # idx=0(09:35)；15min=idx+3(09:50)=1.03；30min=idx+6(10:05)=1.04；60min=idx+12(10:35)=1.02
    assert r15 == pytest.approx(3.0)
    assert r30 == pytest.approx(4.0)
    assert r60 == pytest.approx(2.0)
    # 30min 窗口（idx+1..idx+6）：排除信号 bar（09:35，close=1.0）避免前视；
    # 窗口内最高 close 1.04(idx+6)、最低 close 1.01(idx+1)
    assert mfe == pytest.approx(4.104)
    assert mae == pytest.approx(0.899)

    # 再跑一次：已标 ok 的不再重复检查
    stats2 = intraday_panel.label_pending(days_back=15)
    assert stats2["checked"] == 0


def test_label_pending_marks_expired_when_no_bars(panel_db, monkeypatch):
    old_day = (_dt.date.today() - _dt.timedelta(days=20)).isoformat()
    from app import min5_local
    monkeypatch.setattr(min5_local, "read_history", lambda code, market: None)
    ts = _dt.datetime.fromisoformat(f"{old_day} 10:00:00").timestamp()
    intraday_panel.write_rows([
        _row(code="588200", bar_key=f"{old_day} 10:05", price=1.0, ts=ts,
             date=old_day, time="10:00:00"),
    ])
    stats = intraday_panel.label_pending(days_back=25)
    assert stats["checked"] == 1
    assert stats["expired"] == 1
    rows = _query(panel_db, "SELECT status FROM candidate_outcomes")
    assert rows == [("expired",)]
