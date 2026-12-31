# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""翻译服务：FxTwitter 免费译文优先 + 严格对话模型过滤的 LLM 兜底。

设计要点（来自真实运行隐患）：
    用户机器启用 provider 列表的前两位可能是 openai_embedding / vllm_rerank。旧代码在配置的
    翻译模型失效时直接取 get_all_providers()[0] 会把文本发给 embedding 模型而报错。本模块
    只接受 provider_type == "chat_completion"（或经关键词黑名单确认非 embedding/rerank/tts/stt）的模型。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .models import TweetData
from .urls import (
    already_in_target_lang,
    build_translate_prompt,
    meaningful_text_length,
    normalize_translate_lang,
)

try:
    from astrbot.core.provider.entities import ProviderType

    _CHAT_PROVIDER_TYPE_VALUE = ProviderType.CHAT_COMPLETION.value
except Exception:  # 无 AstrBot 环境的纯离线单测
    _CHAT_PROVIDER_TYPE_VALUE = "chat_completion"

_NON_CHAT_ID_KEYWORDS = ("embed", "rerank", "tts", "stt", "whisper", "bge-", "bce-")
NON_CHAT_PROVIDER_TYPES = {"embedding", "rerank", "speech_to_text", "text_to_speech", "decision"}


def is_chat_provider(prov: Any) -> bool:
    """判断 provider 实例是否为可用于文本翻译的对话补全模型。"""
    if prov is None:
        return False
    pid = ""
    ptype = ""
    meta = getattr(prov, "meta", None)
    if callable(meta):
        try:
            meta = meta()
        except Exception:
            meta = None
    if meta is not None:
        pid = str(getattr(meta, "id", "") or "")
        raw_type = getattr(meta, "provider_type", None)
        ptype = str(getattr(raw_type, "value", raw_type) or "").strip().lower()
        if not pid:
            pid = str(getattr(meta, "type", "") or "")
    if not pid:
        cfg = getattr(prov, "provider_config", None)
        if isinstance(cfg, dict):
            pid = str(cfg.get("id") or "")
    # 显式 provider_type 优先
    if ptype == _CHAT_PROVIDER_TYPE_VALUE:
        # 即使声明 chat，若 id 明显含 embed/rerank 关键词仍需警惕（部分自定义网关类型标记不规范）
        lowered = pid.lower()
        if not any(k in lowered for k in ("embedding", "embed-", "rerank")):
            return True
        return False
    if ptype in NON_CHAT_PROVIDER_TYPES:
        return False
    # ptype 未知时退化为 ID 关键词黑名单
    lowered = pid.lower()
    return bool(pid) and not any(k in lowered for k in _NON_CHAT_ID_KEYWORDS)


