"""closing-recap 分时资金路径（_intraday_flow_shape / _fmt_flow_shape）与方向归类测试。"""
from __future__ import annotations

import importlib.util
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "closing-recap" / "recap_holdings.py"


@pytest.fixture(scope="module")
def recap():
    spec = importlib.util.spec_from_file_location("recap_holdings_flow_shape_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pt(hm: str, main: float, *, chg=None, sup=None, lrg=None, small=None, day="2026-12-15"):
    h, m = map(int, hm.split(":"))
    return {
        "ts": datetime.fromisoformat(f"{day}T{h:02d}:{m:02d}:00"),
        "main": float(main),
        "super_large": sup,
        "large": lrg,
        "medium": None,
        "small": small,
        "change_pct": chg,
    }


def _stage(name="主升浪", trend="多头", volume="平量", fund="主力净流入"):
    return SimpleNamespace(
        stage=name, confidence=80, trend_axis=trend, volume_axis=volume,
        fund_axis=fund, momentum_axis="强", reasons=[],
    )


def _box(pos=50.0):
    return SimpleNamespace(pos_pct=pos)


# ---------------------------------------------------------------- 路径特征


def test_shape_core_fields(recap):
    series = [
        _pt("09:31", 0),
        _pt("10:00", 100),
        _pt("11:30", 50),
        _pt("13:30", -20),
        _pt("14:30", 30),
        _pt("15:00", 40),
    ]
    s = recap._intraday_flow_shape(series)
    assert s["n"] == 6
    assert s["first_main"] == 0 and s["last_main"] == 40
    assert s["peak"] == 100 and s["peak_ts"].strftime("%H:%M") == "10:00"
    assert s["trough"] == -20 and s["trough_ts"].strftime("%H:%M") == "13:30"
    assert s["peak_giveback"] == pytest.approx(0.6)
    assert s["trough_recovery"] == pytest.approx(3.0)
    assert s["am_delta"] == pytest.approx(50)
    assert s["pm_delta"] == pytest.approx(-10)
    assert s["tail_delta"] == pytest.approx(10)
    assert s["turns"] == 2          # 13:30 翻负、14:30 翻正
    assert s["reliable"] is False   # 点数不足


def test_shape_reliable_requires_tail_coverage(recap):
    series = [_pt(f"{h:02d}:{m:02d}", i) for i, (h, m) in enumerate(
        [(9, 31)] + [(h, m) for h in range(10, 15) for m in range(0, 60, 5)] + [(15, 0)], 1)]
    s = recap._intraday_flow_shape(series)
    assert s["n"] >= 60 and s["reliable"] is True
    # 同样点数但只到 14:00：不算尾盘覆盖
    partial = [p for p in series if p["ts"].strftime("%H:%M") <= "14:00"]
    s2 = recap._intraday_flow_shape(partial)
    assert s2["reliable"] is False


def test_shape_super_vs_large_tag(recap):
    series = [
        _pt("09:31", 0, sup=0, lrg=0),
        _pt("15:00", 50, sup=3e8, lrg=-2.5e8),
    ]
    s = recap._intraday_flow_shape(series)
    assert s["super_small_tag"] == "超大单买·大单卖"


def test_shape_price_flow_sync(recap):
    base = datetime(2026, 12, 15, 9, 31)
    series = []
    for i in range(35):
        series.append({
            "ts": base + timedelta(minutes=i),
            "main": float(i) * 1e6, "super_large": None, "large": None,
            "medium": None, "small": None, "change_pct": i * 0.01,
        })
    s = recap._intraday_flow_shape(series)
    assert s["up_flow"] is not None
    assert s["price_flow_tag"] in ("价流同步", "拉升时主力净卖(派发)", "")


def test_shape_empty_or_single(recap):
    assert recap._intraday_flow_shape([]) == {}
    assert recap._intraday_flow_shape([_pt("09:31", 1)]) == {}


def test_fmt_flow_shape(recap):
    series = [
        _pt("09:31", 0),
        _pt("10:00", 100),
        _pt("11:30", 50),
        _pt("13:30", -20),
        _pt("14:30", 30),
        _pt("15:00", 40),
    ]
    txt = recap._fmt_flow_shape(recap._intraday_flow_shape(series))
    assert "6点 09:31→15:00·不完整" in txt
    assert "上午+50元 下午-10元" in txt
    assert "峰值+100元@10:00" in txt
    assert "回吐60%" in txt
    assert "低点-20元@13:30" in txt
    assert "收盘翻正·全回补" in txt
    assert "尾盘14:30后+10元" in txt
    assert "翻向2次" in txt


# ---------------------------------------------------------------- 方向归类


def _shape(**kw):
    base = {
        "reliable": True, "first_main": 0.0, "last_main": 0.0,
        "peak": None, "trough": None, "peak_giveback": None, "trough_recovery": None,
        "tail_delta": 0.0, "turns": 0,
    }
    base.update(kw)
    return base


def test_classify_intraday_distribution(recap):
    # 全天主力仍净流入，但峰值回吐 80%、尾盘仍在流出 → 冲高派发（偏空）
    flow = {
        "today_main": 1e8, "consec": 1, "consec_sign": 1,
        "shape": _shape(peak=5e8, trough=5e7, last_main=1e8, peak_giveback=0.8, tail_delta=-5e7),
    }
    d, why = recap._classify_intent(_stage(), _box(), flow, chg=1.2)
    assert d == "偏空" and "冲高派发" in why


def test_classify_tail_flip_to_positive(recap):
    # 早盘深跌、尾盘翻正 + 尾盘流入 → 偏多「尾盘翻正」
    flow = {
        "today_main": 5e7, "consec": 1, "consec_sign": 1,
        "shape": _shape(peak=1e8, trough=-3e8, last_main=5e7, trough_recovery=1.17, tail_delta=2e7),
    }
    d, why = recap._classify_intent(_stage(), _box(), flow, chg=0.5)
    assert d == "偏多" and "尾盘翻正" in why


def test_classify_outflow_day_not_misread_as_distribution(recap):
    # 全天单边流出，开盘只有一点正流入（peak 远小于 |trough|）→ 不能判「冲高派发」
    flow = {
        "today_main": -2e8, "consec": 3, "consec_sign": -1,
        "shape": _shape(peak=4e6, trough=-2e8, last_main=-2e8, peak_giveback=1.02, tail_delta=-5e7),
    }
    d, why = recap._classify_intent(_stage("下跌期", "-", "-", "主力净流出"), _box(50), flow, chg=-1.5)
    assert "冲高派发" not in why
    assert d == "偏空"


def test_classify_tail_recovery_not_yet_positive(recap):
    flow = {
        "today_main": -4e7, "consec": 2, "consec_sign": -1,
        "shape": _shape(peak=-1e7, trough=-1e8, last_main=-4e7, trough_recovery=0.6, tail_delta=1e7),
    }
    d, why = recap._classify_intent(_stage("下跌期", "-", "-", "主力净流出"), _box(50), flow, chg=-0.5)
    assert d == "中性" and "尾盘回流" in why


def test_classify_ignores_unreliable_shape(recap):
    flow = {
        "today_main": 1e8, "consec": 1, "consec_sign": 1,
        "shape": _shape(reliable=False, peak=5e8, trough=5e7, last_main=1e8,
                        peak_giveback=0.8, tail_delta=-5e7),
    }
    d, why = recap._classify_intent(_stage("主升浪"), _box(50), flow, chg=1.2)
    assert "冲高派发" not in why
    assert d == "中性"


# ---------------------------------------------------------------- 本地分钟序列读取


def test_local_flow_series_filters_and_dedupes(recap, tmp_path, monkeypatch):
    import duckdb

    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "fund_flow_intraday.duckdb"
    con = duckdb.connect(str(db))
    con.execute(
        "CREATE TABLE fund_flow_intraday (code VARCHAR, name VARCHAR, ts TIMESTAMP, "
        "main_net DOUBLE, super_large_net DOUBLE, large_net DOUBLE, medium_net DOUBLE, "
        "small_net DOUBLE, change_pct DOUBLE)"
    )
    rows = [
        ("588710", "x", datetime(2026, 12, 15, 9, 31, 5), 1.0, 1.0, 0.0, 0.0, 0.0, None),
        ("588710", "x", datetime(2026, 12, 15, 9, 31, 40), 2.0, 2.0, 0.0, 0.0, 0.0, None),   # 同分钟更晚
        ("588710", "x", datetime(2026, 12, 15, 9, 32, 0), 3.0, 3.0, 0.0, 0.0, 0.0, None),
        ("588710", "x", datetime(2026, 12, 15, 15, 12, 0), 9.0, 9.0, None, None, None, None),  # 残缺快照
        ("588710", "x", datetime(2026, 12, 14, 14, 0, 0), 7.0, 7.0, 0.0, 0.0, 0.0, None),     # 非当天
        ("000333", "y", datetime(2026, 12, 15, 9, 31, 0), 5.0, 5.0, 0.0, 0.0, 0.0, None),     # 其他代码
    ]
    con.executemany(
        "INSERT INTO fund_flow_intraday VALUES (?,?,?,?,?,?,?,?,?)", rows
    )
    con.close()

    monkeypatch.setattr(recap, "_ROOT", tmp_path)
    got = recap._local_flow_series("588710", date(2026, 12, 15))
    assert [g["main"] for g in got] == [2.0, 3.0]
    assert [g["ts"].minute for g in got] == [31, 32]
