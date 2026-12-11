"""日内顶部雷达测试"""
import pytest

from app.intraday_top import (
    LEVEL_L1,
    LEVEL_L2,
    LEVEL_L3,
    evaluate_bottom_state,
    evaluate_top_state,
    is_high_beta,
    split_last_day,
)
from app.models import KlineData


def bar(hhmm: str, o: float, h: float, l: float, c: float, v: float = 1000.0) -> KlineData:
    return KlineData(date=f"2026-12-04 {hhmm}:00", open=o, high=h, low=l, close=c, volume=v)


def test_l1_l2_l3_sequence():
    """创新高收弱 → 下一根不过高(L1) → 跌破VWAP(L2) → 破早盘低点(L3)。"""
    bars = [
        bar("09:35", 100.0, 100.5, 99.5, 100.4),
        bar("09:40", 100.4, 101.0, 100.0, 100.2),   # 创新高、收在下沿 → 候选
        bar("09:45", 100.2, 100.6, 99.9, 100.0),    # 不过高 → L1
        bar("09:50", 100.0, 100.1, 99.4, 99.5),     # 跌破VWAP → L2
        bar("09:55", 99.4, 99.6, 99.0, 99.1),       # 破早盘低点 → L3
    ]
    st = evaluate_top_state("399006", "创业板指", bars, applicable=True)
    assert st is not None
    assert st.level == LEVEL_L3
    assert st.l1 is not None and st.l1.level == LEVEL_L1
    assert st.l1.time == "09:45"
    assert st.l2 is not None and st.l2.time == "09:50"
    assert st.l3 is not None and st.l3.time == "09:55"
    assert st.day_high == pytest.approx(101.0)


def test_new_high_invalidates_candidate():
    """候选高点被后续新高突破 → 旧判断作废，重新武装。"""
    bars = [
        bar("09:35", 100.0, 100.2, 99.5, 100.0),
        bar("09:40", 100.0, 101.0, 99.8, 100.1),    # 创新高但收在下沿 → 候选
        bar("09:45", 100.1, 101.5, 100.0, 101.4),   # 再创新高 → 旧候选作废
        bar("09:50", 101.4, 101.6, 101.0, 101.1),   # 新高收在下沿 → 新候选
        bar("09:55", 101.1, 101.2, 100.8, 100.9),   # 不过高 → L1
        bar("10:00", 100.9, 101.0, 100.2, 100.3),
        bar("10:05", 100.3, 100.4, 99.9, 100.0),
    ]
    st = evaluate_top_state("399006", "创业板指", bars, applicable=True)
    assert st is not None
    assert st.l1 is not None
    assert st.l1.time == "09:55"
    assert st.day_high == pytest.approx(101.6)


def test_no_signal_in_strong_uptrend():
    """连续收在高位的单边上涨不应触发 L1。"""
    bars = [
        bar("09:35", 100.0, 100.5, 99.8, 100.4),
        bar("09:40", 100.4, 101.0, 100.2, 100.9),
        bar("09:45", 100.9, 101.5, 100.7, 101.4),
        bar("09:50", 101.4, 102.0, 101.2, 101.9),
        bar("09:55", 101.9, 102.5, 101.7, 102.4),
        bar("10:00", 102.4, 103.0, 102.2, 102.9),
    ]
    st = evaluate_top_state("399006", "创业板指", bars, applicable=True)
    assert st is not None
    assert st.level == ""


def test_insufficient_bars():
    bars = [bar("09:35", 100, 100.5, 99.5, 100) for _ in range(3)]
    assert evaluate_top_state("399006", "创业板指", bars, applicable=True) is None


def test_is_high_beta_gating():
    assert is_high_beta("399006", "创业板指") is True
    assert is_high_beta("000852", "中证1000") is True
    assert is_high_beta("000688", "科创50") is True
    assert is_high_beta("300442", "润泽科技") is True
    assert is_high_beta("688213", "思特威") is True
    assert is_high_beta("512480", "半导体ETF") is True
    assert is_high_beta("512890", "红利低波") is False
    assert is_high_beta("512700", "银行基金") is False
    assert is_high_beta("000016", "上证50") is False


