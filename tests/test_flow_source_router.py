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
         patch.object(df, "_now", return_value=datetime(2026, 12, 16, 10, 0)), \
         patch.object(df, "_flow_today_ready", return_value=True), \
         patch.object(df, "probe_eastmoney_available", return_value=(True, "ok")), \
         patch.object(df, "fetch_fund_flow_intraday_series", side_effect=fake_em), \
         patch.object(df, "_fetch_fund_flow_sina_realtime", side_effect=fake_sina), \
         patch("app.intraday_store.write_snapshot"), \
         patch.object(df.time, "sleep"):
        cache._refresh_flow()
        assert router.preflight_done() is True
        assert router.state()["preflight_ok"] is True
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


# ---------------------------------------------------------------- 开盘后 pre-flight 探测


def test_preflight_failure_demotes_before_item_loop(tmp_path):
    from app import data_fetcher as df

    router = FlowSourceRouter(state_path=tmp_path / "s.json", fail_threshold=3,
                              today_fn=_Clock(date(2026, 12, 17)))
    items = [SimpleNamespace(code=c, market="SH", name=c) for c in
             ("588200", "588710", "512480", "159801")]
    cache = df.BackgroundDataCache(items)
    sina_calls = []
    em_calls = []

    def fake_em(*a, **k):
        em_calls.append(a)
        return None

    def fake_sina(code, market="SH"):
        sina_calls.append(code)
        return FundFlowDetail(main_net=1.0, source="sina_rt")

    with patch.object(df, "get_flow_router", return_value=router), \
         patch.object(df, "_flow_today_ready", return_value=True), \
         patch.object(df, "probe_eastmoney_available", return_value=(False, "参照 510300 探测失败")), \
         patch.object(df, "fetch_fund_flow_intraday_series", side_effect=fake_em), \
         patch.object(df, "_fetch_fund_flow_sina_realtime", side_effect=fake_sina), \
         patch("app.intraday_store.write_snapshot"), \
         patch.object(df.time, "sleep"):
        cache._refresh_flow(now=datetime(2026, 12, 17, 9, 40))
        st = router.state()
        assert st["eastmoney_demoted"] is True
        assert st["preflight_done"] is True and st["preflight_ok"] is False
        assert "510300" in st["log"][-1]["reason"]
        # pre-flight 失败即降级，逐只东财探测被跳过，全部直接走新浪实时
        assert em_calls == []
        assert sorted(sina_calls) == sorted(["588200", "588710", "512480", "159801"])


def test_preflight_success_keeps_eastmoney_until_item_failures(tmp_path):
    from app import data_fetcher as df

    router = FlowSourceRouter(state_path=tmp_path / "s.json", fail_threshold=3,
                              today_fn=_Clock(date(2026, 12, 17)))
    items = [SimpleNamespace(code=c, market="SH", name=c) for c in ("588200",)]
    cache = df.BackgroundDataCache(items)

    mock_series = [{"ts": datetime(2026, 12, 17, 9, 40), "main": 1e7, "small": -1e6,
                    "medium": -2e6, "large": 3e6, "super_large": 7e6,
                    "main_pct": 1.0, "small_pct": -0.1, "medium_pct": -0.2,
                    "large_pct": 0.3, "super_large_pct": 0.7}]

    with patch.object(df, "get_flow_router", return_value=router), \
         patch.object(df, "_flow_today_ready", return_value=True), \
         patch.object(df, "probe_eastmoney_available", return_value=(True, "ok")), \
         patch.object(df, "fetch_fund_flow_intraday_series", return_value=mock_series), \
         patch("app.intraday_store.write_series"), \
         patch.object(df.time, "sleep"):
        cache._refresh_flow(now=datetime(2026, 12, 17, 9, 40))
        st = router.state()
        assert st["eastmoney_demoted"] is False
        assert st["preflight_done"] is True and st["preflight_ok"] is True
        assert cache.get_data("588200")["fund_flow"].main_net == 1e7


def test_preflight_skipped_before_open_gate(tmp_path):
    from app import data_fetcher as df

    router = FlowSourceRouter(state_path=tmp_path / "s.json", fail_threshold=3,
                              today_fn=_Clock(date(2026, 12, 17)))
    items = [SimpleNamespace(code="588200", market="SH", name="x")]
    cache = df.BackgroundDataCache(items)
    with patch.object(df, "get_flow_router", return_value=router), \
         patch.object(df, "_flow_today_ready", return_value=True), \
         patch.object(df, "probe_eastmoney_available") as probe, \
         patch.object(df, "fetch_fund_flow_intraday_series") as em:
        cache._refresh_flow(now=datetime(2026, 12, 17, 9, 23))
        assert probe.call_count == 0 and em.call_count == 0
        assert router.is_eastmoney_demoted() is False
        assert router.preflight_done() is False


