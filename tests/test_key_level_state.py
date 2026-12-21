"""关键位状态机（app/key_level_state.py）与 evaluate_position_signal 集成测试。"""
from __future__ import annotations

import datetime

import pytest

from app.models import KlineData, Quote, WatchItem
from app.key_level_state import (
    KeyLevelState,
    STATE_BREAKOUT,
    STATE_BREAKOUT_PENDING,
    STATE_BREAKOUT_RETEST,
    STATE_CONFLICT,
    STATE_NEUTRAL,
    STATE_RESISTANCE_REJECTION,
    STATE_SUPPORT_BREAKDOWN,
    STATE_SUPPORT_HOLD,
    STATE_TESTING_RESISTANCE,
    STATE_TESTING_SUPPORT,
    STATE_BREAKDOWN_PENDING,
    STANCE_ADD_OR_DEFER_SELL,
    STANCE_HOLD,
    STANCE_REDUCE,
    STANCE_SELL_OR_DEFER_ADD,
    STANCE_WAIT,
    STANCE_NONE,
    apply_key_level_to_stage,
    evaluate_key_level_state,
)

SUP = 9.8
RES = 10.2
ATR = 0.2


def _mk(rows: list[tuple[float, float]] | None = None, n: int = 15) -> list[KlineData]:
    """生成 n 根日K；rows 只覆盖最后 len(rows) 根的 (high, low)。默认 calm 不贴任何关键位。"""
    bars = []
    for i in range(n):
        bars.append(KlineData(date=f"2026-01-{i + 1:02d}", open=10.0,
                              high=10.0, low=9.98, close=9.99, volume=1_000_000))
    if rows:
        for k, (h, lo) in enumerate(rows):
            idx = n - len(rows) + k
            bars[idx].high = h
            bars[idx].low = lo
            bars[idx].close = (h + lo) / 2
    return bars


def _state(klines: list[KlineData], price: float, **kw) -> KeyLevelState:
    return evaluate_key_level_state(
        klines, price, support=kw.pop("support", SUP), resistance=kw.pop("resistance", RES),
        atr=kw.pop("atr", ATR), **kw,
    )


class TestKeyLevelStates:
    def test_breakout(self):
        kl = _state(_mk(), 10.30)
        assert kl.state == STATE_BREAKOUT
        assert kl.stance == STANCE_HOLD
        assert kl.level == pytest.approx(RES)

    def test_breakout_pending(self):
        kl = _state(_mk(), 10.22)
        assert kl.state == STATE_BREAKOUT_PENDING
        assert kl.stance == STANCE_WAIT

    def test_breakout_retest(self):
        # 倒数第3根突破压力、倒数第2根回踩到压力带内、现价站稳上方
        kl = _state(_mk([(10.26, 10.01), (10.30, 10.15), (10.34, 10.20)]), 10.35)
        assert kl.state == STATE_BREAKOUT_RETEST
        assert kl.stance == STANCE_HOLD

    def test_resistance_rejection(self):
        # 最后一根冲高 10.19 后回落到 10.05（回落 0.14 ≥ 0.08）
        kl = _state(_mk([(10.19, 9.98)]), 10.05)
        assert kl.state == STATE_RESISTANCE_REJECTION
        assert kl.stance == STANCE_REDUCE
        assert kl.level == pytest.approx(RES)

    def test_support_hold(self):
        # 最后一根探低 9.79 后反弹到 9.95（反弹 0.16 ≥ 0.08），高点不贴压力
        kl = _state(_mk([(10.0, 9.79)]), 9.95)
        assert kl.state == STATE_SUPPORT_HOLD
        assert kl.stance == STANCE_ADD_OR_DEFER_SELL
        assert kl.level == pytest.approx(SUP)

    def test_support_breakdown(self):
        kl = _state(_mk(), 9.70)
        assert kl.state == STATE_SUPPORT_BREAKDOWN
        assert kl.stance == STANCE_SELL_OR_DEFER_ADD

    def test_breakdown_pending(self):
        kl = _state(_mk(), 9.78)
        assert kl.state == STATE_BREAKDOWN_PENDING
        assert kl.stance == STANCE_WAIT

    def test_testing_support(self):
        # 探低 9.87 但反弹仅 0.02 < 0.08，现价距支撑 0.09 ≤ 0.5 ATR
        kl = _state(_mk([(9.95, 9.87)]), 9.89)
        assert kl.state == STATE_TESTING_SUPPORT
        assert kl.stance == STANCE_WAIT

    def test_testing_resistance(self):
        # 冲高 10.10 但回落幅度不足，现价距压力 0.09 ≤ 0.5 ATR
        kl = _state(_mk([(10.10, 9.98)]), 10.11)
        assert kl.state == STATE_TESTING_RESISTANCE
        assert kl.stance == STANCE_WAIT

    def test_conflict(self):
        # 近 3 日既出现压力受阻（10.19→回落）又出现支撑确认（9.79→反弹）
        kl = _state(_mk([(10.19, 9.98), (10.0, 9.79)]), 9.95)
        assert kl.state == STATE_CONFLICT
        assert kl.stance == STANCE_WAIT

    def test_neutral(self):
        kl = _state(_mk(), 10.0)
        assert kl.state == STATE_NEUTRAL
        assert kl.stance == STANCE_NONE

    def test_today_bar_included_in_test(self):
        """当日 bar（date=today）从关键位计算中拆出，但参与「测试」判断。"""
        bars = _mk()
        bars.append(KlineData(date=datetime.date.today().isoformat(), open=10.05,
                              high=10.19, low=9.98, close=10.1, volume=1_000_000))
        kl = _state(bars, 10.05)
        assert kl.state == STATE_RESISTANCE_REJECTION

    def test_insufficient_klines(self):
        kl = _state(_mk(n=5), 10.0)
        assert kl.valid is False


