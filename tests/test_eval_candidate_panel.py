"""tools/eval_candidate_panel.py（候选面板 P1 描述性评估）测试。"""
from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

from app import intraday_panel

_SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "eval_candidate_panel.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("eval_candidate_panel_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ev():
    return _load_module()


@pytest.fixture
def panel_db(tmp_path, monkeypatch):
    db = tmp_path / "panel.duckdb"
    monkeypatch.setenv("INTRADAY_PANEL_DB_PATH", str(db))
    return db


def _item(rank, date, v, mfe=None, mae=None):
    return {"rank": rank, "date": date, "v": v, "mfe": mfe, "mae": mae}


def test_evaluate_items_weighting_and_n_eff(ev):
    # 最近一天 rank=2（权重 1），中间 rank=1（权重 e^-1/τ），最早 rank=0（权重 e^-2/τ）
    items = [
        _item(0, "2026-12-01", -1.0, mfe=0.5, mae=-1.0),
        _item(1, "2026-12-02", 0.0, mfe=0.2, mae=-0.3),
        _item(2, "2026-12-03", 2.0, mfe=1.0, mae=-0.5),
    ]
    tau = 1.0
    st = ev.evaluate_items(items, tau=tau, cost=0.2, d_max=2, n_boot=0)
    w = [math.exp(-2 / 1.0), math.exp(-1 / 1.0), 1.0]
    W = sum(w)
    assert st["n"] == 3 and st["days"] == 3
    assert st["n_eff"] == pytest.approx(W * W / sum(x * x for x in w), abs=0.1)
    # 加权均值：近期 2.0 权重大 → 偏向正
    exp_mean_w = (w[0] * -1.0 + w[1] * 0.0 + w[2] * 2.0) / W
    assert st["mean_w"] == pytest.approx(exp_mean_w, abs=1e-3)
    assert st["mean_u"] == pytest.approx(1.0 / 3, abs=1e-3)
    # 加权胜率：只有 2.0 >= 0.2 → w[2]/W；不加权 1/3
    assert st["win_w"] == pytest.approx(w[2] / W * 100, abs=0.1)
    assert st["win_u"] == pytest.approx(100 / 3, abs=0.1)
    # τ 很大 → 权重趋同，加权≈不加权
    st_big = ev.evaluate_items(items, tau=1e6, cost=0.2, d_max=2, n_boot=0)
    assert st_big["mean_w"] == pytest.approx(st_big["mean_u"], abs=1e-3)


def test_evaluate_items_bootstrap_ci(ev):
    # 多个交易日 → 有 CI；单日 → 无 CI
    items = []
    for d in range(6):
        date = f"2026-12-0{d + 1}"
        for k in range(5):
            items.append(_item(d, date, 0.5 if k < 4 else -0.3))
    st = ev.evaluate_items(items, tau=40.0, cost=0.2, d_max=5, n_boot=200)
    ci = st["ci"]
    assert ci is not None
    assert ci["win_lo"] <= st["win_w"] <= ci["win_hi"]
    st1 = ev.evaluate_items(items[:5], tau=40.0, cost=0.2, d_max=0, n_boot=200)
    assert st1["ci"] is None


def _seed_panel(db):
    """塞 3 天 × 若干候选 + 对应 outcomes 到临时库。"""
    import duckdb

    dates = ["2026-12-01", "2026-12-02", "2026-12-03"]
    rows, out_rows = [], []
    for di, day in enumerate(dates):
        for k in range(4):
            code = f"58820{k}"
            bar_key = f"{day} 10:00"
            ts = _dt.datetime.fromisoformat(f"{day} 10:00:00").timestamp()
            is_sig = (di == 2 and k == 0)
            rows.append({
                "kind": "t0", "code": code, "name": f"ETF{k}",
                "bar_key": bar_key, "date": day, "time": "10:00:00", "ts": ts,
                "price": 1.0, "signal": "buy" if is_sig else "none",
                "label": "signal" if is_sig else "no_signal",
                "applicable": None,
                "features": {
                    "buy_prob": 75 if k == 0 else 40, "sell_prob": 20,
                    "buy_count": 10 if k == 0 else 5, "sell_count": 2,
                    "risk_reward": 2.5, "sell_risk_reward": 0.5,
                    "trend_direction": 1, "ma_align": "多头排列",
                    "bb_signal": "偏强", "bb_squeeze": False,
                    "resonance_count": 4 if is_sig else None,
                    "vol_stagflation_count": 0, "vol_absorption_count": 1,
                    "sup_confluence": 1, "res_confluence": 0,
                },
                "factor_version": 1,
            })
            ret = 0.8 if (di == 2 and k == 0) else (-0.2 if k % 2 else 0.5)
            out_rows.append([code, bar_key, day, "ok", ret - 0.1, ret, ret + 0.2,
                             ret, ret - 1, 1.0])
    intraday_panel.write_rows(rows)
    con = duckdb.connect(str(db))
    try:
        con.executemany(
            "INSERT INTO candidate_outcomes (kind, code, bar_key, date, status, "
            "fwd_ret_15, fwd_ret_30, fwd_ret_60, mfe_30, mae_30, fwd_close_30, computed_at) "
            "VALUES ('t0', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-03 15:10:00')",
            out_rows,
        )
    finally:
        con.close()


def test_load_and_end_to_end(ev, panel_db, tmp_path, monkeypatch, capsys):
    _seed_panel(panel_db)
    rows = ev.load_panel(horizon=30)
    assert len(rows) == 12
    assert all(r["kind"] == "t0" for r in rows)
    assert any(r["signal"] == "buy" for r in rows)

    out_json = tmp_path / "eval.json"
    monkeypatch.setattr(sys, "argv", [
        "eval_candidate_panel.py", "--kind", "t0", "--horizon", "30",
        "--tau", "20", "--min-n", "2", "--bootstrap", "50",
        "--out", str(out_json),
    ])
    ev.main()
    out = capsys.readouterr().out
    assert "t0 候选面板" in out
    assert "按日 block bootstrap" in out
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    k = payload["kinds"]["t0"]
    assert k["rows"] == 12
    assert k["baseline_raw"]["n"] == 12
    assert k["baseline_dir"]["n"] == 1  # 只有一条买入信号
    titles = [t["title"] for t in k["tables_raw"]]
    assert "候选结果" in titles and "买入条件满足度" in titles


def test_main_no_data(ev, panel_db, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["eval_candidate_panel.py"])
    ev.main()
    out = capsys.readouterr().out
    assert "暂无" in out
