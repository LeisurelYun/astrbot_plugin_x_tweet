# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""镜像实例轮询源（兼容 FxTwitter 同构与 vx 系两种格式）。"""

from __future__ import annotations

from typing import Any, Callable, Optional

import httpx

from ..errors import ErrorKind, classify_error
from ..models import TweetData
from ..net import is_allowed_url
from ..search import parse_instance_list
from ..urls import DEFAULT_USER_AGENT, build_tweet_url
from .base import VX_MIRROR_REFERER, default_headers, fetch_json, fill_from_fx_tweet, parse_vx_payload

MIRROR_NOT_CONFIGURED_ERROR = "未配置任何镜像实例"


class MirrorSource:
    key = "mirror"

    def __init__(
        self,
        client: httpx.AsyncClient,
        instances: list[str] | str | None = None,
        *,
        enabled: bool = True,
        user_agent: str = DEFAULT_USER_AGENT,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.client = client
        self.enabled = enabled
        self.user_agent = user_agent
        self.abort_check = abort_check
        self.instances: list[str] = parse_instance_list(
            instances or [],
            validate_fn=lambda u: is_allowed_url(u, allow_any_host=True),
        )

    def _headers(self) -> dict[str, str]:
        h = default_headers(self.user_agent)
        h["Referer"] = VX_MIRROR_REFERER  # vx 系不带 Referer 会返回 403
        return h

    def _parse_mirror_payload(self, payload: Any, tweet_id: str) -> TweetData:
        if not isinstance(payload, dict):
            return TweetData(tweet_id=tweet_id).set_error("镜像返回格式无法识别", kind=ErrorKind.SERVER)
        # ① FxTwitter 同构：顶层 tweet / status
        tweet = payload.get("tweet") or payload.get("status")
        if isinstance(tweet, dict) and tweet:
            data = TweetData(tweet_id=tweet_id, url=build_tweet_url(None, tweet_id))
            fill_from_fx_tweet(data, tweet, source="mirror")
            return data
        # ② vx 系：顶层直接给推文字段
        if any(k in payload for k in ("user_screen_name", "media_extended", "date_epoch", "tweetURL")):
            return parse_vx_payload(payload, tweet_id)
        message = str(payload.get("message") or "接口未返回推文数据")
        return TweetData(tweet_id=tweet_id).set_error(f"解析失败：{message}", kind=classify_error(message))

    async def _fetch_once(self, url: str, tweet_id: str, timeout: float) -> TweetData:
        host = url.split("://", 1)[-1].split("/", 1)[0]
        payload, err = await fetch_json(
            self.client,
            url,
            headers=self._headers(),
            timeout=timeout,
            allow_suffixes=None,
            allow_hosts=(host,),
            retry_transient=0,
            abort_check=self.abort_check,
        )
        if err is not None:
            return TweetData(tweet_id=tweet_id).set_error(
                f"镜像 {host}：{err.message}", kind=err.kind, retry_after=err.retry_after
            )
        return self._parse_mirror_payload(payload, tweet_id)

    async def fetch_status(self, tweet_id: str, *, translate_lang: str = "", timeout: float = 20.0) -> TweetData:
        if not self.enabled or not self.instances:
            return TweetData(tweet_id=tweet_id).set_error(MIRROR_NOT_CONFIGURED_ERROR, kind=ErrorKind.NOT_CONFIGURED)
        # 把单源预算按实例分配，避免第 1 个坏镜像耗光整个 mirror 源的时间预算
        n = max(1, len(self.instances))
        per_inst_budget = max(3.0, min(timeout, timeout / min(n, 2)))
        errors: list[TweetData] = []
        for inst in self.instances:
            if self.abort_check and self.abort_check():
                break
            for pattern in ("/2/status/{tweet_id}", "/i/status/{tweet_id}"):
                url = inst.rstrip("/") + pattern.format(tweet_id=tweet_id)
                data = await self._fetch_once(url, tweet_id, per_inst_budget)
                if data.ok:
                    data.source = "mirror"
                    return data
                # 镜像不支持 v2 路径时 404 也尝试 v1；若是明确的账号私有则直接换下一镜像
                errors.append(data)
                if data.kind is ErrorKind.PRIVATE:
                    break
        if not errors:
            return TweetData(tweet_id=tweet_id).set_error("所有镜像实例均不可用", kind=ErrorKind.NETWORK)
        best = errors[-1]
        summary = "；".join(e.error for e in errors[:2] if e.error)
        # 选择最高优先级的错误类别用于上层决定是否早停
        kinds_priority = [
            ErrorKind.NOT_FOUND,
            ErrorKind.PRIVATE,
            ErrorKind.RATE_LIMITED,
            ErrorKind.TIMEOUT,
            ErrorKind.NETWORK,
            ErrorKind.SERVER,
        ]
        chosen_kind = best.kind
        for k in kinds_priority:
            if any(e.kind is k for e in errors):
                chosen_kind = k
                break
        return TweetData(tweet_id=tweet_id).set_error(summary or "所有镜像实例均不可用", kind=chosen_kind)


__all__ = ["MirrorSource", "MIRROR_NOT_CONFIGURED_ERROR"]