def _kl(state: str, stance: str, level: float = 10.0) -> KeyLevelState:
    return KeyLevelState(state=state, stance=stance, label=state, detail="d",
                         level=level, valid=True)


class TestApplyKeyLevel:
    def test_add_plus_rejection_defers_add(self):
        adj = apply_key_level_to_stage("add", "启动期",
                                       _kl(STATE_RESISTANCE_REJECTION, STANCE_REDUCE, RES),
                                       base_confidence=60)
        assert adj.action == "defer_add" and adj.override is True
        assert adj.confidence == 50
        assert "暂缓加仓" in adj.label_override
        assert any("压力" in n for n in adj.notes)

    def test_add_plus_support_hold_boosts(self):
        adj = apply_key_level_to_stage("add", "磨底期",
                                       _kl(STATE_SUPPORT_HOLD, STANCE_ADD_OR_DEFER_SELL, SUP),
                                       base_confidence=60, regime="震荡")
        assert adj.action == "add" and adj.override is False
        assert adj.confidence == 65

    def test_add_plus_support_hold_bear_no_bonus(self):
        adj = apply_key_level_to_stage("add", "磨底期",
                                       _kl(STATE_SUPPORT_HOLD, STANCE_ADD_OR_DEFER_SELL, SUP),
                                       base_confidence=60, regime="熊市")
        assert adj.action == "add"
        assert adj.confidence == 60

    def test_add_plus_breakdown_defers_add(self):
        adj = apply_key_level_to_stage("add", "下跌期",
                                       _kl(STATE_SUPPORT_BREAKDOWN, STANCE_SELL_OR_DEFER_ADD, SUP),
                                       base_confidence=70)
        assert adj.action == "defer_add" and adj.override is True
        assert adj.confidence == 55

    def test_add_plus_testing_resistance_defers_add(self):
        adj = apply_key_level_to_stage("add", "启动期",
                                       _kl(STATE_TESTING_RESISTANCE, STANCE_WAIT, RES),
                                       base_confidence=60)
        assert adj.action == "defer_add"

    def test_add_plus_breakout_boosts(self):
        adj = apply_key_level_to_stage("add", "启动期",
                                       _kl(STATE_BREAKOUT, STANCE_HOLD, RES),
                                       base_confidence=60)
        assert adj.action == "add"
        assert adj.confidence == 65

    def test_reduce_plus_breakout_holds(self):
        adj = apply_key_level_to_stage("reduce", "赶顶期",
                                       _kl(STATE_BREAKOUT, STANCE_HOLD, RES),
                                       base_confidence=60)
        assert adj.action == "hold" and adj.override is True
        assert adj.confidence == 55
        assert "继续持有" in adj.label_override

    def test_reduce_plus_breakout_retest_holds(self):
        adj = apply_key_level_to_stage("reduce", "派发期",
                                       _kl(STATE_BREAKOUT_RETEST, STANCE_HOLD, RES),
                                       base_confidence=55)
        assert adj.action == "hold"

    def test_reduce_plus_support_hold_defers_sell(self):
        adj = apply_key_level_to_stage("reduce", "派发期",
                                       _kl(STATE_SUPPORT_HOLD, STANCE_ADD_OR_DEFER_SELL, SUP),
                                       base_confidence=55)
        assert adj.action == "hold" and adj.override is True
        assert "暂缓卖出" in adj.label_override

    def test_reduce_plus_breakdown_stronger(self):
        adj = apply_key_level_to_stage("reduce", "派发期",
                                       _kl(STATE_SUPPORT_BREAKDOWN, STANCE_SELL_OR_DEFER_ADD, SUP),
                                       base_confidence=55)
        assert adj.action == "reduce"
        assert adj.confidence == 65
        assert "卖出" in adj.label_override

    def test_none_stage_plus_support_hold_main_uptrend_adds(self):
        adj = apply_key_level_to_stage(
            None, "主升浪", _kl(STATE_SUPPORT_HOLD, STANCE_ADD_OR_DEFER_SELL, SUP),
            base_confidence=65, regime="震荡")
        assert adj.action == "add"
        assert adj.confidence == 55
        assert "回踩支撑" in adj.label_override

    def test_none_stage_plus_support_hold_bear_no_add(self):
        adj = apply_key_level_to_stage(
            None, "主升浪", _kl(STATE_SUPPORT_HOLD, STANCE_ADD_OR_DEFER_SELL, SUP),
            base_confidence=65, regime="熊市")
        assert adj.action is None

    def test_none_stage_plus_rejection_reduces(self):
        adj = apply_key_level_to_stage(
            None, "震荡市(方向未明)", _kl(STATE_RESISTANCE_REJECTION, STANCE_REDUCE, RES),
            base_confidence=45, regime="震荡")
        assert adj.action == "reduce"
        assert adj.confidence == 55
        assert "压力受阻" in adj.label_override

    def test_none_stage_plus_breakdown_reduces(self):
        adj = apply_key_level_to_stage(
            None, "主升浪", _kl(STATE_SUPPORT_BREAKDOWN, STANCE_SELL_OR_DEFER_ADD, SUP),
            base_confidence=65, regime="震荡")
        assert adj.action == "reduce"
        assert adj.confidence == 65

    def test_none_stage_plus_breakout_no_signal(self):
        adj = apply_key_level_to_stage(
            None, "主升浪", _kl(STATE_BREAKOUT, STANCE_HOLD, RES),
            base_confidence=65, regime="牛市")
        assert adj.action is None

    def test_neutral_keeps_action(self):
        adj = apply_key_level_to_stage(
            "reduce", "派发期", _kl(STATE_NEUTRAL, STANCE_NONE, 0.0), base_confidence=55)
        assert adj.action == "reduce"
        assert adj.confidence == 55
        assert adj.override is False


