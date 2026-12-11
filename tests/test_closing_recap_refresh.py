"""closing-recap 收盘补拉 5 分钟 K 的辅助函数测试。

`_refresh_close_bar` 只做三件事：沪深才补、收盘后才补、出错不抛出。
真正的远端拉取由 app.technical.refresh_min5 承担，这里替换掉不联网。
"""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "closing-recap" / "recap_holdings.py"


@pytest.fixture(scope="module")
def recap():
    spec = importlib.util.spec_from_file_location("recap_holdings_refresh_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def fake_calls(recap, monkeypatch):
    calls = []
    monkeypatch.setattr(
        recap.T, "refresh_min5",
        lambda code, market, days=2: calls.append((code, market)) or [],
    )
    monkeypatch.setattr(recap.time, "sleep", lambda _s: None)
    return calls


def test_only_after_close_and_only_sh_sz(recap, fake_calls):
    after_close = datetime(2026, 12, 11, 15, 10)
    before_close = datetime(2026, 12, 11, 14, 30)

    recap._refresh_close_bar("920580", "BJ", now=after_close)   # 北交所无分钟源
    recap._refresh_close_bar("01753", "HK", now=after_close)    # 港股无分钟源
    recap._refresh_close_bar("588200", "SH", now=before_close)  # 收盘前不补

    assert fake_calls == []

    recap._refresh_close_bar("588200", "SH", now=after_close)
    assert fake_calls == [("588200", "SH")]


def test_remote_failure_is_swallowed(recap, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("network down")

    monkeypatch.setattr(recap.T, "refresh_min5", boom)
    monkeypatch.setattr(recap.time, "sleep", lambda _s: None)

    # 不抛异常，复盘继续走缓存
    recap._refresh_close_bar("588200", "SH", now=datetime(2026, 12, 11, 15, 10))
