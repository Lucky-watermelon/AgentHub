"""HTTP 工具的 SSRF 防护：拦截指向本机 / 内网 / 云元数据的 endpoint。

工具 endpoint 由管理面配置，仍可能被诱导指向敏感地址（如 169.254.169.254
云元数据、127.0.0.1 本机服务）。默认拦截私网与保留地址段，
可用 ``AH_HTTP_TOOL_ALLOW_PRIVATE=true`` 显式放行（本地联调场景）。
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from .config import settings


class SsrfBlocked(Exception):
    """endpoint 被 SSRF 防护拦截。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _blocked_networks() -> list[ipaddress._BaseNetwork]:
    return [
        ipaddress.ip_network("0.0.0.0/8"),
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("100.64.0.0/10"),   # 运营商级 NAT / 云元数据常用段
        ipaddress.ip_network("127.0.0.0/8"),     # 本机回环
        ipaddress.ip_network("169.254.0.0/16"),  # 链路本地 / 云元数据
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
        ipaddress.ip_network("::1/128"),
        ipaddress.ip_network("fc00::/7"),        # IPv6 ULA
        ipaddress.ip_network("fe80::/10"),       # IPv6 链路本地
    ]


def check_endpoint(url: str) -> str:
    """校验 HTTP 工具 endpoint；返回规范化的 URL，被拦截时抛 SsrfBlocked。"""
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SsrfBlocked(f"仅支持 http/https：{url}")
    host = parsed.hostname
    if not host:
        raise SsrfBlocked(f"缺少主机名：{url}")

    if settings.http_tool_allow_private:
        return url

    # 字面量 IP 直接判断
    try:
        addr = ipaddress.ip_address(host)
        for net in _blocked_networks():
            if addr in net:
                raise SsrfBlocked(f"目标地址 {host} 属于内网 / 保留地址段，已拦截")
        return url
    except ValueError:
        pass  # 非 IP，走 DNS 解析

    # 域名：解析后逐个 IP 判断，避免 DNS 重绑定绕过
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise SsrfBlocked(f"主机名无法解析：{host}（{exc}）") from exc
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        for net in _blocked_networks():
            if addr in net:
                raise SsrfBlocked(f"主机 {host} 解析到内网 / 保留地址 {addr}，已拦截")
    return url
