"""同花顺账户限额（HTTP 429 / code=4001）处理测试。

覆盖：daily_limited 不重试并进程级熔断、rate_limited 截断 Retry-After 退避重试、
request_id 落日志、HttpClient 429 passthrough 配置。
"""
from __future__ import annotations

import pytest
import requests

from app import hithink
from app.http_client import HttpClient, hithink_client


class _Resp:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class _FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, path, params=None, headers=None):
        self.calls.append((path, params, headers))
        if not self.responses:
            raise AssertionError("unexpected extra request")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.setattr(hithink, "_DAILY_LIMIT_DAY", "")
    monkeypatch.setattr(hithink, "_api_key", lambda: "test-key")


def _wire(monkeypatch, responses):
    fake = _FakeClient(responses)
    monkeypatch.setattr(hithink, "hithink_client", fake)
    sleeps: list[float] = []
    monkeypatch.setattr(hithink.time, "sleep", lambda s: sleeps.append(s))
    return fake, sleeps


def _daily_payload():
    return {
        "code": 4001,
        "message": "User quota exceeded: daily_limited; 今日额度已达上限",
        "request_id": "req-daily-1",
    }


def _rate_payload():
    return {
        "code": 4001,
        "message": "User quota exceeded: rate_limited; 请求过快",
        "request_id": "req-rate-1",
    }


def test_429_daily_limited_no_retry_and_circuit_breaker(monkeypatch):
    fake, sleeps = _wire(monkeypatch, [_Resp(429, _daily_payload())])
    assert hithink._get("/api/a-share/prices/snapshot") is None
    assert len(fake.calls) == 1
    assert sleeps == []
    assert hithink._daily_limit_tripped() is True
    # 熔断后不再发请求
    assert hithink._get("/api/a-share/valuations/snapshot") is None
    assert len(fake.calls) == 1


def test_http_200_code_4001_daily_limited_also_trips(monkeypatch):
    fake, sleeps = _wire(monkeypatch, [_Resp(200, _daily_payload())])
    assert hithink._get("/api/x") is None
    assert len(fake.calls) == 1
    assert sleeps == []
    assert hithink._daily_limit_tripped() is True


def test_429_rate_limited_retries_with_retry_after(monkeypatch):
    ok = _Resp(200, {"code": 0, "data": {"ok": 1}, "request_id": "req-ok"})
    fake, sleeps = _wire(monkeypatch, [_Resp(429, _rate_payload(), {"Retry-After": "2"}), ok])
    assert hithink._get("/api/x") == {"ok": 1}
    assert len(fake.calls) == 2
    assert sleeps == [2.0]
    assert hithink._daily_limit_tripped() is False


def test_retry_after_capped_at_30s(monkeypatch):
    ok = _Resp(200, {"code": 0, "data": {"ok": 1}})
    _fake, sleeps = _wire(monkeypatch, [_Resp(429, _rate_payload(), {"Retry-After": "3600"}), ok])
    assert hithink._get("/api/x") == {"ok": 1}
    assert sleeps == [30.0]


def test_retry_after_http_date_capped(monkeypatch):
    ok = _Resp(200, {"code": 0, "data": {"ok": 1}})
    _fake, sleeps = _wire(monkeypatch, [_Resp(429, _rate_payload(), {"Retry-After": "Wed, 21 Oct 2037 07:28:00 GMT"}), ok])
    assert hithink._get("/api/x") == {"ok": 1}
    assert sleeps == [30.0]


def test_rate_limited_exhausts_retries(monkeypatch):
    fake, sleeps = _wire(monkeypatch, [_Resp(429, _rate_payload()) for _ in range(3)])
    assert hithink._get("/api/x") is None
    assert len(fake.calls) == 3
    assert sleeps == [1.5, 3.0]


def test_non_json_429_honors_retry_after(monkeypatch):
    ok = _Resp(200, {"code": 0, "data": {"ok": 1}})
    fake, sleeps = _wire(monkeypatch, [_Resp(429, None, {"Retry-After": "7"}), ok])
    assert hithink._get("/api/x") == {"ok": 1}
    assert len(fake.calls) == 2
    assert sleeps == [7.0]


def test_non_json_429_without_retry_after_uses_backoff(monkeypatch):
    ok = _Resp(200, {"code": 0, "data": {"ok": 1}})
    _fake, sleeps = _wire(monkeypatch, [_Resp(429, None), ok])
    assert hithink._get("/api/x") == {"ok": 1}
    assert sleeps == [1.5]


def test_non_retryable_error_logs_request_id(monkeypatch):
    fake, sleeps = _wire(monkeypatch, [_Resp(200, {"code": 1002, "message": "bad param", "request_id": "req-bad-9"})])
    logs: list[str] = []
    monkeypatch.setattr(hithink.log, "warning", lambda m, *a, **k: logs.append(str(m)))
    assert hithink._get("/api/x") is None
    assert len(fake.calls) == 1
    assert sleeps == []
    assert any("req-bad-9" in m for m in logs)


def test_network_failure_retries_then_returns_none(monkeypatch):
    fake, sleeps = _wire(monkeypatch, [None, None, None])
    assert hithink._get("/api/x") is None
    assert len(fake.calls) == 3
    assert sleeps == [1.5, 3.0]


def test_snapshot_hard_expiry_not_retried(monkeypatch):
    fake, sleeps = _wire(monkeypatch, [_Resp(200, {"code": 5003, "message": "A-share snapshot exceeded hard expiry PT30S"})])
    assert hithink._get("/api/a-share/prices/snapshot") is None
    assert len(fake.calls) == 1
    assert sleeps == []


def test_hithink_client_disables_urllib3_retry_and_passes_429_through():
    assert hithink_client._retry_statuses == []
    assert hithink_client._passthrough_statuses == {429}


def _patched_client(resp, **kwargs):
    c = HttpClient(base_url="https://example.test", max_retries=0, **kwargs)
    c._session.get = lambda *a, **kw: resp
    return c


def test_httpclient_passthrough_returns_429_response():
    resp = _Resp(429, _rate_payload())
    c = _patched_client(resp, retry_statuses=[], passthrough_statuses={429})
    got = c.get("/api/x")
    assert got is resp
    assert got.json()["code"] == 4001


def test_httpclient_default_429_raises_to_none():
    resp = _Resp(429, _rate_payload())
    c = _patched_client(resp, retry_statuses=[])
    assert c.get("/api/x") is None
