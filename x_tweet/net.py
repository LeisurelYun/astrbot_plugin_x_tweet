# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""外部 URL 安全校验、日志脱敏与统一 HTTP 客户端工厂（SSRF 防护核心）。"""

from __future__ import annotations

import ipaddress
from collections.abc import AsyncIterator, Iterable
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .errors import ErrorKind, ParseError
from .urls import DEFAULT_USER_AGENT

MEDIA_HOST_SUFFIXES: tuple[str, ...] = ("twimg.com",)
API_HOST_SUFFIXES: tuple[str, ...] = (
    "fxtwitter.com",
    "vxtwitter.com",
    "fixupx.com",
    "fixvx.com",
    "twimg.com",
    "twitter.com",
    "x.com",
    "t.co",
)


def _host_matches(host: str, suffixes: Iterable[str]) -> bool:
    host = host.lower().rstrip(".")
    for suffix in suffixes:
        suffix = suffix.lower().rstrip(".")
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


def _is_forbidden_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    )


def is_allowed_url(
    url: str,
    *,
    allow_suffixes: Iterable[str] = (),
    allow_hosts: Iterable[str] = (),
    require_https: bool = False,
    allow_any_host: bool = False,
) -> bool:
    if not url or not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if require_https and parts.scheme != "https":
        return False
    if parts.username or parts.password:
        return False
    host = parts.hostname
    if not host or _is_forbidden_ip(host):
        return False
    if allow_any_host:
        return True
    if _host_matches(host, allow_suffixes):
        return True
    allowed = {h.lower().rstrip(".") for h in allow_hosts if h}
    return host.lower().rstrip(".") in allowed


def is_safe_media_url(url: str) -> bool:
    return is_allowed_url(url, allow_suffixes=MEDIA_HOST_SUFFIXES)


def is_safe_api_url(url: str, *, allow_hosts: Iterable[str] = ()) -> bool:
    return is_allowed_url(url, allow_suffixes=API_HOST_SUFFIXES, allow_hosts=allow_hosts)


def is_safe_public_url(url: str) -> bool:
    return is_allowed_url(url, allow_any_host=True, require_https=True)


def redact_proxy(value: str) -> str:
    if not value:
        return ""
    try:
        parts = urlsplit(value.strip())
        host = parts.hostname or ""
        if not host:
            return "<已配置代理>"
        port = f":{parts.port}" if parts.port else ""
        scheme = parts.scheme or "http"
        return f"{scheme}://{host}{port}"
    except ValueError:
        return "<已配置代理>"


def redact_url(value: str, limit: int = 160) -> str:
    if not value:
        return ""
    try:
        parts = urlsplit(value.strip())
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        short = urlunsplit((parts.scheme, host + port, parts.path, "", ""))
        return short[:limit]
    except ValueError:
        return "<URL 已隐藏>"


def build_http_client(
    proxy: str = "",
    *,
    timeout: float = 20.0,
    user_agent: str = DEFAULT_USER_AGENT,
    follow_redirects: bool = False,
) -> httpx.AsyncClient:
    """构造插件统一使用的 httpx.AsyncClient（禁用自动重定向以便逐跳 SSRF 校验）。"""
    proxy = (proxy or "").strip()
    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout),
        "limits": httpx.Limits(max_connections=20, max_keepalive_connections=10),
        "follow_redirects": follow_redirects,
        "headers": {
            "User-Agent": user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    }
    if proxy:
        # 显式指定代理时，不走环境变量里的其它代理以免冲突
        kwargs["proxy"] = proxy
        kwargs["trust_env"] = False
    else:
        kwargs["trust_env"] = True
    return httpx.AsyncClient(**kwargs)


class UnsafeTargetError(ParseError):
    """目标 URL 未通过白名单/私网校验。"""

    def __init__(self, url: str, reason: str = "目标不在允许范围") -> None:
        super().__init__(ErrorKind.INVALID_INPUT, f"{reason}：{redact_url(url)}" if url else reason)


async def safe_request_stream(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    timeout: float = 20.0,
    headers: Optional[dict[str, str]] = None,
    max_redirects: int = 4,
    allow_hosts: Iterable[str] = (),
    allow_suffixes: Optional[Iterable[str]] = None,
    allow_any_host: bool = False,
    allow_private_host: bool = False,
    max_body_bytes: int | None = None,
) -> AsyncIterator[tuple[httpx.Response, str]]:
    """手动跟随重定向并逐跳复验 URL。

    - 首跳：当 allow_private_host=True 时放行管理员显式配置的本机/内网目标（如本地 t2i 服务）；
    - 后续每一跳：强制要求公网地址、无 userinfo；若指定了 allow_suffixes 或 allow_hosts 则必须落在白名单内。
    """
    current = url
    suffixes_tuple = tuple(allow_suffixes) if allow_suffixes is not None else None
    hosts_tuple = tuple(allow_hosts) if allow_hosts else ()

    for hop in range(max_redirects + 1):
        if hop == 0 and allow_private_host:
            ok = _is_valid_local_target(current)
        elif suffixes_tuple is not None:
            ok = is_allowed_url(current, allow_suffixes=suffixes_tuple, allow_hosts=hosts_tuple)
        elif hosts_tuple:
            ok = is_allowed_url(current, allow_hosts=hosts_tuple)
        else:
            ok = is_allowed_url(current, allow_any_host=allow_any_host)
        if not ok:
            raise UnsafeTargetError(current)

        async with client.stream(method, current, headers=headers, timeout=timeout, follow_redirects=False) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                if hop >= max_redirects:
                    raise ParseError(ErrorKind.NETWORK, "重定向次数过多")
                location = response.headers.get("location")
                if not location:
                    yield response, current
                    return
                nxt = urljoin(current, location)
                # 重定向目标一律要求公网（绝不带 userinfo、绝不进内网）
                if not is_allowed_url(nxt, allow_any_host=True):
                    raise UnsafeTargetError(nxt, "重定向目标被拒绝（仅允许公网 HTTP(S) 地址）")
                if suffixes_tuple is not None and not is_allowed_url(
                    nxt, allow_suffixes=suffixes_tuple, allow_hosts=hosts_tuple
                ):
                    raise UnsafeTargetError(nxt, "重定向目标不在域名白名单内")
                if hosts_tuple and suffixes_tuple is None and not is_allowed_url(nxt, allow_hosts=hosts_tuple):
                    raise UnsafeTargetError(nxt, "重定向目标不在指定主机内")
                current = nxt
                continue

            yield response, current
            return
    raise ParseError(ErrorKind.NETWORK, "重定向次数过多")


def _is_valid_local_target(url: str) -> bool:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and not parts.username and not parts.password


async def read_response_bytes_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """读取响应体并硬性限制总字节数，防内存放大。"""
    buf = bytearray()
    async for chunk in response.aiter_bytes(64 * 1024):
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ParseError(ErrorKind.SERVER, f"响应体超过大小限制（{max_bytes} 字节）")
    return bytes(buf)


__all__ = [
    "MEDIA_HOST_SUFFIXES",
    "API_HOST_SUFFIXES",
    "is_allowed_url",
    "is_safe_media_url",
    "is_safe_api_url",
    "is_safe_public_url",
    "redact_proxy",
    "redact_url",
    "build_http_client",
    "UnsafeTargetError",
    "safe_request_stream",
    "read_response_bytes_capped",
]
