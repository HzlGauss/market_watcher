"""app.flow_shape（分时资金路径公共模块）测试。"""
from __future__ import annotations

from datetime import date, datetime

import pytest

from app import flow_shape as FS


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


def _day_series(start="09:31", end="15:00", step_min=5, fn=None):
    """按 step 分钟生成一段分钟序列；fn(i, hm_min) -> main。"""
    t0 = datetime.fromisoformat(f"2026-12-15T{start}:00")
    t1 = datetime.fromisoformat(f"2026-12-15T{end}:00")
    out, i = [], 0
    t = t0
    while t <= t1:
        hm = t.hour * 60 + t.minute
        if not (11 * 60 + 30 < hm < 13 * 60):  # 跳过午休不交易时段
            out.append({
                "ts": t, "main": float(fn(i, hm)),
                "super_large": None, "large": None, "medium": None,
                "small": None, "change_pct": None,
            })
            i += 1
        from datetime import timedelta
        t = t + timedelta(minutes=step_min)
    return out


# ---------------------------------------------------------------- normalize / read


def test_normalize_accepts_both_formats_and_dedupes():
    rows = [
        {"ts": datetime(2026, 12, 15, 9, 31, 5), "main_net": 1.0, "super_large_net": 0.6,
         "large_net": 0.4, "medium_net": 0.0, "small_net": 0.0},
        {"ts": datetime(2026, 12, 15, 9, 31, 45), "main_net": 2.0, "super_large_net": 1.2,
         "large_net": 0.8, "medium_net": 0.0, "small_net": 0.0},  # 同分钟更晚 -> 覆盖
        {"ts": datetime(2026, 12, 15, 9, 32), "main": 3.0, "super_large": 1.5,
         "large": 1.5, "medium": 0.0, "small": 0.0},
        {"ts": None, "main": 9.0},
    ]
    out = FS.normalize_series(rows)
    assert [r["main"] for r in out] == [2.0, 3.0]
    assert out[0]["super_large"] == 1.2 and out[1]["large"] == 1.5


