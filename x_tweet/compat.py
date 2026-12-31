# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""AstrBot 跨版本兼容层（唯一集中处理版本差异的模块）。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)


def _detect_ab_version() -> tuple[str, tuple[int, ...]]:
    raw = ""
    try:
        import astrbot

        raw = str(getattr(astrbot, "__version__", "") or "")
    except Exception:
        raw = ""
    if not raw or raw == "0":
        # v4.20 等版本版本号定义在 core/config/default.py 的 VERSION（= __version__）
        try:
            from astrbot.core.config.default import VERSION as _VER

            raw = str(_VER or "")
        except Exception:
            raw = ""
    if not raw:
        try:
            from importlib.metadata import version as _meta_ver

            raw = str(_meta_ver("astrbot") or "")
        except Exception:
            raw = "0.0.0"
    nums = tuple(int(x) for x in re.findall(r"\d+", raw)[:3])
    while len(nums) < 3:
        nums += (0,)
    return raw, nums


AB_VERSION_STR, AB_VERSION = _detect_ab_version()

try:
    import astrbot.api.message_components as Comp
except Exception:  # pragma: no cover
    Comp = None  # type: ignore

try:
    from astrbot.api import AstrBotConfig, logger
except Exception:  # pragma: no cover
    from typing import Any as AstrBotConfig

    logger = _logger  # type: ignore

try:
    from astrbot.api.event import AstrMessageEvent, filter
except Exception:  # pragma: no cover
    AstrMessageEvent = Any  # type: ignore
    filter = None  # type: ignore

try:
    from astrbot.api.event import MessageChain
except Exception:  # pragma: no cover
    try:
        from astrbot.core.message.message_event_result import MessageChain
    except Exception:
        MessageChain = None  # type: ignore

try:
    from astrbot.api.star import Context, Star
except Exception:  # pragma: no cover
    Context = Any  # type: ignore
    Star = object  # type: ignore

try:
    from astrbot.api.star import StarTools
except Exception:  # pragma: no cover
    StarTools = None  # type: ignore


def _detect_buttons() -> bool:
    if AB_VERSION < (4, 29, 0) or filter is None or Comp is None:
        return False
    return callable(getattr(filter, "button_action", None)) and hasattr(Comp, "Button") and hasattr(Comp, "ActionRow")


HAS_BUTTONS: bool = _detect_buttons()
HAS_KV_STORE: bool = Star is not object and hasattr(Star, "put_kv_data") and hasattr(Star, "get_kv_data")


def passthrough_decorator(fn: Callable) -> Callable:
    """原样返回函数、不附加任何 AstrBot handler metadata 的装饰器。"""
    return fn


def optional_button_action(*action_ids: str | None) -> Callable:
    """注册按钮回调装饰器。

    - AstrBot >= 4.29：为每个传入的 action_id 调用 filter.button_action(action_id)(fn)；
      若全部 action_ids 为 None 则只调用一次 filter.button_action(None)(fn)（通配匹配全部按钮，
      由插件内部按 interaction.data 里的 op 字段分发——推荐用法）。
    - AstrBot < 4.29：返回原函数，不挂载任何 handler metadata，绝不触发 AttributeError。
    """
    if not HAS_BUTTONS:
        return passthrough_decorator

    ids = [a for a in action_ids] or [None]

    def decorator(fn: Callable) -> Callable:
        decorated = fn
        # 从后往前叠，保证多个 action_id 都能命中同一方法
        for aid in reversed(ids):
            decorated = filter.button_action(action_id=aid)(decorated)  # type: ignore[union-attr]
        return decorated

    return decorator


def get_ctx_config(context: Any, umo: str | None = None) -> Any:
    getter = getattr(context, "get_config", None)
    if not callable(getter):
        return None
    if umo is not None:
        try:
            return getter(umo)
        except TypeError:
            return getter()
    return getter()


def has_overridden_react(event: Any) -> bool:
    """判断事件子类是否真正覆写了 react()（基类默认实现会退化成发普通消息，很吵）。"""
    method = getattr(event, "react", None)
    if not callable(method):
        return False
    try:
        cls_method = getattr(type(event), "react", None)
        base = method.__self__.__class__  # bound method
        for klass in base.__mro__:
            if klass.__name__ == "AstrMessageEvent":
                return cls_method is not getattr(klass, "react", None)
    except Exception:
        pass
    # fallback：看所在模块是否为 base astr_message_event
    mod = getattr(type(event).react, "__module__", "") if hasattr(type(event), "react") else ""
    return not mod.endswith("platform.astr_message_event")


def storage_data_dir(plugin_name: str, fallback_data_dir: Path | None = None) -> Path:
    """获取插件专属数据目录（StarTools.get_data_dir → data/plugin_data/<name> → home/.astrbot）。"""
    if StarTools is not None and hasattr(StarTools, "get_data_dir"):
        try:
            p = Path(StarTools.get_data_dir(plugin_name))
            p.mkdir(parents=True, exist_ok=True)
            return p
        except Exception as exc:
            _logger.debug("StarTools.get_data_dir 不可用，回退路径：%s", type(exc).__name__)
    base = fallback_data_dir
    if base is None:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            base = Path(get_astrbot_data_path())
        except Exception:
            base = Path.home() / ".astrbot" / "data"
    p = Path(base) / "plugin_data" / plugin_name
    p.mkdir(parents=True, exist_ok=True)
    return p


def astrbot_data_dir() -> Path:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path())
    except Exception:
        return Path.home() / ".astrbot" / "data"


def astrbot_config_dir() -> Path:
    """AstrBot 插件配置文件目录 data/config（注意 get_astrbot_config_path 返回的是目录）。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_config_path

        p = Path(get_astrbot_config_path())
        # 若未来某版本返回文件路径（以 .json 结尾）则取父目录
        return p.parent if p.suffix.lower() == ".json" else p
    except Exception:
        return Path.home() / ".astrbot" / "data" / "config"


__all__ = [
    "AB_VERSION_STR",
    "AB_VERSION",
    "HAS_BUTTONS",
    "HAS_KV_STORE",
    "optional_button_action",
    "passthrough_decorator",
    "get_ctx_config",
    "has_overridden_react",
    "storage_data_dir",
    "astrbot_data_dir",
    "astrbot_config_dir",
    "AstrBotConfig",
    "AstrMessageEvent",
    "MessageChain",
    "Context",
    "Star",
    "filter",
    "Comp",
    "logger",
]


def get_comp():
    """返回 message_components 模块；若首次导入时 AstrBot 尚未就绪则现场重试并回填缓存。"""
    global Comp
    if Comp is None:
        try:
            import astrbot.api.message_components as _m

            Comp = _m
        except Exception:
            return None
    return Comp