def test_split_last_day():
    prev = [KlineData(date="2026-12-03 15:00:00", open=1, high=1, low=1, close=1, volume=1)]
    today = [bar("09:35", 100, 100, 100, 100)]
    t, p = split_last_day(prev + today)
    assert len(t) == 1 and len(p) == 1


def _prev_close_bar(close: float) -> KlineData:
    return KlineData(date="2026-12-03 15:00:00", open=close, high=close, low=close,
                     close=close, volume=1000.0)


def test_bottom_b1_b2_b3_sequence():
    """探底回升 B1 → 站上VWAP B2 → 突破早盘高点 B3。"""
    bars = [
        _prev_close_bar(101.0),
        bar("09:35", 101.0, 101.2, 100.5, 100.8),
        bar("09:40", 100.8, 101.0, 100.0, 100.1),   # 新低但收在下沿，不作候选
        bar("09:45", 100.1, 100.2, 99.0, 100.0),    # 新低 99.0，收在上沿 → 候选
        bar("09:50", 100.0, 100.6, 99.5, 100.5),    # 不再新低 → B1
        bar("09:55", 100.5, 100.9, 100.4, 100.8),   # 站上 VWAP → B2
        bar("10:00", 100.8, 101.4, 100.7, 101.3),   # 突破早盘高点 101.2 → B3
    ]
    st = evaluate_bottom_state("399006", "创业板指", bars, applicable=True)
    assert st is not None
    assert st.b1 is not None and st.b1.time == "09:50"
    assert st.b2 is not None and st.b2.time == "09:55"
    assert st.b3 is not None and st.b3.time == "10:00"
    assert st.level == "B3"


def test_bottom_failed_b1_invalidated():
    """B1 触发后价格跌回 B1 价下方 0.2% → 反弹证伪，信号清空。"""
    bars = [
        _prev_close_bar(101.0),
        bar("09:35", 101.0, 101.1, 100.0, 100.2),
        bar("09:40", 100.2, 100.3, 99.0, 99.2),
        bar("09:45", 99.2, 99.9, 98.8, 99.7),      # 候选
        bar("09:50", 99.7, 99.9, 99.4, 99.8),      # B1
        bar("09:55", 99.8, 99.8, 98.9, 99.0),      # 跌回 B1 价下方 → 证伪
    ]
    st = evaluate_bottom_state("399006", "创业板指", bars, applicable=True)
    assert st is not None
    assert st.level == ""


def test_bottom_space_metrics():
    """B2 时向上空间/盈亏比：到昨收 1.7%、止损 1.1% → 空间充足。"""
    bars = [
        _prev_close_bar(104.0),
        bar("09:35", 100.5, 103.5, 100.0, 101.2),
        bar("09:40", 101.2, 101.4, 100.0, 100.2),
        bar("09:45", 100.2, 100.3, 100.0, 100.2),   # 候选，低点 100.0
        bar("09:50", 100.2, 101.0, 100.1, 100.9),   # B1（收上 VWAP）
        bar("09:55", 100.9, 101.2, 100.8, 101.1),   # B2
    ]
    st = evaluate_bottom_state("300661", "圣邦股份", bars, applicable=True)
    assert st is not None
    assert st.level == "B2"
    assert st.upside_pct is not None and st.upside_pct > 1.5
    assert st.rr is not None and st.rr > 1.5
    assert st.space_ok is True


def test_sector_proxy_mapping():
    from app.sector_proxy import etf_name_sector, industry_sector, proxy_etf

    assert etf_name_sector("芯片基金") == "半导体"
    assert etf_name_sector("科创创新药") == "医药"   # 医药规则优先于科创
    assert etf_name_sector("红利低波") == "红利"
    assert industry_sector("半导体") == "半导体"
    assert industry_sector("通信设备") == "通信"
    assert proxy_etf("半导体") == ("512480", "SH", "半导体ETF")


