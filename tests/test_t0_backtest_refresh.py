"""backtest_t0_events.py 的 --refresh 补拉逻辑测试。

只验证「今天有事件的沪深标的才补拉、港股/北交所跳过」这一层筛选，
真正的远端拉取由 app.technical.refresh_min5 承担，这里替换掉不联网。
"""
from __future__ import annotations

import datetime as _dt
import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "t0-query" / "backtest_t0_events.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("bt_t0_events_refresh_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def bt():
    return _load_module()


def _ev(code: str, date: str) -> dict:
    return {"code": code, "date": date, "event_ts": 0.0, "price": 1.0, "signal_type": "buy"}


def test_refresh_only_today_sh_sz(bt, monkeypatch):
    today = _dt.date.today().isoformat()
    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    events = {
        "t0": [_ev("588200", today), _ev("000333", today), _ev("920357", today)],
        "top": [_ev("01753", today), _ev("588200", today), _ev("601899", yesterday)],
    }

    called = []
    monkeypatch.setattr(
        "app.technical.refresh_min5",
        lambda code, market, days=2: called.append((code, market)) or [],
    )
    monkeypatch.setattr(bt.time, "sleep", lambda _s: None)

    bt.refresh_today_bars(events)

    # 去重 + 只保留今天的沪深标的；HK(01753)/BJ(920357)/昨日事件都不补拉
    assert called == [("588200", "SH"), ("000333", "SZ")]


def test_resolve_market_disambiguates_index_codes(bt):
    # 指数代码与深市个股同码：必须靠名称区分，否则回测会读到另一只标的的分钟 K
    assert bt.resolve_market("000852", "中证1000") == "SH"
    assert bt.resolve_market("000688", "科创50") == "SH"
    assert bt.resolve_market("000016", "上证50") == "SH"
    assert bt.resolve_market("000001", "上证指数") == "SH"
    # 同码深市个股不能被误判成沪市指数
    assert bt.resolve_market("000852", "石化机械") == "SZ"
    assert bt.resolve_market("000688", "国城矿业") == "SZ"
    assert bt.resolve_market("000001", "平安银行") == "SZ"
    # 399xxx 是深证指数专用号段
    assert bt.resolve_market("399006", "创业板指") == "SZ"
    assert bt.resolve_market("399001", "深证成指") == "SZ"
    # 普通个股/ETF 走号段识别
    assert bt.resolve_market("000333", "美的集团") == "SZ"
    assert bt.resolve_market("588200", "科创芯片ETF") == "SH"


def test_refresh_index_uses_true_market(bt, monkeypatch):
    today = _dt.date.today().isoformat()
    events = {"top": [
        {"code": "000852", "name": "中证1000", "date": today, "event_ts": 0.0, "price": 1.0},
        {"code": "000688", "name": "科创50", "date": today, "event_ts": 0.0, "price": 1.0},
    ]}
    called = []
    monkeypatch.setattr(
        "app.technical.refresh_min5",
        lambda code, market, days=2: called.append((code, market)) or [],
    )
    monkeypatch.setattr(bt.time, "sleep", lambda _s: None)

    bt.refresh_today_bars(events)

    # 指数必须按真实市场（沪市）补拉，而不是被 _detect_market 判成深市个股
    assert called == [("000852", "SH"), ("000688", "SH")]


def test_refresh_no_today_events_is_noop(bt, monkeypatch):
    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    called = []
    monkeypatch.setattr(
        "app.technical.refresh_min5",
        lambda code, market, days=2: called.append(code) or [],
    )
    monkeypatch.setattr(bt.time, "sleep", lambda _s: None)

    bt.refresh_today_bars({"t0": [_ev("588200", yesterday)]})

    assert called == []


def _bars_from_closes(day: str, closes: list[float]):
    """造全天 5 分钟 K（09:35~11:30 + 13:05~15:00），close 序列即传入的 closes。"""
    import datetime as dt
    from app.models import KlineData

    d = dt.datetime(int(day[:4]), int(day[5:7]), int(day[8:10]))
    times = []
    t = d.replace(hour=9, minute=35)
    while t <= d.replace(hour=11, minute=30):
        times.append(t)
        t += dt.timedelta(minutes=5)
    t = d.replace(hour=13, minute=5)
    while t <= d.replace(hour=15, minute=0):
        times.append(t)
        t += dt.timedelta(minutes=5)
    out = []
    for i, t in enumerate(times):
        c = closes[i] if i < len(closes) else (closes[-1] if closes else 1.0)
        out.append(KlineData(date=t.strftime("%Y-%m-%d %H:%M:%S"), open=c,
                             high=c * 1.001, low=c * 0.999, close=c, volume=100.0))
    return out


def test_evaluate_event_mfe_mae_excludes_signal_bar(bt):
    """MFE/MAE 窗口须排除含事件的那根 bar（bars[idx]），否则把它之前的高低点算进来。

    对齐 app/intraday_panel._compute_outcome：入场价 0.5（09:34:10 扫描），
    09:35 bar（idx=0）close=1.0/high=1.001/low=0.999 含事件前价格，不能进 MFE/MAE 窗口。
    """
    day = "2026-12-24"
    closes = [1.0, 1.01, 1.02, 1.03, 1.02, 1.01, 1.04, 1.03]
    bars = _bars_from_closes(day, closes)
    ev = {
        "event_ts": _dt.datetime(2026, 12, 24, 9, 34, 10).timestamp(),
        "price": 1.0, "signal_type": "buy",
    }
    m = bt.evaluate_event(ev, bars, horizon_bars=6)
    # idx=0；前向终点 bars[idx+6].close=1.04 → 收益 +4%；窗口[idx+1..idx+6]
    assert m["dir_ret"] == pytest.approx(4.0)
    # MFE 取窗口内 max high = 1.04*1.001 → +4.104%
    assert m["mfe"] == pytest.approx(4.104)
    # MAE 取窗口内 min low = 1.01*0.999 → +0.899%（09:35 bar 的 low=0.999 被排除）
    assert m["mae"] == pytest.approx(0.899)