class TestEvaluatePositionSignalIntegration:
    """evaluate_position_signal 叠加关键位修正的端到端行为（mock stage / key level）。"""

    def _run(self, monkeypatch, stage_name, stage_action_conf, key_state,
             price=10.0, regime="震荡"):
        from app import t0_monitor as tm
        from app.technical import StageDetection

        klines = _mk(n=25)
        monkeypatch.setattr(
            tm, "detect_stage",
            lambda _k: StageDetection(stage=stage_name, confidence=stage_action_conf,
                                      reasons=[f"阶段{stage_name}"], action=""),
        )
        monkeypatch.setattr(
            tm, "gate_position",
            lambda code, stage, action: {"ok": True, "note": "", "regime": regime, "board": "主板"},
        )
        monkeypatch.setattr(tm, "evaluate_key_level_state", lambda _k, _p: key_state)
        item = WatchItem(name="测试", code="000001", market="SZ", type="持仓")
        q = Quote(code="000001", name="测试", price=price, pre_close=price)
        return tm.evaluate_position_signal(item, q, klines, min_klines=None)

    def test_stage_reduce_overridden_to_hold_by_breakout(self, monkeypatch):
        kl = _kl(STATE_BREAKOUT, STANCE_HOLD, RES)
        sig = self._run(monkeypatch, "派发期", 55, kl)
        assert sig is not None
        assert sig.action == "hold"
        assert sig.key_level_state == STATE_BREAKOUT
        assert sig.key_level_override is True
        assert sig.suggested_price == 0
        assert "继续持有" in sig.action_label

    def test_stage_add_deferred_by_rejection(self, monkeypatch):
        kl = _kl(STATE_RESISTANCE_REJECTION, STANCE_REDUCE, RES)
        sig = self._run(monkeypatch, "启动期", 60, kl)
        assert sig is not None
        assert sig.action == "defer_add"
        assert sig.confidence == 50
        assert "暂缓加仓" in sig.action_label
        assert sig.suggested_price == 0

    def test_main_uptrend_support_hold_emits_add(self, monkeypatch):
        kl = _kl(STATE_SUPPORT_HOLD, STANCE_ADD_OR_DEFER_SELL, SUP)
        sig = self._run(monkeypatch, "主升浪", 65, kl, price=9.95)
        assert sig is not None
        assert sig.action == "add"
        assert sig.confidence == 55

    def test_neutral_stage_yields_no_signal(self, monkeypatch):
        kl = _kl(STATE_NEUTRAL, STANCE_NONE, 0.0)
        sig = self._run(monkeypatch, "主升浪", 65, kl)
        assert sig is None


