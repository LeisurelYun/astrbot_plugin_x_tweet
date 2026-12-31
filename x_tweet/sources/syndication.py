# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""Syndication CDN 备用源（X 官方嵌入端点，无需密钥）。"""

from __future__ import annotations

import html
import time
from typing import Any, Callable, Optional

import httpx

from ..models import TweetData
from ..urls import (
    DEFAULT_USER_AGENT,
    _to_int,
    build_tweet_url,
    clean_str,
    clean_tweet_text,
    generate_syndication_token,
    parse_twitter_time,
    truncate_text,
    truthy,
)
from .base import SYNDICATION_API, default_headers, fetch_json


def clean_syndication_text_info(payload: dict[str, Any]) -> tuple[str, bool]:
    """返回 (正文文本, 是否被截断)。

    注意：超长推文的 display_text_range 是可见展示区间，text 末尾可能含 t.co 媒体短链；
    判定截断时结合 display_text_range 右端小于正文字符长度且存在 note_tweet/长文迹象，
    以及原逻辑的右端越界判断（兼容官方嵌入端点常见截断格式），避免普通回复 @前缀 被误判为截断。
    """
    text = payload.get("text") or ""
    if not isinstance(text, str):
        return "", False
    truncated = False
    text_range = payload.get("display_text_range")
    if isinstance(text_range, list) and len(text_range) == 2:
        start = max(0, _to_int(text_range[0]) or 0)
        end = _to_int(text_range[1])
        if end is None:
            end = len(text)
        # 只有当正文总长度明显超出可见右端（差值大于末尾普通短链/余量，或带超长截断标记）时判为截断
        trailing = text[end:]
        has_only_tco_tail = len(trailing.strip()) <= 24 and trailing.strip().startswith("https://t.co/")
        if end < len(text) and not (text_range[0] in (0, None) and has_only_tco_tail):
            truncated = True
        if 0 <= start < end:
            text = text[start:end]

    # entities.urls 还原短链
    entities = payload.get("entities") or {}
    urls = entities.get("urls") if isinstance(entities, dict) else None
    for item in urls or []:
        if not isinstance(item, dict):
            continue
        short = item.get("url") or ""
        expanded = item.get("expanded_url") or ""
        if short and expanded and short in text:
            text = text.replace(short, expanded)
    return clean_tweet_text(html.unescape(text).strip()), truncated


def collect_syndication_media(
    payload: dict[str, Any],
) -> tuple[list[str], list[str], list[str]]:
    images: list[str] = []
    videos: list[str] = []
    thumbnails: list[str] = []

    def _add(bucket: list[str], url: Any) -> None:
        if isinstance(url, str) and url.startswith("http") and url not in bucket:
            bucket.append(url)

    for item in payload.get("mediaDetails") or []:
        if not isinstance(item, dict):
            continue
        media_url = item.get("media_url_https") or ""
        item_type = (item.get("type") or "").lower()
        if item_type == "photo":
            _add(images, media_url)
        elif item_type in ("video", "animated_gif"):
            chosen = ""
            best_rate = -1
            info = item.get("video_info")
            for variant in (info.get("variants") if isinstance(info, dict) else None) or []:
                if not isinstance(variant, dict):
                    continue
                if (variant.get("content_type") or "").lower() != "video/mp4":
                    continue
                rate = _to_int(variant.get("bitrate")) or 0
                if rate >= best_rate:
                    best_rate = rate
                    chosen = variant.get("url") or ""
            _add(videos, chosen)
            _add(thumbnails, media_url)

    for item in payload.get("photos") or []:
        if isinstance(item, dict):
            _add(images, item.get("url") or item.get("media_url_https"))
        elif isinstance(item, str):
            _add(images, item)
    entities = payload.get("entities")
    if isinstance(entities, dict):
        for item in entities.get("media") or []:
            if isinstance(item, dict):
                _add(images, item.get("media_url_https"))
    return images, videos, thumbnails


