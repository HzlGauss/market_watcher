"""fund-analysis 相对基准对比测试：同花顺主跟踪指数日K 优先 + 东财回退。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "fund-analysis" / "analyze_fund.py"


@pytest.fixture(scope="module")
def analyze():
    spec = importlib.util.spec_from_file_location("analyze_fund_bench_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dates(n=25):
    return [f"2026-11-{i:02d}" for i in range(1, n + 1)]


def _nav(nav_map):
    ds = sorted(nav_map)
    return {"nav_map": nav_map, "nav_series": [nav_map[d] for d in ds]}


def test_returns_from_aligned_aligns_by_date(analyze):
    ds = _dates(22)
    nav_map = {d: 1.0 + 0.001 * i for i, d in enumerate(ds)}
    idx_close = {d: 3000.0 + 10.0 * i for i, d in enumerate(ds)}
    del idx_close[ds[5]]  # 指数缺一天 → 按共同交易日配对
    fr, br = analyze._returns_from_aligned(nav_map, idx_close)
    assert fr is not None and br is not None
    assert len(fr) == len(br) == 20  # 21 个共同日期 → 20 个收益点


def test_returns_from_aligned_insufficient_points(analyze):
    ds = _dates(10)
    nav_map = {d: 1.0 + 0.001 * i for i, d in enumerate(ds)}
    idx_close = {d: 3000.0 + 10.0 * i for i, d in enumerate(ds)}
    assert analyze._returns_from_aligned(nav_map, idx_close) == (None, None)


def test_compute_benchmark_prefers_hithink_main_index(analyze, monkeypatch):
    ds = _dates(25)
    nav_map = {d: 1.0 + 0.002 * i for i, d in enumerate(ds)}
    bars = [{"date": d, "close": 3000.0 + 15.0 * i} for i, d in enumerate(ds)]
    calls = []

    def fake_kline(thscode, days=250):
        calls.append((thscode, days))
        return bars

    from app import hithink
    monkeypatch.setattr(hithink, "fetch_index_kline", fake_kline)
    # 东财回退路径不应被调用
    monkeypatch.setattr(analyze, "_fetch_fund_benchmark", lambda code: pytest.fail("fallback called"))
    label, metrics = analyze._compute_benchmark(
        "005827",
        {"main_index_thscode": "000300.SH", "main_index_name": "沪深300"},
        _nav(nav_map),
        0.02,
    )
    assert calls == [("000300.SH", 250)]
    assert "000300.SH" in label and "沪深300" in label and "同花顺" in label
    assert set(metrics) == {"excess_return", "tracking_error", "info_ratio", "beta", "alpha"}


def test_compute_benchmark_falls_back_to_eastmoney(analyze, monkeypatch):
    ds = _dates(25)
    nav_map = {d: 1.0 + 0.002 * i for i, d in enumerate(ds)}
    from app import hithink
    monkeypatch.setattr(hithink, "fetch_index_kline", lambda thscode, days=250: [])
    monkeypatch.setattr(analyze, "_fetch_fund_benchmark", lambda code: "sh000300")
    monkeypatch.setattr(analyze, "_fetch_benchmark_nav", lambda bc: [3000.0 + 15.0 * i for i in range(25)])
    label, metrics = analyze._compute_benchmark("005827", None, _nav(nav_map), 0.02)
    assert "sh000300" in label and "东财" in label
    assert "beta" in metrics


def test_compute_benchmark_no_data(analyze, monkeypatch):
    monkeypatch.setattr(analyze, "_fetch_fund_benchmark", lambda code: "")
    label, metrics = analyze._compute_benchmark("005827", None, {"nav_map": {}, "nav_series": []}, 0.02)
    assert label == "--"
    assert metrics == {}


def test_fetch_nav_paginates_past_20_rows_per_page(monkeypatch):
    """上游每页最多回 20 条（pageSize 被忽略）→ 需翻多页拿到 ~250 交易日净值。"""
    import datetime
    import json
    import re
    from types import SimpleNamespace

    from app import fund_analyzer

    pages = []
    d0 = datetime.date(2026, 1, 1)

    def fake_get(url, headers=None, **kwargs):
        page = int(re.search(r"pageIndex=(\d+)", url).group(1))
        pages.append(page)
        n = 20 if page <= 2 else 5
        rows = [
            {
                "FSRQ": (d0 + datetime.timedelta(days=(page - 1) * 20 + i)).strftime("%Y-%m-%d"),
                "DWJZ": f"{1.0 + 0.001 * ((page - 1) * 20 + i):.4f}",
            }
            for i in range(n)
        ]
        return SimpleNamespace(text="jQuery(" + json.dumps({"Data": {"LSJZList": rows}}) + ")")

    monkeypatch.setattr(fund_analyzer.eastmoney_client, "get", fake_get)
    nav = fund_analyzer._fetch_nav("005827")
    assert pages == [1, 2, 3]
    assert len(nav["nav_series"]) == 45
