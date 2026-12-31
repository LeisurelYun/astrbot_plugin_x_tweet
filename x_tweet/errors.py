# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""错误分类与异常定义（纯 Python，不依赖 AstrBot）。"""

from __future__ import annotations

import asyncio
from enum import Enum


class ErrorKind(str, Enum):
    """解析/下载失败的标准类别。"""

    PRIVATE = "private"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    NETWORK = "network"
    TIMEOUT = "timeout"
    SERVER = "server"
    SENSITIVE = "sensitive"
    BLOCKED = "blocked"
    INVALID_INPUT = "invalid_input"
    NOT_CONFIGURED = "not_configured"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class ParseError(Exception):
    """带 ErrorKind 的结构化异常，调用方无需解析中文文案决定控制流。"""

    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after
        self.cause = cause


_ERROR_RULES: tuple[tuple[tuple[str, ...], ErrorKind], ...] = (
    (("未配置", "not configured", "mirror_not_configured"), ErrorKind.NOT_CONFIGURED),
    (("限速", "频率", "频繁", "429", "too many", "rate limit"), ErrorKind.RATE_LIMITED),
    (("敏感", "sensitive", "nsfw", "成人内容"), ErrorKind.SENSITIVE),
    (("私有", "权限", "不可访问", "被限制", "forbidden", "private", "unauthorized", "401", "403"), ErrorKind.PRIVATE),
    (("不存在", "删除", "已被清理", "not found", "404", "gone"), ErrorKind.NOT_FOUND),
    (("超时", "timeout", "timed out"), ErrorKind.NETWORK),
    (("网络", "连接", "tls", "ssl", "dns", "reset", "中断", "断连", "closed", "connecterror"), ErrorKind.NETWORK),
    (
        (
            "http 5",
            "http 502",
            "http 503",
            "http 504",
            "500",
            "502",
            "503",
            "504",
            "服务暂时",
            "服务不可用",
            "服务异常",
        ),
        ErrorKind.SERVER,
    ),
)


def classify_error(text: str) -> ErrorKind:
    """兼容入口：把错误文案映射为 ErrorKind（新代码请优先用异常/状态码分类）。"""
    haystack = (text or "").strip().lower()
    if not haystack:
        return ErrorKind.UNKNOWN
    for keywords, kind in _ERROR_RULES:
        for keyword in keywords:
            if keyword in haystack:
                return kind
    return ErrorKind.UNKNOWN


def classify_status(status_code: int, body_text: str = "") -> ErrorKind:
    """按 HTTP 状态码精确分类。"""
    if status_code in (401, 403):
        return ErrorKind.PRIVATE
    if status_code in (404, 410):
        return ErrorKind.NOT_FOUND
    if status_code == 429:
        return ErrorKind.RATE_LIMITED
    if status_code in (408, 504):
        return ErrorKind.TIMEOUT
    if 500 <= status_code < 600:
        return ErrorKind.SERVER
    if status_code >= 400:
        body_kind = classify_error(body_text)
        return body_kind if body_kind is not ErrorKind.UNKNOWN else ErrorKind.SERVER
    return ErrorKind.UNKNOWN


def classify_exception(exc: BaseException | None) -> ErrorKind:
    """按异常对象类型分类，不依赖异常文案。"""
    if exc is None:
        return ErrorKind.UNKNOWN
    if isinstance(exc, ParseError):
        return exc.kind
    if isinstance(exc, (asyncio.CancelledError,)):
        return ErrorKind.CANCELLED
    try:
        import httpx

        if isinstance(exc, httpx.TimeoutException):
            return ErrorKind.TIMEOUT
        if isinstance(exc, (httpx.NetworkError, httpx.ProtocolError)):
            return ErrorKind.NETWORK
        if isinstance(exc, httpx.HTTPStatusError):
            return classify_status(exc.response.status_code)
    except Exception:
        pass
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return ErrorKind.TIMEOUT
    return classify_error(f"{type(exc).__name__}: {exc}")


def error_hint(kind: ErrorKind | str, tweet_id: str = "") -> str:
    """面向群友的简短提示。"""
    k = ErrorKind(kind) if not isinstance(kind, ErrorKind) else kind
    if k is ErrorKind.PRIVATE:
        return "⚠️ 这条推文无法访问，可能来自私有账号或已被限制。"
    if k is ErrorKind.NOT_FOUND:
        return "⚠️ 这条推文不存在或已被删除。"
    if k is ErrorKind.RATE_LIMITED:
        return "⚠️ 解析过于频繁，触发上游限速，请稍后再试。"
    if k in (ErrorKind.TIMEOUT, ErrorKind.NETWORK):
        return "⚠️ 解析超时或网络异常，可检查代理设置后稍后重试。"
    if k is ErrorKind.SERVER:
        return "⚠️ 上游服务暂时不可用，请稍后再试。"
    if k is ErrorKind.SENSITIVE:
        return "⚠️ 上游标记该内容为敏感内容，已按配置跳过解析。"
    if k is ErrorKind.BLOCKED:
        return "🚫 该内容命中黑名单规则，已跳过解析。"
    if k is ErrorKind.INVALID_INPUT:
        return "⚠️ 没能识别出有效的 X 推文链接。"
    detail = f"（推文 ID：{tweet_id}）" if tweet_id else ""
    return f"⚠️ 这条推文没能解析出来{detail}。"


__all__ = ["ErrorKind", "ParseError", "classify_error", "classify_status", "classify_exception", "error_hint"]