class SyndicationSource:
    key = "syndication"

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

    async def fetch_status(self, tweet_id: str, *, translate_lang: str = "", timeout: float = 20.0) -> TweetData:
        token = generate_syndication_token(tweet_id)
        params = {"id": tweet_id, "token": token or "x", "lang": "en"}
        h = default_headers(self.user_agent)
        h["Referer"] = "https://platform.twitter.com/"
        payload, err = await fetch_json(
            self.client,
            SYNDICATION_API,
            params=params,
            headers=h,
            timeout=timeout,
            retry_transient=0,
            abort_check=self.abort_check,
        )
        if err is not None:
            return TweetData(tweet_id=tweet_id).set_error(
                f"Syndication：{err.message}", kind=err.kind, retry_after=err.retry_after
            )
        return self.parse_payload(payload, tweet_id)

    def parse_payload(self, payload: Any, tweet_id: str) -> TweetData:
        data = TweetData(tweet_id=tweet_id, url=build_tweet_url(None, tweet_id))
        if not isinstance(payload, dict):
            return data.set_error("Syndication 接口未返回推文数据")
        typename = str(payload.get("__typename") or "")
        if typename and typename != "Tweet":
            # TweetUnavailable / TweetTombstone 等不可用类型
            from ..errors import ErrorKind

            k = ErrorKind.PRIVATE if "Unavailable" in typename or "Protected" in typename else ErrorKind.NOT_FOUND
            return data.set_error(f"推文不可用（{typename}）", kind=k)

        user = payload.get("user") or {}
        data.text, data.text_truncated = clean_syndication_text_info(payload)
        data.author_name = clean_str(user.get("name"))
        data.author_screen_name = clean_str(user.get("screen_name"))
        data.author_avatar = clean_str(user.get("profile_image_url_https"))
        data.author_verified = truthy(user.get("is_blue_verified")) or truthy(user.get("verified"))
        data.created_timestamp = parse_twitter_time(payload.get("created_at"))
        data.lang = clean_str(payload.get("lang"))
        data.likes = _to_int(payload.get("favorite_count"))
        data.bookmarks = _to_int(payload.get("bookmark_count"))
        data.retweets = _to_int(payload.get("retweet_count"))
        data.replies = _to_int(payload.get("conversation_count")) or _to_int(payload.get("reply_count"))
        data.views = None
        data.is_note_tweet = False
        data.possibly_sensitive = truthy(payload.get("possibly_sensitive"))
        data.images, data.videos, data.video_thumbnails = collect_syndication_media(payload)

        quoted = payload.get("quoted_tweet")
        if isinstance(quoted, dict) and quoted:
            qid = str(quoted.get("id_str") or "")
            quoted_data = self.parse_payload(quoted, qid)
            if quoted_data.ok:
                data.quote_id = quoted_data.tweet_id
                data.quote_url = quoted_data.url
                prefix = f"@{quoted_data.author_screen_name}: " if quoted_data.author_screen_name else ""
                data.quote_text = truncate_text(prefix + (quoted_data.text or ""), 500)
                data.quote_images = quoted_data.images
                data.quote_videos = quoted_data.videos
                data.quote_video_thumbnails = quoted_data.video_thumbnails
            else:
                data.quote_id = qid
                data.quote_url = build_tweet_url(None, qid) if qid else ""

        reply_to_id = str(payload.get("in_reply_to_status_id_str") or "")
        parent = payload.get("parent")
        if not reply_to_id and isinstance(parent, dict):
            reply_to_id = str(parent.get("id_str") or "")
        data.reply_to_id = reply_to_id
        data.reply_to_author = clean_str(payload.get("in_reply_to_screen_name"))
        if data.reply_to_id:
            data.reply_to_url = build_tweet_url(data.reply_to_author or None, data.reply_to_id)

        data.text = clean_tweet_text(data.text)
        if not data.text and not data.has_any_media:
            return data.set_error("推文内容为空（可能是纯转推或已被删除）")
        data.url = build_tweet_url(data.author_screen_name or None, data.tweet_id)
        data.source = "syndication"
        data.fetched_at = time.time()
        return data


__all__ = ["SyndicationSource"]
