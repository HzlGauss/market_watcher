"""腾讯分笔重算（app.tencent_tick_flow）+ 多源选择（intraday_store.pick_day_source）测试。"""
from __future__ import annotations

from datetime import date, datetime

import pytest

from app import flow_shape as FS
from app import tencent_tick_flow as TT
from app.intraday_store import pick_day_source
from app.models import FundFlowDetail


def test_parse_timeline_date():
    text = 'v_detail_time_sh588200=[20261216,"09:25:00~09:33:24|09:33:27~09:36:54"]'
    assert TT.parse_timeline_date(text) == date(2026, 12, 16)
    assert TT.parse_timeline_date("garbage") is None


def test_parse_tick_page():
    text = (
        'v_detail_data_sh588200=[0,"0/09:25:00/0.907/-0.001/96130/8718991/S|'
        '1/09:30:00/0.906/-0.001/80848/7326209/S|bad/row"]'
    )
    rows = TT.parse_tick_page(text)
    assert len(rows) == 2
    assert rows[0]["idx"] == 0 and rows[0]["time"] == "09:25:00"
    assert rows[0]["amount"] == pytest.approx(8718991.0)
    assert rows[0]["kind"] == "S"
    assert rows[1]["price"] == pytest.approx(0.906)
    assert TT.parse_tick_page("no quotes here") == []


def test_minute_label_end_of_minute_convention():
    # 东财分钟线按「结束时刻」标注：09:30（含盘前竞价）→ 09:31，13:00 → 13:01，收盘归并
    assert TT.minute_label("09:25:00") == 9 * 60 + 31
    assert TT.minute_label("09:30:59") == 9 * 60 + 31
    assert TT.minute_label("09:31:00") == 9 * 60 + 32
    assert TT.minute_label("11:29:30") == 11 * 60 + 30
    assert TT.minute_label("11:30:00") == 11 * 60 + 30
    assert TT.minute_label("13:00:00") == 13 * 60 + 1
    assert TT.minute_label("14:59:59") == 15 * 60
    assert TT.minute_label("15:00:00") == 15 * 60
    assert TT.minute_label("bad") is None


def test_aggregate_ticks_to_series_thresholds_and_cumulative():
    day = date(2026, 12, 16)
    ticks = [
        {"time": "09:25:00", "amount": 2_000_000, "kind": "B"},  # 超大单 +200万 → 09:31
        {"time": "09:30:00", "amount": 500_000, "kind": "S"},    # 大单 -50万 → 09:31
        {"time": "09:31:00", "amount": 50_000, "kind": "B"},     # 中单 +5万 → 09:32
        {"time": "11:30:00", "amount": 10_000, "kind": "S"},     # 小单 -1万 → 11:30
        {"time": "13:00:00", "amount": 300_000, "kind": "M"},    # 中性：不计净额，计成交额 → 13:01
        {"time": "14:59:00", "amount": 100_000, "kind": "B"},    # 中单 +10万 → 15:00
    ]
    ser = TT.aggregate_ticks_to_series(ticks, day)
    assert [r["ts"].strftime("%H:%M") for r in ser] == ["09:31", "09:32", "11:30", "13:01", "15:00"]
    assert ser[0]["super_large"] == pytest.approx(2_000_000)
    assert ser[0]["large"] == pytest.approx(-500_000)
    assert ser[0]["main"] == pytest.approx(1_500_000)
    # 累计：后续分钟保持累计值
    assert ser[-1]["main"] == pytest.approx(1_500_000)
    assert ser[-1]["medium"] == pytest.approx(150_000)
    assert ser[-1]["small"] == pytest.approx(-10_000)
    # 净占比分母 = 累计成交额（含中性盘），且每行字段齐全
    total_amt = 2_000_000 + 500_000 + 50_000 + 10_000 + 300_000 + 100_000
    assert ser[-1]["main_pct"] == pytest.approx(1_500_000 / total_amt * 100)
    assert {"main", "small", "medium", "large", "super_large",
            "main_pct", "small_pct", "medium_pct", "large_pct", "super_large_pct"} <= set(ser[0])


# ---------------------------------------------------------------- 多源选择


def _make_db(path, with_source=True):
    import duckdb

    con = duckdb.connect(str(path))
    if with_source:
        con.execute(
            "CREATE TABLE fund_flow_intraday (code VARCHAR, name VARCHAR, ts TIMESTAMP, "
            "main_net DOUBLE, super_large_net DOUBLE, large_net DOUBLE, medium_net DOUBLE, "
            "small_net DOUBLE, source VARCHAR, change_pct DOUBLE)"
        )
        cols = "?,?,?,?,?,?,?,?,?,?"
    else:
        con.execute(
            "CREATE TABLE fund_flow_intraday (code VARCHAR, name VARCHAR, ts TIMESTAMP, "
            "main_net DOUBLE, super_large_net DOUBLE, large_net DOUBLE, medium_net DOUBLE, "
            "small_net DOUBLE, change_pct DOUBLE)"
        )
        cols = "?,?,?,?,?,?,?,?,?"
    return con, cols