class TestJournalAndGrouping:
    def test_record_position_signals_direction_mapping(self, monkeypatch):
        from app import alert_journal as AJ
        from app.t0_monitor import PositionSignal

        captured = []

        def fake_record(code, name, category, direction, message, **kw):
            captured.append({"code": code, "direction": direction, "message": message, "extra": kw.get("extra")})
            return True

        monkeypatch.setattr(AJ, "record", fake_record)
        sigs = [
            PositionSignal(code="000001", name="A", action=PositionSignal.ACTION_HOLD,
                           stage="派发期", confidence=50, reasons=["r"], price=10.0,
                           key_level_state=STATE_BREAKOUT, key_level_label="冲过压力·继续持有",
                           key_level_level=9.9, key_level_stance=STANCE_HOLD, key_level_override=True),
            PositionSignal(code="000002", name="B", action=PositionSignal.ACTION_DEFER_ADD,
                           stage="启动期", confidence=45, reasons=["r"], price=20.0,
                           key_level_state=STATE_RESISTANCE_REJECTION, key_level_label="压力受阻·没冲过",
                           key_level_level=20.5, key_level_stance=STANCE_REDUCE, key_level_override=True),
        ]
        written = AJ.record_position_signals(sigs, dedup_sec=0)
        assert written == 2
        assert captured[0]["direction"] == "hold"
        assert captured[0]["extra"]["key_level_state"] == STATE_BREAKOUT
        assert captured[1]["direction"] == "defer_add"
        assert captured[1]["extra"]["action"] == "defer_add"

    def test_group_position_signals_and_suggest_text(self):
        from app.t0_monitor import PositionSignal, group_position_signals, position_suggest_text
        hold = PositionSignal(code="1", name="h", action=PositionSignal.ACTION_HOLD, stage="派发期",
                              confidence=50, reasons=[], price=10.0, suggested_low=9.9, suggested_high=10.1)
        add = PositionSignal(code="2", name="a", action=PositionSignal.ACTION_ADD, stage="启动期",
                             confidence=60, reasons=[], price=10.0, suggested_low=9.8, suggested_high=9.9)
        groups = group_position_signals([hold, add])
        assert [(a, len(g)) for a, _l, g in groups] == [("add", 1), ("reduce", 0), ("hold", 1), ("defer_add", 0)]
        # 暂缓类不给挂单价；add 给挂单区间
        assert position_suggest_text(hold) == ""
        assert "9.80~9.90" in position_suggest_text(add)


