"""P1 分时资金路径接入测试：回测因子 / 盘中形态提醒 / 报告摘要。"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import flow_shape as FS

_ROOT = Path(__file__).resolve().parents[1]


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, _ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def bt():
    return _load(".claude/skills/t0-query/backtest_t0_events.py", "bt_flow_factors_test")


def _series_rising_then_giveback():
    """早盘冲高（峰值 +5亿）→ 尾盘回吐到 +1亿、近30分钟流出。"""
    base = datetime(2026, 12, 15, 9, 31)
    out = []
    for i in range(120):  # 09:31 ~ 11:30
        mins = i
        v = 5e8 * (mins / 60.0) if mins <= 60 else 5e8 - 1e8 * ((mins - 60) / 60.0)
        out.append({"ts": base + timedelta(minutes=i), "main": v})
    for i in range(90):   # 13:00 ~ 14:29
        v = 4e8 - 1e8 * (i / 90.0)
        out.append({"ts": datetime(2026, 12, 15, 13, 0) + timedelta(minutes=i), "main": v})
    # 14:30 → 14:50 尾盘仍流出 → 收 +1亿
    for i in range(21):
        v = 3e8 - 2e8 * (i / 20.0)
        out.append({"ts": datetime(2026, 12, 15, 14, 30) + timedelta(minutes=i), "main": v})
    return out


def test_event_flow_factors_and_buckets(bt, monkeypatch):
    series = _series_rising_then_giveback()
    monkeypatch.setattr(FS, "read_series", lambda code, day=None: series)

    ev_ts = datetime(2026, 12, 15, 14, 50).timestamp()
    ev = {"code": "000333", "event_ts": ev_ts, "date": "2026-12-15"}
    ff = bt._event_flow_factors(ev)
    assert ff["flow_n"] > 60
    assert ff["flow_giveback"] >= 0.6
    assert ff["flow_sig"] == "偏空·冲高派发"
    assert ff["flow_tail_ratio"] is not None and ff["flow_tail_ratio"] < 0

    rec = {"flow_n": ff["flow_n"], **ff}
    assert bt._flow_sig_bucket(rec) == "偏空·冲高派发"
    assert bt._flow_giveback_bucket(rec) == "≥60%"
    assert bt._flow_tail_bucket(rec) == "强流出<-0.2"
    assert bt._flow_sig_bucket({}) == "无数据"
    assert bt._flow_sig_bucket({"flow_n": 10}) == "无信号"

    # 分组已接入
    titles = [g[0] for g in bt._top_groups()]
    assert "分时路径信号" in titles and "峰值回吐" in titles


def test_event_flow_factors_index_uses_proxy(bt, monkeypatch):
    calls = []
    series = _series_rising_then_giveback()

    def fake_read(code, day=None):
        calls.append(code)
        return series if code == "159949" else []

    monkeypatch.setattr(FS, "read_series", fake_read)
    ev = {"code": "399006", "event_ts": datetime(2026, 12, 15, 14, 50).timestamp()}
    ff = bt._event_flow_factors(ev)
    assert calls[0] == "159949"
    assert ff.get("flow_n")


def test_record_flow_path_alerts(monkeypatch):
    from app import alert_journal as AJ

    series = _series_rising_then_giveback()
    monkeypatch.setattr(FS, "read_series", lambda code, day=None: series)
    captured = []

    def fake_record(code, name, category, direction, message, **kw):
        captured.append({"code": code, "name": name, "category": category,
                         "direction": direction, "message": message, **kw})
        return True

    monkeypatch.setattr(AJ, "record", fake_record)
    written = AJ.record_flow_path_alerts([("000333", "美的集团")], dedup_sec=1800)
    assert written == 1
    assert captured[0]["category"] == "分时资金形态"
    assert captured[0]["direction"] == "bear"
    assert "冲高派发" in captured[0]["message"]
    assert captured[0]["extra"]["peak_giveback"] is not None


def test_reporter_flow_path_summaries(monkeypatch):
    from app import reporter

    series = _series_rising_then_giveback()
    monkeypatch.setattr(FS, "read_series", lambda code, day=None: series if code == "000333" else [])
    out = reporter._flow_path_summaries(["000333", "999999"])
    assert "000333" in out and "999999" not in out
    assert "尾盘" in out["000333"]