class Translator:
    """管理 LLM 兜底翻译与免费译文重试。"""

    def __init__(
        self,
        context: Any,
        *,
        provider_id: str = "",
        timeout: float = 30.0,
        mode: str = "auto",
        allow_llm_fallback: bool = True,
        retry_free: int = 2,
        min_chars: int = 4,
        max_chars: int = 6000,
        logger: Any = None,
    ) -> None:
        self.context = context
        self.provider_id = (provider_id or "").strip()
        self.timeout = float(timeout)
        self.mode = mode if mode in ("off", "auto", "fxtwitter", "llm") else "auto"
        self.allow_llm_fallback = bool(allow_llm_fallback)
        self.retry_free = max(0, min(3, int(retry_free)))
        self.min_chars = max(0, int(min_chars))
        self.max_chars = max(200, int(max_chars))
        self.log = logger
        self.last_error = ""
        self.last_resolved_provider = ""
        self._provider_warned = False
        self._last_warn_ts = 0.0

    def _log_warn_throttled(self, msg: str) -> None:
        now = time.time()
        if now - self._last_warn_ts >= 300:
            self._last_warn_ts = now
            if self.log is not None:
                self.log.warning(msg)

    def _get_chat_provider_by_id(self, pid: str) -> Any | None:
        if not pid or self.context is None:
            return None
        getter = getattr(self.context, "get_provider_by_id", None)
        if callable(getter):
            try:
                prov = getter(pid)
                if prov is not None and is_chat_provider(prov):
                    return prov
            except Exception:
                pass
        # 回退遍历可用 provider（兼容低版本 context 无 get_provider_by_id 或 inst_map 延迟加载）
        try:
            for p in self.context.get_all_providers() or []:
                meta = p.meta() if callable(getattr(p, "meta", None)) else None
                mid = str(getattr(meta, "id", "") or "") if meta is not None else ""
                if mid == pid and is_chat_provider(p):
                    return p
        except Exception:
            pass
        return None

    def resolve_provider(self, umo: str | None = None) -> tuple[str, Any | None]:
        """返回 (provider_id, provider_obj)，保证只返回对话补全模型。"""
        # 1) 用户显式指定
        if self.provider_id:
            prov = self._get_chat_provider_by_id(self.provider_id)
            if prov is not None:
                self.last_resolved_provider = self.provider_id
                return self.provider_id, prov
            if not self._provider_warned and self.log is not None:
                self._provider_warned = True
                self.log.warning(
                    f"[x_tweet] 配置的翻译模型 {self.provider_id} 不存在或不是对话模型，尝试回退到当前会话/可用对话模型"
                )

        # 2) 当前会话正在使用的模型（若也是对话模型）
        if umo and hasattr(self.context, "get_using_provider"):
            try:
                cur = self.context.get_using_provider(umo)
                if cur is not None and is_chat_provider(cur):
                    meta = cur.meta()
                    cid = str(getattr(meta, "id", "") or "")
                    if cid:
                        self.last_resolved_provider = cid
                        return cid, cur
            except Exception:
                pass

        # 3) 列表里第一个通过严格对话过滤的模型（绝不盲取 [0]）
        try:
            for p in self.context.get_all_providers() or []:
                if is_chat_provider(p):
                    meta = p.meta()
                    cid = str(getattr(meta, "id", "") or "")
                    if cid:
                        self.last_resolved_provider = cid
                        return cid, p
        except Exception as exc:
            self.last_error = f"读取可用模型列表失败：{type(exc).__name__}"

        self.last_resolved_provider = ""
        return "", None

    async def translate_llm(self, text: str, target_lang: str, source_lang: str = "", umo: str | None = None) -> str:
        """直接调用 LLM 翻译（超时可取消，失败返回空串）。"""
        if not text or not text.strip():
            return ""
        target = normalize_translate_lang(target_lang)
        pid, prov = self.resolve_provider(umo)
        if not pid or prov is None:
            self.last_error = "没有可用的对话模型用于翻译"
            self._log_warn_throttled(
                "[x_tweet] 无法翻译：未找到任何可用的对话补全模型（已跳过 embedding/rerank/tts 模型）"
            )
            return ""
        prompt = build_translate_prompt(text[: self.max_chars], target, source_lang)
        try:
            llm_resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=pid,
                    prompt=prompt,
                    system_prompt="你是一名专业的推文翻译器，只输出译文，不添加任何解释或格式。",
                ),
                timeout=self.timeout,
            )
        except asyncio.TimeoutError:
            self.last_error = f"翻译模型超时（{pid}）"
            self._log_warn_throttled(f"[x_tweet] 大模型翻译超时：{pid}")
            return ""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"翻译模型调用异常：{type(exc).__name__}"
            self._log_warn_throttled(f"[x_tweet] 大模型翻译失败（{pid}）：{type(exc).__name__}")
            return ""

        out = str(getattr(llm_resp, "completion_text", "") or "").strip()
        if out.startswith("```") and out.endswith("```"):
            out = out.strip("`").strip()
            if out.lower().startswith(("zh", "en", "ja")) and "\n" in out:
                out = out.split("\n", 1)[1].strip()
        if not out or out.strip() == (text or "").strip():
            return ""
        return out

    async def enrich_tweet(
        self,
        data: TweetData,
        target_lang: str,
        *,
        chain: Any = None,
        umo: str | None = None,
        deadline: float | None = None,
    ) -> TweetData:
        """为 TweetData 补齐译文（原地填充 translation_text 等字段并返回）。

        - mode=off：不动；
        - 正文已在目标语言：不翻译；
        - 免费翻译（fx）：data 已带 translation_text 则用之，否则通过 chain 向 FxTwitter 重试；
        - llm / auto：免费译文仍缺失且满足阈值时回退 LLM。
        """
        target = normalize_translate_lang(target_lang)
        if self.mode == "off" or not data.ok or not data.text:
            return data
        if already_in_target_lang(data, target):
            return data

        use_free = self.mode in ("auto", "fxtwitter")
        use_llm = self.mode == "llm" or (self.mode == "auto" and self.allow_llm_fallback)

        if (
            use_free
            and data.translated
            and (data.translation_lang or target).lower().split("-")[0] == target.split("-")[0]
        ):
            return data

        # 免费译文重试（仅当源为 fxtwitter/mirror 且 lang 字段非空，或当前 source 支持免费译文时）
        if use_free and chain is not None and self.retry_free > 0:
            for attempt in range(1, self.retry_free + 1):
                if deadline is not None and (deadline - time.monotonic()) < 4.0:
                    break
                await asyncio.sleep(min(2.0, 0.4 * attempt))
                try:
                    retry = await chain.retry_free_translation_once(data.tweet_id, target, timeout=10.0)
                except Exception:
                    continue
                if retry.ok and retry.translated:
                    data.translation_text = retry.translation_text
                    data.translation_lang = retry.translation_lang
                    data.translation_provider = retry.translation_provider
                    data.translation_source_lang = retry.translation_source_lang
                    if retry.text and len(retry.text) >= len(data.text):
                        data.text = retry.text
                    break

        if data.translated:
            return data

        if not use_llm:
            return data
        # 短文本阈值保护（fxtwitter 模式外才用阈值）
        if self.mode != "llm" and self.min_chars > 0:
            effective = meaningful_text_length(data.text)
            if effective < self.min_chars:
                return data

        translated = await self.translate_llm(data.text, target, data.lang, umo=umo)
        if translated and translated.strip() != data.text.strip():
            data.translation_text = translated
            data.translation_lang = target
            data.translation_provider = self.last_resolved_provider or "llm"
            data.translation_source_lang = data.lang
        return data


__all__ = ["Translator", "is_chat_provider"]