class TestThresholdAndPivotFixes:
    def test_pivot_uses_last_completed_bar(self):
        """枢轴点必须用最后一根已完成 bar（昨天）的 HLC，而不是前天。"""
        bars = [KlineData(date=f"2026-01-{i + 1:02d}", open=10.0, high=10.6, low=9.4,
                          close=10.0, volume=1_000_000) for i in range(11)]
        # 最后（已完成）一根：H=10.1 L=9.9 C=10.0 → pivot=10.0, R1=10.1, S1=9.9
        bars.append(KlineData(date="2026-01-12", open=10.0, high=10.1, low=9.9,
                              close=10.0, volume=1_000_000))
        kl = evaluate_key_level_state(bars, 10.05)
        assert kl.resistance == pytest.approx(10.1)
        assert kl.support == pytest.approx(9.9)

    def test_narrow_range_proximity_capped(self):
        """窄幅区间（宽 0.028 < 0.8×ATR 0.038）下 proximity 被 0.4×区间宽封顶。"""
        sup, res, atr = 4.057, 4.085, 0.0471
        bars = [KlineData(date=f"2026-01-{i + 1:02d}", open=4.067, high=4.070, low=4.065,
                          close=4.067, volume=1_000_000) for i in range(15)]
        # 最后一根低点 4.040 距支撑 0.017：未封顶时会触发支撑稳住；封顶(0.0112)后不触发
        bars[-1].low = 4.040
        kl = evaluate_key_level_state(bars, 4.070, support=sup, resistance=res, atr=atr)
        assert kl.state != STATE_SUPPORT_HOLD
        assert kl.state == STATE_NEUTRAL

    def test_narrow_range_within_cap_confirms(self):
        """低点落在封顶后的 proximity 带内（4.050，距支撑 0.007）→ 支撑稳住。"""
        sup, res, atr = 4.057, 4.085, 0.0471
        bars = [KlineData(date=f"2026-01-{i + 1:02d}", open=4.067, high=4.070, low=4.065,
                          close=4.067, volume=1_000_000) for i in range(15)]
        bars[-1].low = 4.050
        kl = evaluate_key_level_state(bars, 4.070, support=sup, resistance=res, atr=atr)
        assert kl.state == STATE_SUPPORT_HOLD


class TestBacktestAlertGroups:
    def test_alert_groups_include_key_level_buckets(self):
        import importlib.util
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "bt_kl_test", root / ".claude/skills/t0-query/backtest_t0_events.py")
        bt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bt)

        groups = {g[0]: g for g in bt._alert_groups()}
        assert "关键位状态" in groups and "关键位修正" in groups
        _title, fn, order = groups["关键位状态"]
        assert fn({"extra": {"key_level_state": "support_hold"}}) == "support_hold"
        assert fn({"extra": {}}) == "—"
        assert fn({}) == "—"
        assert "support_hold" in order and "resistance_rejection" in order and "—" in order

        _title, fn2, order2 = groups["加减仓动作"]
        assert "hold" in order2 and "defer_add" in order2
        _title, fn3, order3 = groups["方向"]
        assert fn3({"direction": "hold"}) == "暂缓卖出"
        assert fn3({"direction": "defer_add"}) == "暂缓加仓"
