"""
Unified HTTP Client - Use requests.Session for connection reuse, support retry mechanism
"""

from __future__ import annotations
import requests
from requests.adapters import HTTPAdapter, Retry
from typing import Optional, Dict, Any, Union
from functools import wraps
from time import sleep
from app.utils import log


class HttpClient:
    """Unified HTTP client with connection pooling and retry mechanism"""

    def __init__(
        self,
        base_url: str = "",
        headers: Optional[Dict[str, str]] = None,
        timeout: int = 10,
        max_retries: int = 2,
        verify_ssl: Union[bool, str] = True,
        allow_redirects: bool = True,
        retry_statuses: Optional[list] = None,
        passthrough_statuses: Optional[set] = None,
    ):
        self._base_url = base_url
        self._timeout = timeout
        self._verify_ssl = verify_ssl
        self._allow_redirects = allow_redirects
        # retry_statuses=None 用默认列表；传 [] 关闭 urllib3 层状态码重试（由调用方自行处理）。
        # passthrough_statuses 中的状态码不 raise_for_status，原样返回 resp 让调用方读 body。
        self._retry_statuses = [429, 456, 500, 502, 503, 504] if retry_statuses is None else list(retry_statuses)
        self._passthrough_statuses = set(passthrough_statuses or ())
        self._session = self._create_session(max_retries)
        if headers:
            self._session.headers.update(headers)

    def _create_session(self, max_retries: int) -> requests.Session:
        """Create configured Session with connection pool and retry"""
        session = requests.Session()

        retry_strategy = Retry(
            total=max_retries,
            backoff_factor=1,
            status_forcelist=self._retry_statuses,  # 默认含 429；456=Sina限频
            allowed_methods=["GET", "POST"],
        )

        adapter = HTTPAdapter(
            pool_connections=10,
            pool_maxsize=10,
            max_retries=retry_strategy,
        )

        session.mount("https://", adapter)
        session.mount("http://", adapter)

        return session

    def _get_verify(self) -> Union[bool, str]:
        """Get SSL verification setting"""
        return self._verify_ssl

    def get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        verify: Optional[Union[bool, str]] = None,
        allow_redirects: Optional[bool] = None,
    ) -> Optional[requests.Response]:
        """GET request

        allow_redirects=False 时不跟随 3xx：带鉴权头的请求（如 X-api-key）若被
        重定向，requests 跨域名重定向并不会剥离自定义头，可能把凭据发给第三方。
        """
        full_url = f"{self._base_url}{url}" if self._base_url else url
        verify_ssl = verify if verify is not None else self._verify_ssl
        follow = self._allow_redirects if allow_redirects is None else allow_redirects
        try:
            resp = self._session.get(
                full_url,
                params=params,
                headers=headers,
                timeout=timeout or self._timeout,
                verify=verify_ssl,
                allow_redirects=follow,
            )
            if 300 <= resp.status_code < 400:
                log.warning(f"HTTP GET 3xx redirect ({resp.status_code}) refused: {url}")
                return None
            if resp.status_code in self._passthrough_statuses:
                return resp
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException as e:
            log.warning(f"HTTP GET failed: {url} - {e}")
            return None

    def post(
        self,
        url: str,
        data: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        verify: Optional[Union[bool, str]] = None,
    ) -> Optional[requests.Response]:
        """POST request"""
        full_url = f"{self._base_url}{url}" if self._base_url else url
        verify_ssl = verify if verify is not None else self._verify_ssl
        try:
            resp = self._session.post(
                full_url,
                data=data,
                json=json,
                headers=headers,
                timeout=timeout or self._timeout,
                verify=verify_ssl,
            )
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException as e:
            log.warning(f"HTTP POST failed: {url} - {e}")
            return None

    def close(self) -> None:
        """Close Session"""
        self._session.close()

    def __enter__(self) -> "HttpClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

# Default headers
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*",
}

# Sina Finance client
sina_client = HttpClient(
    headers={**DEFAULT_HEADERS, "Referer": "https://finance.sina.com.cn"},
    timeout=10,
    max_retries=2,
)

# East Money client
eastmoney_client = HttpClient(
    headers={**DEFAULT_HEADERS, "Referer": "https://data.eastmoney.com/"},
    timeout=10,
    max_retries=2,
)

# ServerChan push client
serverchan_client = HttpClient(
    base_url="https://sctapi.ftqq.com",
    headers={**DEFAULT_HEADERS},
    timeout=10,
    max_retries=2,
)

# DeepSeek LLM client
llm_client = HttpClient(
    base_url="https://api.deepseek.com",
    headers={**DEFAULT_HEADERS, "Content-Type": "application/json"},
    timeout=30,
    max_retries=2,
)

# 同花顺官方金融数据服务 client（X-api-key 在 app.hithink 按次传入，避免 import 时序问题）
# allow_redirects=False：鉴权请求禁止跟随 3xx，防自定义头跨域泄露凭据（对齐上游 2026-12-18 安全修复）
# max_retries=0 + retry_statuses=[]：关闭 urllib3 层重试。上游限额返回 HTTP 429（code=4001，
# message 区分 rate_limited / daily_limited），urllib3 的 Retry 会按 Retry-After 头睡眠
# （2.6.3 上限 6 小时）且 raise_for_status 后 body 丢失；改由 app.hithink._get 统一处理
# （识别 daily_limited 进程级熔断、rate_limited 截断 Retry-After≤30s 退避）。
# passthrough_statuses={429}：429 原样返回 resp，供 _get 读取 code/message/request_id。
hithink_client = HttpClient(
    base_url="https://fuyao.aicubes.cn",
    headers={**DEFAULT_HEADERS},
    timeout=15,
    max_retries=0,
    allow_redirects=False,
    retry_statuses=[],
    passthrough_statuses={429},
)
