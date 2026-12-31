# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""搜索语法解析与过滤纯逻辑（零 AstrBot 依赖，可独立单测）。"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from .urls import to_int as _url_to_int


DEFAULT_SOURCE_ORDER: list[str] = ["fxtwitter", "mirror", "syndication", "oembed"]
PARSE_SOURCE_CHOICES: dict[str, str] = {
    "fxtwitter": "FxTwitter 主站（v2 → v1，支持自带翻译）",
    "mirror": "镜像实例（vx 系 / FxTwitter 同构）",
    "syndication": "Syndication CDN（X 官方嵌入端点）",
    "oembed": "oEmbed（纯文本兜底）",
}


def _split_list_setting(raw: Any, pattern: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(item) for item in raw]
    text = str(raw).strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    text = text.replace("'", "").replace('"', "")
    return re.split(pattern, text)


def parse_account_list(raw: Any) -> list[str]:
    """把配置/参数里的账号列表归一化为不带 @ 的用户名列表。"""
    items = _split_list_setting(raw, r"[,，;；\s]+")
    accounts: list[str] = []
    for item in items:
        name = (item or "").strip()
        if not name:
            continue
        match = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})", name, re.IGNORECASE)
        if match:
            name = match.group(1)
        name = name.lstrip("@").strip()
        if re.fullmatch(r"[A-Za-z0-9_]{1,15}", name):
            if name.lower() not in {a.lower() for a in accounts}:
                accounts.append(name)
    return accounts


def parse_instance_list(raw: Any, validate_fn: Callable[[str], bool] | None = None) -> list[str]:
    items = _split_list_setting(raw, r"[,，;；\s]+")
    instances: list[str] = []
    for item in items:
        url = (item or "").strip().rstrip("/")
        if not url:
            continue
        if validate_fn is not None and not validate_fn(url):
            continue
        if url not in instances:
            instances.append(url)
    return instances


def parse_source_order_list(raw: Any) -> list[str]:
    items = _split_list_setting(raw, r"[,，;；\s]+")
    order: list[str] = []
    for item in items:
        key = (item or "").strip().lower()
        if key in PARSE_SOURCE_CHOICES and key not in order:
            order.append(key)
    return order


def parse_keyword_list(raw: Any) -> list[str]:
    items = _split_list_setting(raw, r"[,，;；\n]+")
    keywords: list[str] = []
    for item in items:
        word = (item or "").strip().lower()
        if word and word not in keywords:
            keywords.append(word)
    return keywords


def match_keywords(text: str, keywords: list[str]) -> Optional[str]:
    if not keywords:
        return None
    haystack = (text or "").lower()
    for word in keywords:
        if word in haystack:
            return word
    return None


def _default_parse_account_list(raw: Any) -> list[str]:
    return parse_account_list(raw)


def _default_match_keywords(text: str, keywords: list[str]) -> Optional[str]:
    return match_keywords(text, keywords)


def parse_search_query(
    raw: str,
    *,
    parse_account_list: Callable[[Any], list[str]] | None = None,
    to_int: Callable[[Any], Optional[int]] | None = None,
) -> tuple[list[str], list[str], list[str], int]:
    """解析 `from:账号 -排除词 min_faves:N 关键词` 语法。

    返回 (账号列表, 关键词, 排除词, 点赞门槛)。默认使用内置解析器，兼容旧测试注入参数。
    """
    pa = parse_account_list or _default_parse_account_list
    ti = to_int or _url_to_int
    accounts: list[str] = []
    keywords: list[str] = []
    excludes: list[str] = []
    min_faves = 0
    for token in (raw or "").split():
        if not token:
            continue
        lowered = token.lower()
        if lowered.startswith("from:"):
            accounts.extend(pa(token[5:]))
        elif lowered.startswith(("min_faves:", "minlikes:")):
            min_faves = ti(token.split(":", 1)[1]) or 0
        elif token.startswith("-") and len(token) > 1:
            excludes.append(token[1:].lower())
        elif token.startswith("@"):
            accounts.extend(pa(token))
        else:
            keywords.append(token.lower())
    # 去重保序
    seen: set[str] = set()
    accounts = [a for a in accounts if not (a.lower() in seen or seen.add(a.lower()))]
    return accounts, keywords, excludes, max(0, int(min_faves))


def status_passes_filters(
    status: dict[str, Any],
    required: list[str],
    blocked: list[str],
    excluded: Optional[list[str]] = None,
    min_likes: int = 0,
    *,
    match_keywords: Callable[[str, list[str]], Optional[str]] | None = None,
    to_int: Callable[[Any], Optional[int]] | None = None,
) -> tuple[bool, str]:
    """过滤优先级：黑名单 → 排除词 → 点赞门槛 → 白名单关键词。"""
    mk = match_keywords or _default_match_keywords
    ti = to_int or _url_to_int
    text = status.get("text") or ""
    if blocked and mk(text, blocked):
        return False, ""
    if excluded and mk(text, excluded):
        return False, ""
    if min_likes > 0:
        likes = ti(status.get("favorite_count") if "favorite_count" in status else status.get("likes"))
        if likes is not None and likes < min_likes:
            return False, ""
    if required:
        hit = mk(text, required)
        if not hit:
            return False, ""
        return True, hit
    return True, ""


__all__ = [
    "PARSE_SOURCE_CHOICES",
    "DEFAULT_SOURCE_ORDER",
    "parse_search_query",
    "status_passes_filters",
    "parse_account_list",
    "parse_instance_list",
    "parse_source_order_list",
    "parse_keyword_list",
    "match_keywords",
]
