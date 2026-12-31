# -*- coding: utf-8 -*-
"""平台能力矩阵（跨 AstrBot 版本安全）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


def _ver_tuple(v: str) -> tuple[int, ...]:
    nums = tuple(int(x) for x in re.findall(r"[0-9]+", str(v or "0"))[:3])
    return nums or (0,)


@dataclass(frozen=True)
class PlatformCaps:
    platform: str
    supports_forward: bool
    supports_callback_buttons: bool
    supports_url_buttons: bool
    supports_emoji_like: bool
    supports_bubble_chain: bool


def platform_caps(platform_name: str, ab_version: str = "4.29.4") -> PlatformCaps:
    p = (platform_name or "").strip().lower()
    ab = _ver_tuple(ab_version)
    is_onebot = p in ("aiocqhttp", "onebot11", "onebot")
    forward_platforms = {"aiocqhttp", "onebot11", "onebot", ""}
    supports_cb = ab >= (4, 29, 0) and p in {
        "qq_official",
        "qqofficial",
        "telegram",
        "discord",
        "lark",
        "feishu",
        "kook",
        "dingtalk",
        "slack",
        "satori",
        "wecom",
        "wecom_ai_bot",
        "webchat",
        "line",
        "mattermost",
        "misskey",
    }
    return PlatformCaps(
        platform=p,
        supports_forward=(p in forward_platforms) if p else True,
        supports_callback_buttons=supports_cb,
        supports_url_buttons=(ab >= (4, 29, 0)) and bool(p),
        supports_emoji_like=is_onebot,
        supports_bubble_chain=is_onebot,
    )


def event_platform_name(event: Any) -> str:
    getter = getattr(event, "get_platform_name", None)
    try:
        return str(getter() or "").strip().lower() if callable(getter) else ""
    except Exception:
        return ""


__all__ = ["PlatformCaps", "platform_caps", "event_platform_name"]
