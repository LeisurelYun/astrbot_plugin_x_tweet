# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""FxTwitter 主站源：v2（支持免费译文）→ v1 降级，附带主页/时间线/typeahead 接口。"""

from __future__ import annotations

import urllib.parse
from typing import Any, Callable, Optional

import httpx

from ..models import ProfileData, TweetData
from ..urls import DEFAULT_USER_AGENT, build_tweet_url, clean_str, to_int, truthy
from .base import (
    PROFILE_API,
    SEARCH_STATUSES_API,
    TWEET_API_V1,
    TWEET_API_V2,
    TYPEAHEAD_API,
    apply_fx_translation,
    default_headers,
    fetch_json,
    fill_from_fx_tweet,
)


class FxTwitterSource:
    key = "fxtwitter"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.client = client
        self.user_agent = user_agent
        self.abort_check = abort_check
        self.v2_available: bool | None = None

    def _headers(self) -> dict[str, str]:
        return default_headers(self.user_agent)

    async def _get_tweet_payload(
        self, url: str, tweet_id: str, timeout: float, translate_lang: str = ""
    ) -> tuple[TweetData, dict[str, Any]]:
        data = TweetData(tweet_id=tweet_id, url=build_tweet_url(None, tweet_id))
        full_url = url
        if translate_lang:
            full_url = f"{url}?lang={urllib.parse.quote(translate_lang)}"
        payload, err = await fetch_json(
            self.client, full_url, headers=self._headers(), timeout=timeout, abort_check=self.abort_check
        )
        if err is not None:
            data.set_error(err.message, kind=err.kind, retry_after=err.retry_after)
            return data, {}
        if not isinstance(payload, dict):
            data.set_error("接口返回格式不是 JSON 对象")
            return data, {}
        tweet = payload.get("tweet") or payload.get("status") or {}
        if not isinstance(tweet, dict) or not tweet:
            message = payload.get("message") or "接口未返回推文数据"
            from ..errors import classify_error

            data.set_error(f"解析失败：{message}", kind=classify_error(str(message)))
            return data, {}
        fill_from_fx_tweet(data, tweet, source="fxtwitter")
        return data, tweet

    async def _fetch_v2(self, tweet_id: str, translate_lang: str, timeout: float) -> TweetData:
        data, tweet = await self._get_tweet_payload(
            TWEET_API_V2.format(tweet_id=tweet_id), tweet_id, timeout, translate_lang
        )
        if data.ok:
            apply_fx_translation(data, tweet)
        return data

    async def _fetch_v1(self, tweet_id: str, timeout: float) -> TweetData:
        data, _ = await self._get_tweet_payload(TWEET_API_V1.format(tweet_id=tweet_id), tweet_id, timeout)
        return data

    async def fetch_status(self, tweet_id: str, *, translate_lang: str = "", timeout: float = 20.0) -> TweetData:
        if self.v2_available is not False:
            data = await self._fetch_v2(tweet_id, translate_lang, timeout)
            if data.ok:
                self.v2_available = True
                return data
            # v2 明确不可用（服务端 404/5xx 且非推文被删语义不明时）才降级 v1；
            # 若错误是明确「推文不存在」仍尝试 v1 兜底一次再返回（与原版行为一致但只针对非私有错误）
            if data.kind.value in ("server", "not_found") and not self._aborted():
                v1 = await self._fetch_v1(tweet_id, timeout)
                if v1.ok:
                    self.v2_available = False
                return v1 if v1.ok else data
            return data
        return await self._fetch_v1(tweet_id, timeout)

    def _aborted(self) -> bool:
        return bool(self.abort_check and self.abort_check())

    async def fetch_profile(self, handle: str, *, timeout: float = 20.0) -> ProfileData:
        data = ProfileData(handle=handle, url=f"https://x.com/{handle}")
        payload, err = await fetch_json(
            self.client,
            PROFILE_API.format(handle=urllib.parse.quote(handle)),
            headers=self._headers(),
            timeout=timeout,
            abort_check=self.abort_check,
        )
        if err is not None:
            data.error = err.message
            data.error_kind = err.kind.value
            if err.kind.value == "private":
                data.error = f"@{handle} 的主页不可访问（可能是私有账号）"
            elif err.kind.value == "not_found":
                data.error = f"账号 @{handle} 不存在或已改名"
            return data
        user = payload.get("user") if isinstance(payload, dict) else None
        if not isinstance(user, dict) or not user:
            msg = str(payload.get("message") or "未知原因") if isinstance(payload, dict) else "未知原因"
            data.error = f"接口未返回账号数据（{msg}）"
            return data
        data.handle = clean_str(user.get("screen_name")).strip() or handle
        data.url = clean_str(user.get("url")) or f"https://x.com/{data.handle}"
        data.name = clean_str(user.get("name"))
        data.description = clean_str(user.get("description"))
        data.avatar = clean_str(user.get("avatar_url"))
        data.banner = clean_str(user.get("banner_url"))
        data.location = clean_str(user.get("location"))
        _w = user.get("website")
        if isinstance(_w, dict):
            data.website = clean_str(_w.get("expanded_url") or _w.get("url") or _w.get("display_url"))
        else:
            data.website = clean_str(_w)
        data.joined = clean_str(user.get("joined"))
        data.followers = to_int(user.get("followers"))
        data.following = to_int(user.get("following"))
        data.statuses = to_int(user.get("statuses"))
        data.likes = to_int(user.get("likes"))
        data.media_count = to_int(user.get("media_count"))
        verification = user.get("verification")
        if isinstance(verification, dict):
            data.verified = truthy(verification.get("verified"))
        else:
            data.verified = truthy(verification)
        data.protected = truthy(user.get("protected"))
        import time

        data.source = "fxtwitter"
        data.fetched_at = time.time()
        return data

    async def fetch_timeline(
        self,
        handle: str,
        *,
        with_replies: bool = True,
        since: Optional[int] = None,
        count: int = 30,
        lang: str = "",
        timeout: float = 20.0,
    ) -> tuple[list[dict[str, Any]], Optional[Exception]]:
        params: dict[str, str] = {
            "count": str(max(5, min(100, int(count)))),
            "with_replies": "1" if with_replies else "0",
        }
        if since:
            params["since"] = str(int(since))
        if lang:
            params["lang"] = lang
        payload, err = await fetch_json(
            self.client,
            SEARCH_STATUSES_API.format(handle=urllib.parse.quote(handle)),
            params=params,
            headers=self._headers(),
            timeout=timeout,
            abort_check=self.abort_check,
        )
        if err is not None:
            return [], err
        # 204 No Content 由 fetch_json 当非 JSON 处理前单独拦截？在上方 err.kind == SERVER 且 message 为非 JSON 时 204 为空正文，
        # 所以这里根据 payload 结构判断：无 results 则空列表
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            msg = str(payload.get("message") or "接口未返回 results") if isinstance(payload, dict) else "返回非对象"
            from ..errors import ParseError, ErrorKind

            return [], ParseError(ErrorKind.SERVER, msg)
        return [item for item in results if isinstance(item, dict)], None

    async def fetch_typeahead(
        self, keyword: str, limit: int, *, timeout: float = 20.0
    ) -> tuple[list[str], Optional[Exception]]:
        query = (keyword or "").strip()
        if not query:
            return [], None
        payload, err = await fetch_json(
            self.client,
            TYPEAHEAD_API,
            params={"q": query},
            headers=self._headers(),
            timeout=timeout,
            abort_check=self.abort_check,
        )
        if err is not None:
            return [], err
        users = payload.get("users") if isinstance(payload, dict) else None
        if not isinstance(users, list):
            return [], None
        handles: list[str] = []
        for user in users:
            if not isinstance(user, dict):
                continue
            h = str(user.get("screen_name") or "").strip()
            if h and h not in handles:
                handles.append(h)
                if len(handles) >= max(1, int(limit)):
                    break
        return handles, None


__all__ = ["FxTwitterSource"]