def test_router_preflight_state_persisted_and_reloaded(tmp_path):
    path = tmp_path / "s.json"
    r = FlowSourceRouter(state_path=path, fail_threshold=3,
                         today_fn=_Clock(date(2026, 12, 17)))
    assert r.preflight_done() is False
    newly = r.mark_preflight(False, detail="探测失败")
    assert newly is True and r.preflight_done() is True
    r2 = FlowSourceRouter(state_path=path, fail_threshold=3,
                          today_fn=_Clock(date(2026, 12, 17)))
    assert r2.is_eastmoney_demoted() is True
    assert r2.state()["preflight_ok"] is False
    # 多进程：r 内存里已降级；r3 从磁盘读到的状态一致
    r3 = FlowSourceRouter(state_path=path, fail_threshold=3,
                          today_fn=_Clock(date(2026, 12, 17)))
    assert r3.rt_primary() == "sina_rt"
    assert r3.preflight_done() is True


def test_router_sees_other_process_demotion_without_restart(tmp_path):
    """另一个进程写盘降级后，已加载内存状态的实例应能同步看到（只读端不用重启）。"""
    path = tmp_path / "s.json"
    a = FlowSourceRouter(state_path=path, fail_threshold=3,
                         today_fn=_Clock(date(2026, 12, 17)))
    b = FlowSourceRouter(state_path=path, fail_threshold=3,
                         today_fn=_Clock(date(2026, 12, 17)))
    assert b.preflight_done() is False  # b 先读盘为未降级
    a.mark_preflight(False, detail="探测失败")
    assert b.is_eastmoney_demoted() is True
    assert b.preflight_done() is True
    assert b.rt_primary() == "sina_rt"


def test_mx_anchor_sampling_only_on_demoted_day_and_tail_window(tmp_path):
    from app import data_fetcher as df

    router = FlowSourceRouter(state_path=tmp_path / "s.json", fail_threshold=3,
                              today_fn=_Clock(date(2026, 12, 17)))
    router.mark_preflight(False, detail="探测失败")
    cache = df.BackgroundDataCache([])
    cache._mx_anchor_items = [("000333", "美的集团", "SZ"), ("588200", "科创芯片ETF", "SH")]
    calls = []
    writes = []

    def fake_mx(code, market="SZ", name=""):
        calls.append(code)
        return FundFlowDetail(main_net=1e8, super_large_net=5e7, large_net=5e7,
                              medium_net=-1e7, small_net=-9e7, source="miaoxiang")

    with patch.object(df, "get_flow_router", return_value=router), \
         patch.object(df, "_is_trading_session_now", return_value=True), \
         patch.object(df, "_mx_anchor_config", return_value=(True, 900)), \
         patch.object(df, "fetch_fund_flow_miaoxiang", side_effect=fake_mx), \
         patch("app.intraday_store.write_snapshot",
               side_effect=lambda *a, **k: writes.append(a[0])), \
         patch.object(df.time, "sleep"):
        cache._maybe_refresh_mx_anchor(now=datetime(2026, 12, 17, 10, 0))
        assert calls == ["000333", "588200"]
        assert writes == ["000333", "588200"]
        # 间隔未到不重复采
        calls.clear()
        cache._maybe_refresh_mx_anchor(now=datetime(2026, 12, 17, 10, 5))
        assert calls == []
        # 尾盘窗口强制补一次（即使未到间隔）
        cache._maybe_refresh_mx_anchor(now=datetime(2026, 12, 17, 14, 55))
        assert sorted(calls) == sorted(["000333", "588200"])


def test_mx_anchor_skipped_when_eastmoney_available(tmp_path):
    from app import data_fetcher as df

    router = FlowSourceRouter(state_path=tmp_path / "s.json", fail_threshold=3,
                             today_fn=_Clock(date(2026, 12, 17)))
    cache = df.BackgroundDataCache([])
    cache._mx_anchor_items = [("000333", "美的集团", "SZ")]
    with patch.object(df, "get_flow_router", return_value=router), \
         patch.object(df, "_is_trading_session_now", return_value=True), \
         patch.object(df, "fetch_fund_flow_miaoxiang") as mx:
        cache._maybe_refresh_mx_anchor(now=datetime(2026, 12, 17, 10, 0))
        assert mx.call_count == 0