def test_read_series_filters_complete_and_dedupe(tmp_path):
    import duckdb

    db = tmp_path / "fund_flow_intraday.duckdb"
    con = duckdb.connect(str(db))
    con.execute(
        "CREATE TABLE fund_flow_intraday (code VARCHAR, name VARCHAR, ts TIMESTAMP, "
        "main_net DOUBLE, super_large_net DOUBLE, large_net DOUBLE, medium_net DOUBLE, "
        "small_net DOUBLE, change_pct DOUBLE)"
    )
    rows = [
        ("588710", "x", datetime(2026, 12, 15, 9, 31, 5), 1.0, 1.0, 0.0, 0.0, 0.0, None),
        ("588710", "x", datetime(2026, 12, 15, 9, 31, 40), 2.0, 2.0, 0.0, 0.0, 0.0, None),
        ("588710", "x", datetime(2026, 12, 15, 9, 32, 0), 3.0, 3.0, 0.0, 0.0, 0.0, None),
        ("588710", "x", datetime(2026, 12, 15, 15, 12), 9.0, 9.0, None, None, None, None),  # 残缺
        ("588710", "x", datetime(2026, 12, 14, 14, 0), 7.0, 7.0, 0.0, 0.0, 0.0, None),     # 非当天
        ("000333", "y", datetime(2026, 12, 15, 9, 31), 5.0, 5.0, 0.0, 0.0, 0.0, None),     # 其他代码
    ]
    con.executemany("INSERT INTO fund_flow_intraday VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.close()

    got = FS.read_series("588710", date(2026, 12, 15), db_path=db)
    assert [g["main"] for g in got] == [2.0, 3.0]
    assert [g["ts"].minute for g in got] == [31, 32]
    assert FS.read_series("999999", date(2026, 12, 15), db_path=db) == []


# ---------------------------------------------------------------- compute_shape


def test_compute_shape_core_fields():
    series = [
        _pt("09:31", 0), _pt("10:00", 100), _pt("11:30", 50),
        _pt("13:30", -20), _pt("14:30", 30), _pt("15:00", 40),
    ]
    s = FS.compute_shape(series, session="close")
    assert s["n"] == 6
    assert s["peak"] == 100 and s["peak_giveback"] == pytest.approx(0.6)
    assert s["trough"] == -20 and s["trough_recovery"] == pytest.approx(3.0)
    assert s["am_delta"] == pytest.approx(50)
    assert s["pm_delta"] == pytest.approx(-10)
    assert s["tail_delta"] == pytest.approx(10)
    assert s["last30_delta"] == pytest.approx(10)
    assert s["turns"] == 2
    assert s["first_turn"] is not None and s["first_turn"][1] == "流入→流出"
    assert s["reliable"] is False and s["coverage"] == "不完整"


def test_compute_shape_reliable_per_session():
    flat = _day_series(step_min=1, fn=lambda i, hm: 0)
    # 改成逐点递增，保证数据形似真实
    series = [dict(p, main=float(i)) for i, p in enumerate(flat)]

    close_shape = FS.compute_shape(series, session="close")
    assert close_shape["reliable"] is True and close_shape["coverage"] == "尾盘覆盖"

    noon_series = [p for p in series if p["ts"].hour < 12 or (p["ts"].hour == 11)]
    noon_shape = FS.compute_shape(noon_series, session="noon")
    assert noon_shape["reliable"] is True and noon_shape["coverage"] == "上午覆盖"

    early = [p for p in series if p["ts"].strftime("%H:%M") <= "14:00"]
    s_close = FS.compute_shape(early, session="close")
    assert s_close["reliable"] is False and s_close["coverage"] == "不完整"
    s_intraday = FS.compute_shape(early, session="intraday")
    assert s_intraday["reliable"] is True and s_intraday["coverage"] == "盘中覆盖"


def test_compute_shape_super_vs_large_and_price_flow():
    series = [_pt("09:31", 0, sup=0, lrg=0), _pt("15:00", 50, sup=3e8, lrg=-2.5e8)]
    assert FS.compute_shape(series, session="close")["super_small_tag"] == "超大单买·大单卖"

    base = datetime(2026, 12, 15, 9, 31)
    from datetime import timedelta
    rising = [
        {"ts": base + timedelta(minutes=i), "main": float(i) * 1e6,
         "super_large": None, "large": None, "medium": None, "small": None,
         "change_pct": i * 0.01}
        for i in range(35)
    ]
    s = FS.compute_shape(rising, session="intraday")
    assert s["up_flow"] is not None
    assert s["price_flow_tag"] in ("价流同步", "拉升时主力净卖(派发)", "")


def test_compute_shape_empty():
    assert FS.compute_shape([], session="close") == {}
    assert FS.compute_shape([_pt("09:31", 1)], session="close") == {}


# ---------------------------------------------------------------- classify


def _shape(**kw):
    base = {
        "reliable": True, "session": "close", "coverage": "尾盘覆盖",
        "first_main": 0.0, "last_main": 0.0, "peak": None, "trough": None,
        "peak_giveback": None, "trough_recovery": None,
        "tail_delta": 0.0, "last30_delta": None, "turns": 0, "first_turn": None,
    }
    base.update(kw)
    return base


def test_classify_distribution():
    s = _shape(peak=5e8, trough=5e7, last_main=1e8, peak_giveback=0.8, tail_delta=-5e7)
    sig = FS.classify_shape_signal(s, today_main=1e8)
    assert sig[0] == "偏空" and "冲高派发" in sig[1]


def test_classify_tail_flip():
    s = _shape(peak=1e8, trough=-3e8, last_main=5e7, trough_recovery=1.17, tail_delta=2e7)
    sig = FS.classify_shape_signal(s, today_main=5e7)
    assert sig[0] == "偏多" and "尾盘翻正" in sig[1]


def test_classify_tail_recovery_not_positive():
    s = _shape(peak=-1e7, trough=-1e8, last_main=-4e7, trough_recovery=0.6, tail_delta=1e7)
    sig = FS.classify_shape_signal(s, today_main=-4e7)
    assert sig[0] == "中性" and "尾盘回流" in sig[1]


def test_classify_outflow_day_skipped_and_unreliable_skipped():
    s = _shape(peak=4e6, trough=-2e8, last_main=-2e8, peak_giveback=1.02, tail_delta=-5e7)
    assert FS.classify_shape_signal(s, today_main=-2e8) is None
    s2 = _shape(reliable=False, peak=5e8, trough=5e7, last_main=1e8,
                peak_giveback=0.8, tail_delta=-5e7)
    assert FS.classify_shape_signal(s2, today_main=1e8) is None


def test_classify_uses_last30_when_no_tail_delta():
    # 午间/盘中无 tail_delta，用近30分钟流向判断
    s = _shape(session="intraday", coverage="盘中覆盖", tail_delta=None, last30_delta=-5e7,
               peak=5e8, trough=5e7, last_main=1e8, peak_giveback=0.8)
    sig = FS.classify_shape_signal(s, today_main=1e8)
    assert sig and sig[0] == "偏空"


# ---------------------------------------------------------------- format / session


def test_format_shape_and_short():
    series = [
        _pt("09:31", 0), _pt("10:00", 100), _pt("11:30", 50),
        _pt("13:30", -20), _pt("14:30", 30), _pt("15:00", 40),
    ]
    txt = FS.format_shape(FS.compute_shape(series, session="close"))
    assert "6点 09:31→15:00·不完整" in txt
    assert "上午+50元 下午-10元" in txt
    assert "峰值+100元@10:00" in txt and "回吐60%" in txt
    assert "低点-20元@13:30" in txt and "收盘翻正·全回补" in txt
    assert "尾盘14:30后+10元" in txt
    assert "翻向2次" in txt

    short = FS.format_shape_short(FS.compute_shape(series, session="close"))
    assert "尾盘" in short and "不完整" in short


def test_format_shape_noon_uses_last30():
    flat = _day_series(step_min=1, fn=lambda i, hm: 1e6 * i)
    noon_series = [p for p in flat if p["ts"].hour < 12 or p["ts"].hour == 11]
    s = FS.compute_shape(noon_series, session="noon")
    txt = FS.format_shape(s)
    assert "上午覆盖" in txt and "近30分钟" in txt and "下午" not in txt


def test_guess_session():
    assert FS.guess_session(datetime(2026, 12, 15, 15, 0), now=datetime(2026, 12, 15, 15, 5)) == "close"
    assert FS.guess_session(datetime(2026, 12, 15, 14, 0), now=datetime(2026, 12, 15, 16, 0)) == "close"
    assert FS.guess_session(datetime(2026, 12, 15, 11, 30), now=datetime(2026, 12, 15, 12, 10)) == "noon"
    assert FS.guess_session(datetime(2026, 12, 15, 10, 30), now=datetime(2026, 12, 15, 10, 35)) == "intraday"


def test_confirmation_tag():
    dist = _shape(peak=5e8, trough=5e7, last_main=1e8, peak_giveback=0.8,
                  tail_delta=None, last30_delta=-5e7)
    top = FS.confirmation_tag(dist, "top")
    assert top.startswith("✅") and "冲高派发" in top
    assert FS.confirmation_tag(dist, "bottom").startswith(("—", "⚠️"))

    flip = _shape(peak=1e8, trough=-3e8, last_main=5e7, trough_recovery=1.17,
                  tail_delta=None, last30_delta=2e7)
    bottom = FS.confirmation_tag(flip, "bottom")
    assert bottom.startswith("✅") and "翻正回流" in bottom

    partial = _shape(peak=5e8, trough=5e7, last_main=4e8, peak_giveback=0.2,
                     tail_delta=None, last30_delta=-5e7)
    assert FS.confirmation_tag(partial, "top").startswith("⚠️")
    assert FS.confirmation_tag({}, "top") == ""
    assert FS.confirmation_tag(_shape(reliable=False), "top") == "—数据不足"


def test_read_shape_for_proxy_fallback(monkeypatch):
    calls = []

    def fake_read(code, day=None):
        calls.append(code)
        if code == "159949":
            return [{"ts": datetime(2026, 12, 15, 9, 31), "main": 0.0},
                    {"ts": datetime(2026, 12, 15, 9, 32), "main": 1.0}]
        return []

    monkeypatch.setattr(FS, "read_series", fake_read)
    shape = FS.read_shape_for("399006", session="intraday")
    assert calls == ["159949"]
    assert shape["n"] == 2
    assert FS.read_shape_for("000333") == {}   # 无数据 → {}（且只查一次）
