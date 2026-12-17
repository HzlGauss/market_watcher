"""异口径资金流（新浪实时/腾讯分笔 vs 东财）下游门控测试：
- 五档结构类标签在非东财口径下必须关闭（基金/散户/出货/拆单等）；
- flow_shape 读非东财来源序列时不输出超大单/大单结构标签；
- 复盘「持续性/连续天数」在本地缺当日时用妙想日线（东财口径）补齐并标注来源。
"""
from __future__ import annotations

import importlib.util
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models import FundFlowDetail
from app.analyzer import detect_split_order
from app import flow_shape as FS


# ---------------------------------------------------------------- 五档结构门控


def _flow(source: str, **kw) -> FundFlowDetail:
    base = dict(
        main_net=1e8, super_large_net=2e8, large_net=-1e8,
        medium_net=-3e7, small_net=-7e7,
        small_pct=-3.0, large_pct=2.0, super_large_pct=4.0,
        source=source,
    )
    base.update(kw)
    return FundFlowDetail(**base)


def test_eastmoney_caliber_structure_labels_enabled():
    ff = _flow("eastmoney")
    assert ff.is_eastmoney_caliber is True
    assert ff.is_institution_driven is True
    assert ff.total_net == pytest.approx(0.0)
    ff2 = _flow("miaoxiang")
    assert ff2.is_eastmoney_caliber is True
    assert ff2.is_institution_driven is True


@pytest.mark.parametrize("src", ["sina_rt", "tencent_tick"])
def test_snapshot_caliber_disables_structure_labels(src):
    ff = _flow(src)
    assert ff.is_eastmoney_caliber is False
    assert ff.is_institution_driven is False
    assert ff.is_distribution is False
    assert ff.is_retail_driven is False
    assert ff.is_mid_capital_active is False
    assert ff.is_institution_absorbing is False
    assert ff.total_net is None
    assert "降级口径" in ff.flow_structure and "主力偏多" in ff.flow_structure


def test_split_order_detection_disabled_for_snapshot_caliber():
    # 小单大幅流入 + 大单几乎无动作 + 温和上涨：东财口径会报「疑似拆单吸筹」
    kw = dict(main_net=-2e6, super_large_net=-1e6, large_net=-1e6,
              medium_net=0.0, small_net=5e7,
              small_pct=7.0, large_pct=0.1, super_large_pct=0.1)
    assert detect_split_order(_flow("eastmoney", **kw), amount=1e9, change_pct=1.0)
    assert detect_split_order(_flow("sina_rt", **kw), amount=1e9, change_pct=1.0) is None
    assert detect_split_order(_flow("tencent_tick", **kw), amount=1e9, change_pct=1.0) is None


# ---------------------------------------------------------------- flow_shape 读源门控


def _make_db(path):
    import duckdb

    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE fund_flow_intraday (code VARCHAR, name VARCHAR, ts TIMESTAMP, "
        "main_net DOUBLE, super_large_net DOUBLE, large_net DOUBLE, medium_net DOUBLE, "
        "small_net DOUBLE, source VARCHAR, change_pct DOUBLE)"
    )
    return con


def test_flow_shape_hides_super_structure_for_snapshot_source(tmp_path, monkeypatch):
    db = tmp_path / "ff.duckdb"
    con = _make_db(db)
    day = date.today()
    rows = []
    for i in range(4):
        ts = datetime(day.year, day.month, day.day, 9, 31 + i)
        rows.append(("588200", "x", ts, 1e7 * (i + 1), 8e6 * (i + 1), 2e6 * (i + 1),
                     0.1, 0.2, "sina_rt", None))
    con.executemany("INSERT INTO fund_flow_intraday VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    con.close()

    fake_router = SimpleNamespace(preferred_series_source=lambda day=None: None)
    monkeypatch.setattr("app.flow_source_router.get_flow_router", lambda: fake_router)
    pts = FS.read_series("588200", day, db_path=db)
    assert len(pts) == 4
    assert all(p["super_large"] is None and p["large"] is None
               and p["medium"] is None and p["small"] is None for p in pts)
    shape = FS.compute_shape(pts, session="intraday")
    assert shape["super_small_tag"] == ""


# ---------------------------------------------------------------- 复盘持续性妙想日线兜底


_SCRIPT = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "closing-recap" / "recap_holdings.py"


@pytest.fixture(scope="module")
def recap():
    spec = importlib.util.spec_from_file_location("recap_holdings_caliber_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_flow_daily_merged_uses_miaoxiang_when_local_missing_today(recap, monkeypatch):
    today = date.today()
    yesterday = today - timedelta(days=1)
    # 本地只有昨日（东财口径）
    monkeypatch.setattr(recap, "_local_flow_daily", lambda code, days=6: [
        {"date": yesterday, "n": 5, "first_ts": None, "last_ts": None,
         "first_main": None, "last_main": 2e8, "last_chg": None},
    ])
    rows = [
        (today.strftime("%Y-%m-%d"), {"主力净流入资金": "-1.78亿元"}),
        (yesterday.strftime("%Y-%m-%d"), {"主力净流入资金": "2.00亿元"}),
        ((today - timedelta(days=2)).strftime("%Y-%m-%d"), {"主力净流入资金": "1.50亿元"}),
    ]
    daily, src, as_of = recap._flow_daily_merged("000333", flow_rows=rows)
    assert src == "妙想日线"
    assert as_of == today
    assert daily[-1]["date"] == today
    assert daily[-1]["last_main"] == pytest.approx(-1.78e8)
    assert daily[-1]["first_ts"] is None  # 妙想日线只有日末值

    p = recap._flow_persistence(daily, source=src, as_of=as_of)
    assert p["provisional"] is False
    assert p["pos_days"] == 2 and p["n"] == 3
    txt = recap._fmt_flow_persistence(p)
    assert "妙想日线" in txt
    # 昨日本地 + 今日妙想同日期合并，不重复计数
    assert len(daily) == 3


def test_flow_daily_merged_marks_stale_when_no_fallback(recap, monkeypatch):
    old = date.today() - timedelta(days=3)
    monkeypatch.setattr(recap, "_local_flow_daily", lambda code, days=6: [
        {"date": old, "n": 5, "first_ts": None, "last_ts": None,
         "first_main": None, "last_main": -1e8, "last_chg": None},
    ])
    daily, src, as_of = recap._flow_daily_merged("000333", flow_rows=[])
    assert src == "本地东财" and as_of == old
    p = recap._flow_persistence(daily, source=src, as_of=as_of)
    txt = recap._fmt_flow_persistence(p)
    assert "截至" in txt
