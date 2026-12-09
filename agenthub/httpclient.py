"""共享 httpx 客户端：连接池复用 + 瞬时错误重试退避。

此前模型调用与 HTTP 工具每次请求都新建 ``httpx.Client``，高频场景下
TCP/TLS 握手开销显著。这里提供模块级共享客户端（带连接池），
并对 5xx / 连接错误 / 超时做有限次指数退避重试。

用法::

    from .httpclient import request
    resp = request("POST", url, json=body, headers=headers, timeout=60)
"""
from __future__ import annotations

import threading
import time
from typing import Any

import httpx

_client: httpx.Client | None = None
_client_lock = threading.Lock()

# 可重试的瞬时错误（连接失败、超时、5xx）
_RETRY_STATUSES = {500, 502, 503, 504}


def get_client() -> httpx.Client:
    """懒加载共享客户端；limits 放宽连接池以支撑并发运行。"""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = httpx.Client(
                    limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
                    timeout=httpx.Timeout(60.0, connect=10.0),
                    follow_redirects=False,
                )
    return _client


def close_client() -> None:
    """关闭共享客户端（应用停机时调用）。"""
    global _client
    with _client_lock:
        if _client is not None:
            _client.close()
            _client = None


def request(method: str, url: str, *, retries: int = 1, backoff_base: float = 0.3,
            raise_for_status: bool = True, **kwargs: Any) -> httpx.Response:
    """带重试的 HTTP 请求。

    - ``retries``：瞬时错误（连接 / 超时 / 5xx）的最大重试次数，默认 1；
    - 每次重试按 ``backoff_base * 2^n`` 退避；
    - 4xx 不重试（业务错误），直接返回响应供调用方判断。
    """
    client = get_client()
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = client.request(method, url, **kwargs)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(backoff_base * (2 ** attempt))
                continue
            raise
        if resp.status_code in _RETRY_STATUSES and attempt < retries:
            time.sleep(backoff_base * (2 ** attempt))
            continue
        if raise_for_status:
            resp.raise_for_status()
        return resp
    if last_exc is not None:
        raise last_exc
    raise httpx.HTTPError("请求失败")
