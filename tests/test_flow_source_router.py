"""当日资金流主源路由（app.flow_source_router）测试：粘性主源 + 滞回降级。"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from app.flow_source_router import FlowSourceRouter
from app.intraday_store import pick_day_source
from app.models import FundFlowDetail


class _Clock:
    def __init__(self, d: date):
        self.d = d

    def __call__(self):
        return self.d


def test_default_state_is_eastmoney(tmp_path):
    r = FlowSourceRouter(state_path=tmp_path / "s.json", today_fn=_Clock(date(2026, 12, 16)))
    assert r.is_eastmoney_demoted() is False
    assert r.rt_primary() == "eastmoney"
    assert r.series_primary() == "eastmoney"
    assert r.preferred_series_source() is None


def test_failure_streak_hysteresis_and_success_resets(tmp_path):
    r = FlowSourceRouter(state_path=tmp_path / "s.json", fail_threshold=3,
                         today_fn=_Clock(date(2026, 12, 16)))
    assert r.record_eastmoney_failure() is False   # streak 1
    assert r.record_eastmoney_failure() is False   # streak 2
    assert r.is_eastmoney_demoted() is False
    r.record_eastmoney_success()                   # 清零
    assert r.state()["eastmoney_fail_streak"] == 0
    assert r.record_eastmoney_failure() is False   # streak 1
    assert r.record_eastmoney_failure() is False   # streak 2
    assert r.is_eastmoney_demoted() is False
    assert r.record_eastmoney_failure() is True    # streak 3 → 降级
    assert r.is_eastmoney_demoted() is True
    assert r.rt_primary() == "sina_rt"
    assert r.series_primary() == "tencent_tick"
    assert r.preferred_series_source() == "tencent_tick"
    st = r.state()
    assert st["demoted_at"] and st["log"] and st["log"][-1]["from"] == "eastmoney"


def test_demotion_is_sticky_and_persisted(tmp_path):
    path = tmp_path / "s.json"
    r = FlowSourceRouter(state_path=path, fail_threshold=2, today_fn=_Clock(date(2026, 12, 16)))
    r.record_eastmoney_failure()
    r.record_eastmoney_failure()  # demote
    # 降级后成功也不回切；再失败也不重复记录
    r.record_eastmoney_success()
    assert r.is_eastmoney_demoted() is True
    assert r.record_eastmoney_failure() is False
    # 新实例读同一文件：状态一致
    r2 = FlowSourceRouter(state_path=path, fail_threshold=2, today_fn=_Clock(date(2026, 12, 16)))
    assert r2.is_eastmoney_demoted() is True
    assert r2.series_primary() == "tencent_tick"


def test_new_day_resets_and_archives_history(tmp_path):
    path = tmp_path / "s.json"
    clock = _Clock(date(2026, 12, 16))
    r = FlowSourceRouter(state_path=path, fail_threshold=1, today_fn=clock)
    r.record_eastmoney_failure()  # 当天降级
    assert r.is_eastmoney_demoted() is True

    clock.d = date(2026, 12, 17)  # 跨日
    assert r.is_eastmoney_demoted() is False
    assert r.rt_primary() == "eastmoney"
    assert r.series_primary() == "eastmoney"
    assert r.preferred_series_source() is None
    # 旧交易日归档，可回查当日主源
    hist = r.history_for(date(2026, 12, 16))
    assert hist and hist["eastmoney_demoted"] is True
    assert hist["series_primary"] == "tencent_tick"
    assert r.is_eastmoney_demoted(date(2026, 12, 16)) is True
    assert r.preferred_series_source(date(2026, 12, 16)) == "tencent_tick"
    # 落盘后新实例也能读到历史
    r2 = FlowSourceRouter(state_path=path, fail_threshold=1, today_fn=clock)
    assert r2.history_for(date(2026, 12, 16))["eastmoney_demoted"] is True


# ---------------------------------------------------------------- 读取端认主源


def _make_db(path):
    import duckdb

    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE fund_flow_intraday (code VARCHAR, name VARCHAR, ts TIMESTAMP, "
        "main_net DOUBLE, super_large_net DOUBLE, large_net DOUBLE, medium_net DOUBLE, "
        "small_net DOUBLE, source VARCHAR, change_pct DOUBLE)"
    )
    return con


def test_pick_day_source_prefers_locked_primary(tmp_path):
    db = tmp_path / "ff.duckdb"
    con = _make_db(db)
    rows = []
    # eastmoney 5 分钟（更多），tencent_tick 只有 2 分钟
    for i in range(5):
        rows.append(("588200", "x", datetime(2026, 12, 16, 9, 31 + i), 1.0, 0.5, 0.5, 0.0, 0.0, "eastmoney", None))
    for i in range(2):
        rows.append(("588200", "x", datetime(2026, 12, 16, 9, 40 + i), 2.0, 1.0, 1.0, 0.0, 0.0, "tencent_tick", None))
    con.executemany("INSERT INTO fund_flow_intraday VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    con.close()

    d = date(2026, 12, 16)
    # 无主源偏好时：取分钟数最多的 eastmoney
    assert pick_day_source("588200", d, db_path=db) == "eastmoney"
    # 当日主源已降级锁 tencent_tick：即使分钟数少也用它（粘性主源）
    assert pick_day_source("588200", d, db_path=db,
                           preferred_source="tencent_tick") == "tencent_tick"
    # 偏好的源没有行时退回完整性规则
    assert pick_day_source("588200", d, db_path=db,
                           preferred_source="sina_rt") == "eastmoney"


# ---------------------------------------------------------------- 盯盘 _refresh_flow 粘性切换


def test_watcher_refresh_flow_sticky_demotion(tmp_path):
    from app import data_fetcher as df

    router = FlowSourceRouter(state_path=tmp_path / "s.json", fail_threshold=3,
                              today_fn=_Clock(date(2026, 12, 16)))
    items = [SimpleNamespace(code=c, market="SH", name=c) for c in
             ("588200", "588710", "512480", "159801")]
    cache = df.BackgroundDataCache(items)
    sina_calls = []
    em_calls = []

    def fake_em(code, market="SH", retries=0, timeout=8.0):
        em_calls.append(code)
        return None  # 东财被封

    def fake_sina(code, market="SH"):
        sina_calls.append(code)
        return FundFlowDetail(main_net=1.0, source="sina_rt")

    with patch.object(df, "get_flow_router", return_value=router), \
         patch.object(df, "fetch_fund_flow_intraday_series", side_effect=fake_em), \
         patch.object(df, "_fetch_fund_flow_sina_realtime", side_effect=fake_sina), \
         patch("app.intraday_store.write_snapshot"), \
         patch.object(df.time, "sleep"):
        cache._refresh_flow()
        # 前 3 只连续东财失败 → 第 3 只触发降级；第 3、4 只立刻改用新浪
        assert router.is_eastmoney_demoted() is True
        assert sina_calls == ["512480", "159801"]
        assert cache.get_data("512480")["fund_flow"].source == "sina_rt"
        assert cache.get_data("159801")["fund_flow"].source == "sina_rt"
        assert cache.get_data("588200").get("fund_flow") is None  # 未达阈值前跳过，不抖动

        # 再次刷新：粘性主源已降级 → 4 只全部走新浪，不再探测东财
        em_calls.clear()
        sina_calls.clear()
        cache._refresh_flow()
        assert em_calls == []
        assert sorted(sina_calls) == sorted(["588200", "588710", "512480", "159801"])

        # 次日重置后恢复东财主源
        router._today_fn = _Clock(date(2026, 12, 17))
        assert router.is_eastmoney_demoted() is False
