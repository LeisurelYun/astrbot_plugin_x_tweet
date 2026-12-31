# -*- coding: utf-8 -*-
"""隔离的 OneBot 协议扩展：set_msg_emoji_like 与引用气泡链（仅 aiocqhttp 平台调用）。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

from ..urls import exc_text

_log = logging.getLogger("astrbot.plugin.astrbot_plugin_x_tweet")
EMOJI_ID_FALLBACKS: dict[str, str] = {"128077": "144"}


class OneBotActionError(Exception):
    """OneBot 协议端返回 retcode != 0 或抛 ActionFailed。"""


def _check_action_result(res: Any) -> Any:
    if isinstance(res, dict):
        status = str(res.get("status") or "").lower()
        retcode = res.get("retcode", 0)
        if status == "failed" or (isinstance(retcode, int) and retcode != 0):
            raise OneBotActionError(f"retcode={retcode}: {res.get('message') or 'ActionFailed'}"[:160])
    return res


def component_to_onebot_dict(comp: Any) -> Optional[dict]:
    """把标准消息组件转成 OneBot 段落（优先复用组件自带 toDict，本地路径转 file:/// URI）。"""
    ctype = getattr(comp, "type", None)
    kind = str(getattr(ctype, "value", ctype) or ctype or "").strip().lower()
    to_dict = getattr(comp, "toDict", None)
    seg = None
    if callable(to_dict):
        try:
            d = to_dict()
            if isinstance(d, dict) and d.get("type"):
                seg = dict(d)
        except Exception:
            seg = None
    text = getattr(comp, "text", None)
    if kind in ("plain", "text") or (not kind and isinstance(text, str)):
        t = str(text or "")
        return {"type": "text", "data": {"text": t}} if t.strip() else None
    if kind == "image":
        local_p = None
        for attr in ("path",):
            v = getattr(comp, attr, None)
            if v and Path(str(v)).is_absolute():
                local_p = Path(str(v))
        if seg is not None and isinstance(seg.get("data"), dict):
            f = str(seg["data"].get("file") or "")
        else:
            f = ""
        if local_p is not None and local_p.exists():
            f = local_p.resolve().as_uri()
        elif f and not f.startswith(("http://", "https://", "base64://", "file:///")):
            pp = Path(f)
            if pp.exists():
                f = pp.resolve().as_uri()
        if f:
            return {"type": "image", "data": {"file": f}}
        for attr in ("file", "path"):
            v = getattr(comp, attr, None)
            if v:
                sv = str(v)
                if not sv.startswith(("http://", "https://", "base64://", "file:///")):
                    sv = Path(sv).resolve().as_uri()
                return {"type": "image", "data": {"file": sv}}
        return None
    if kind == "video":
        for attr in ("path", "file", "url"):
            v = getattr(comp, attr, None)
            if v:
                sv = str(v)
                if not sv.startswith(("http://", "https://", "base64://", "file:///")):
                    sv = Path(sv).resolve().as_uri()
                return {"type": "video", "data": {"file": sv}}
        return None
    if kind == "reply":
        rid = str(getattr(comp, "id", "") or "")
        if rid:
            return {"type": "reply", "data": {"id": rid}}
    return seg


class OneBotAdapter:
    """OneBot 专属适配器（只在 platform_name == aiocqhttp 时使用）。"""

    def __init__(self, logger: Any = None) -> None:
        self.log = logger or _log

    async def react_emoji(self, event: Any, emoji_id: str) -> bool:
        bot = getattr(event, "bot", None)
        action = getattr(bot, "call_action", None)
        if not callable(action):
            return False
        msg_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        if not msg_id:
            return False
        candidates = [str(emoji_id or "128077")]
        fb = EMOJI_ID_FALLBACKS.get(candidates[0])
        if fb and fb not in candidates:
            candidates.append(fb)
        for emoji in candidates:
            try:
                await action("set_msg_emoji_like", message_id=str(msg_id), emoji_id=str(emoji))
                return True
            except Exception as exc:
                self.log.debug("[x_tweet] 贴表情失败：%s", exc_text(exc))
        return False

    async def _send_raw_msg(self, bot: Any, event: Any, chain: list[Any], reply_to_id: str = "") -> str:
        action = getattr(bot, "call_action", None)
        if not callable(action):
            raise OneBotActionError("event.bot.call_action 不可用")
        segs = []
        if reply_to_id:
            segs.append({"type": "reply", "data": {"id": str(reply_to_id)}})
        for c in chain:
            s = component_to_onebot_dict(c)
            if s is not None:
                segs.append(s)
        if not segs:
            raise OneBotActionError("消息段为空")

        def _get(method: str) -> str:
            fn = getattr(event, method, None)
            try:
                return str(fn() or "") if callable(fn) else ""
            except Exception:
                return ""

        group_id = _get("get_group_id")
        sender_id = _get("get_sender_id")
        is_private = bool(getattr(event, "is_private_chat", lambda: False)())
        if group_id.isdigit() and not is_private:
            api, key, val = "send_group_msg", "group_id", int(group_id)
        elif sender_id.isdigit() or group_id.isdigit():
            target = sender_id if sender_id.isdigit() else group_id
            api, key, val = "send_private_msg", "user_id", int(target)
        else:
            raise OneBotActionError("会话 ID 非纯数字，无法走 OneBot 协议发送")

        payload: dict[str, Any] = {key: val, "message": segs}
        self_id = _get("get_self_id")
        if self_id.isdigit():
            payload["self_id"] = int(self_id)

        res = await action(api, **payload)
        res = _check_action_result(res)
        if isinstance(res, dict):
            data = res.get("data", res)
            if isinstance(data, dict) and data.get("message_id") is not None:
                return str(data["message_id"])
            if res.get("message_id") is not None:
                return str(res["message_id"])
        return ""

    async def send_bubble_thread(self, event: Any, layers: list[tuple[list[Any], str]]) -> tuple[bool, int, str]:
        """逐层发送引用气泡。任何一层失败立即停止，返回 (全部成功, 已发层数, 错误原因)。"""
        bot = getattr(event, "bot", None)
        last_id = ""
        sent = 0
        for chain, start_reply in layers:
            rid = start_reply or last_id
            try:
                new_id = await self._send_raw_msg(bot, event, chain, reply_to_id=rid)
            except Exception as exc:
                err = exc_text(exc)
                self.log.info("[x_tweet] OneBot 引用气泡链中断（已发 %s 层），回退剩余层：%s", sent, err)
                return False, sent, err
            if new_id:
                last_id = new_id
            sent += 1
        return True, sent, ""


__all__ = ["OneBotAdapter", "OneBotActionError"]