def test_build_context_warnings():
    """大盘 L3 + 行业代理 L2 → 对未触发的高β持仓给出背景传导。"""
    from app.intraday_top import TopState, build_context_warnings

    states = {
        "000852": TopState(code="000852", name="中证1000", applicable=True,
                           level="L3", price=6070.0, time="10:30"),
        "512480": TopState(code="512480", name="半导体ETF", applicable=True,
                           level="L2", price=0.857, time="10:20"),
    }
    ctx = build_context_warnings(states, [("159801", "芯片基金")])
    assert len(ctx) == 1
    w = ctx[0]
    assert w.market_level == "L3"
    assert w.sector == "半导体"
    assert w.sector_level == "L2"
    assert w.upstream_level == "L3"

    # 自身已到 L3 → 不再重复提示
    states["159801"] = TopState(code="159801", name="芯片基金", applicable=True,
                                level="L3", price=0.895, time="10:35")
    assert build_context_warnings(states, [("159801", "芯片基金")]) == []


def test_should_alert_escalation():
    from app.intraday_top import should_alert

    assert should_alert("", "L1") is True
    assert should_alert("L1", "L2") is True
    assert should_alert("L2", "L3") is True
    assert should_alert("L2", "L2") is False
    assert should_alert("L3", "L2") is False


def test_min5_write_replaces_partial_bar(tmp_path, monkeypatch):
    """盘中写入的半截 bar 必须被后续完整 bar 覆盖（回归：INSERT OR IGNORE 冻结残缺数据）。"""
    pytest.importorskip("duckdb")
    from app import min5_local

    monkeypatch.setenv("MIN5_DB_PATH", str(tmp_path / "min5_test.duckdb"))
    partial = KlineData(date="2026-12-04 09:50:00", open=100, high=101, low=100, close=100.2, volume=10)
    full = KlineData(date="2026-12-04 09:50:00", open=100, high=101, low=99, close=99.1, volume=20)

    min5_local.write("399006", "SZ", [partial])
    min5_local.write("399006", "SZ", [full])
    rows = min5_local.read_history("399006", "SZ")
    assert rows and len(rows) == 1
    assert rows[0].low == pytest.approx(99)
    assert rows[0].close == pytest.approx(99.1)
    assert rows[0].volume == pytest.approx(20)


def test_min5_freshness_requires_latest_completed_bar(tmp_path, monkeypatch):
    """回归：开盘只落过一根 09:35 bar 时，09:41 不能再判为新鲜，必须让调用方走远端补数。

    旧实现按「最后 bar 距 now < 8 分钟」判新鲜，09:41 距 09:35 才 6 分钟 → 缓存被误判新鲜，
    scan_intraday_top 盘中一直只读到 1 根 bar，顶部/底部雷达全部无输出。
    """
    pytest.importorskip("duckdb")
    import datetime as _dt
    from types import SimpleNamespace

    from app import min5_local

    monkeypatch.setenv("MIN5_DB_PATH", str(tmp_path / "min5_fresh.duckdb"))

    class FakeDate(_dt.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 11)

    class FakeDatetime(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 11, 9, 41, 0)

    monkeypatch.setattr(
        min5_local,
        "datetime",
        SimpleNamespace(datetime=FakeDatetime, date=FakeDate, timedelta=_dt.timedelta),
    )

    first = KlineData(date="2026-12-11 09:35:00", open=1.0, high=1.01, low=0.99, close=1.0, volume=10)
    min5_local.write("588200", "SH", [first])
    assert min5_local.try_read_fresh("588200", "SH") is None  # 落后一根 → 强制远端

    second = KlineData(date="2026-12-11 09:40:00", open=1.0, high=1.01, low=0.99, close=1.0, volume=10)
    min5_local.write("588200", "SH", [second])
    assert min5_local.try_read_fresh("588200", "SH") is not None  # 覆盖到 09:40 → 可用