def test_pick_day_source_prefers_most_complete_then_priority(tmp_path):
    db = tmp_path / "ff.duckdb"
    con, cols = _make_db(db)
    d = date(2026, 12, 16)
    rows = []
    # eastmoney 只有 2 分钟
    for i in range(2):
        rows.append(("588200", "x", datetime(2026, 12, 16, 9, 31 + i), 1.0, 0.5, 0.5, 0.0, 0.0, "eastmoney", None))
    # tencent_tick 有 4 分钟 → 应选 tencent_tick（更完整）
    for i in range(4):
        rows.append(("588200", "x", datetime(2026, 12, 16, 9, 35 + i), 2.0, 1.0, 1.0, 0.0, 0.0, "tencent_tick", None))
    # sina_rt 2 分钟（残缺行：large 为 NULL，应被过滤不计）
    rows.append(("588200", "x", datetime(2026, 12, 16, 9, 50), 3.0, 1.0, None, None, None, "sina_rt", None))
    con.executemany(f"INSERT INTO fund_flow_intraday VALUES ({cols})", rows)
    con.close()

    assert pick_day_source("588200", d, db_path=db) == "tencent_tick"


def test_pick_day_source_stale_eastmoney_yields_to_fresher_source(tmp_path):
    """盘中东财被封停更（只有开盘几分钟）时，不能被选为主源，要用跟得上最新时点的来源。"""
    db = tmp_path / "ff.duckdb"
    con, cols = _make_db(db)
    d = date(2026, 12, 23)
    rows = []
    # eastmoney 7 分钟，止于 09:37
    for i in range(7):
        rows.append(("588710", "x", datetime(2026, 12, 23, 9, 31 + i), 1.0, 0.5, 0.5, 0.0, 0.0, "eastmoney", None))
    # sina_rt 4 个快照，最新 10:03（落后 26 分钟）
    for m, s in ((9, 52), (9, 55), (10, 0), (10, 3)):
        rows.append(("588710", "x", datetime(2026, 12, 23, m, s), 2.0, 1.0, 1.0, 0.0, 0.0, "sina_rt", None))
    con.executemany(f"INSERT INTO fund_flow_intraday VALUES ({cols})", rows)
    con.close()

    # 无偏好：eastmoney 分钟数多但已停更 → 选 sina_rt
    assert pick_day_source("588710", d, db_path=db) == "sina_rt"
    # 即使路由仍偏好 eastmoney（降级尚未落盘），停更也应让位
    assert pick_day_source("588710", d, db_path=db, preferred_source="eastmoney") == "sina_rt"


def test_pick_day_source_prefers_eastmoney_when_both_fresh(tmp_path):
    """两源都跟得上最新时点（收盘后都到 15:00）→ 仍按分钟数多/优先级选东财。"""
    db = tmp_path / "ff.duckdb"
    con, cols = _make_db(db)
    d = date(2026, 12, 23)
    rows = []
    for i in range(10):
        rows.append(("588710", "x", datetime(2026, 12, 23, 14, 50 + i), 1.0, 0.5, 0.5, 0.0, 0.0, "eastmoney", None))
    for m, s in ((14, 45), (14, 50), (14, 55), (15, 0)):
        rows.append(("588710", "x", datetime(2026, 12, 23, m, s), 2.0, 1.0, 1.0, 0.0, 0.0, "sina_rt", None))
    con.executemany(f"INSERT INTO fund_flow_intraday VALUES ({cols})", rows)
    con.close()

    assert pick_day_source("588710", d, db_path=db) == "eastmoney"
    assert pick_day_source("588710", d, db_path=db, preferred_source="eastmoney") == "eastmoney"


def test_pick_day_source_tie_prefers_eastmoney(tmp_path):
    db = tmp_path / "ff.duckdb"
    con, cols = _make_db(db)
    rows = []
    for i in range(3):
        rows.append(("588200", "x", datetime(2026, 12, 16, 9, 31 + i), 1.0, 0.5, 0.5, 0.0, 0.0, "tencent_tick", None))
        rows.append(("588200", "x", datetime(2026, 12, 16, 9, 31 + i), 1.0, 0.5, 0.5, 0.0, 0.0, "eastmoney", None))
    con.executemany(f"INSERT INTO fund_flow_intraday VALUES ({cols})", rows)
    con.close()

    assert pick_day_source("588200", date(2026, 12, 16), db_path=db) == "eastmoney"
    assert pick_day_source("588200", date(2026, 12, 15), db_path=db) is None


def test_read_series_does_not_mix_sources(tmp_path):
    db = tmp_path / "ff.duckdb"
    con, cols = _make_db(db)
    rows = []
    for i in range(2):  # eastmoney 2 分钟（main=1,2）
        rows.append(("588200", "x", datetime(2026, 12, 16, 9, 31 + i), float(i + 1), 1.0, 0.0, 0.0, 0.0, "eastmoney", None))
    for i in range(4):  # tencent_tick 4 分钟（main=10,20,30,40）
        rows.append(("588200", "x", datetime(2026, 12, 16, 9, 31 + i), float((i + 1) * 10), 10.0, 0.0, 0.0, 0.0, "tencent_tick", None))
    con.executemany(f"INSERT INTO fund_flow_intraday VALUES ({cols})", rows)
    con.close()

    got = FS.read_series("588200", date(2026, 12, 16), db_path=db)
    assert [g["main"] for g in got] == [10.0, 20.0, 30.0, 40.0]


def test_model_source_labels():
    assert FundFlowDetail(source="eastmoney").source_label == "东财"
    assert FundFlowDetail(source="miaoxiang").source_label == "妙想"
    assert FundFlowDetail(source="sina_rt").source_label == "新浪实时"
    assert FundFlowDetail(source="tencent_tick").source_label == "腾讯分笔"
