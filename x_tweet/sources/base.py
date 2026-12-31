# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""数据源公共协议、FxTwitter/vx 字段映射与带 SSRF 防护的 JSON 请求助手。"""

from __future__ import annotations

import asyncio
import urllib.parse
from typing import Any, Callable, Optional, Protocol, runtime_checkable

import httpx

from ..errors import ErrorKind, ParseError, classify_exception, classify_status
from ..models import TweetData
from ..net import API_HOST_SUFFIXES, safe_request_stream
from ..urls import (
    DEFAULT_USER_AGENT,
    _to_int,
    build_tweet_url,
    clean_str,
    clean_tweet_text,
    exc_text,
    normalize_tweet_ref,
    truthy,
)

FXTWITTER_API_BASE = "https://api.fxtwitter.com"
TWEET_API_V2 = FXTWITTER_API_BASE + "/2/status/{tweet_id}"
TWEET_API_V1 = FXTWITTER_API_BASE + "/i/status/{tweet_id}"
PROFILE_API = FXTWITTER_API_BASE + "/2/profile/{handle}"
SEARCH_STATUSES_API = FXTWITTER_API_BASE + "/2/profile/{handle}/statuses"
TYPEAHEAD_API = FXTWITTER_API_BASE + "/2/typeahead"
SYNDICATION_API = "https://cdn.syndication.twimg.com/tweet-result"
OEMBED_API = "https://publish.twitter.com/oembed"
VX_MIRROR_REFERER = "https://x.com/"

FETCH_RETRY_DELAY_SECONDS = 0.5
MAX_JSON_BODY_BYTES = 6 * 1024 * 1024


@runtime_checkable
class StatusSource(Protocol):
    """单条推文数据源协议。"""

    key: str

    async def fetch_status(self, tweet_id: str, *, translate_lang: str = "", timeout: float = 20.0) -> TweetData: ...


def is_transient_network_error(exc: BaseException) -> bool:
    return isinstance(exc, (httpx.NetworkError, httpx.ProtocolError))


def retry_after_seconds(response: httpx.Response) -> float:
    raw = (response.headers.get("retry-after") or "").strip()
    if raw.isdigit():
        return float(raw)
    try:
        from email.utils import parsedate_to_datetime
        import time

        dt = parsedate_to_datetime(raw)
        return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return 0.0


def default_headers(user_agent: str = DEFAULT_USER_AGENT) -> dict[str, str]:
    return {
        "User-Agent": user_agent,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


async def fetch_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Optional[dict[str, str]] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 20.0,
    allow_hosts: tuple[str, ...] = (),
    allow_suffixes: tuple[str, ...] = API_HOST_SUFFIXES,
    retry_transient: int = 1,
    retry_delay: float = FETCH_RETRY_DELAY_SECONDS,
    abort_check: Optional[Callable[[], bool]] = None,
) -> tuple[Any | None, ParseError | None]:
    """请求 JSON API 并返回 (payload, error)。任何失败都返回结构化 ParseError，不抛网络异常。"""
    full_url = url
    if params:
        sep = "&" if "?" in url else "?"
        full_url = url + sep + urllib.parse.urlencode(params)
    hdrs = headers or default_headers()

    attempt = 0
    while True:
        if abort_check and abort_check():
            return None, ParseError(ErrorKind.CANCELLED, "插件正在卸载或任务已取消")
        try:
            async for resp, final_url in safe_request_stream(
                client,
                "GET",
                full_url,
                timeout=timeout,
                headers=hdrs,
                max_redirects=4,
                allow_suffixes=allow_suffixes,
                allow_hosts=allow_hosts,
            ):
                code = resp.status_code
                if code == 204:
                    return {}, None
                if code in (301, 302, 303, 307, 308) or code >= 400:
                    kind = classify_status(code)
                    ra = retry_after_seconds(resp) if code == 429 else None
                    msg_map = {
                        ErrorKind.PRIVATE: "该推文不可访问（可能为私有账号或被限制）",
                        ErrorKind.NOT_FOUND: "推文不存在或已被删除",
                        ErrorKind.RATE_LIMITED: "HTTP 429 触发上游限速",
                    }
                    msg = msg_map.get(kind, f"接口返回 HTTP {code}")
                    return None, ParseError(kind, msg, status_code=code, retry_after=ra)

                buf = bytearray()
                async for chunk in resp.aiter_bytes(64 * 1024):
                    if chunk:
                        buf.extend(chunk)
                    if len(buf) > MAX_JSON_BODY_BYTES:
                        return None, ParseError(ErrorKind.SERVER, "接口响应体过大，已中止读取")
                import json

                try:
                    return json.loads(bytes(buf).decode("utf-8-sig")), None
                except Exception:
                    return None, ParseError(ErrorKind.SERVER, "接口返回了非 JSON 数据")
        except ParseError as pe:
            # UnsafeTargetError 属于 INVALID_INPUT，不重试
            return None, pe
        except httpx.TimeoutException as exc:
            # 超时不重试（避免翻倍等待）
            return None, ParseError(ErrorKind.NETWORK, "接口请求超时", cause=exc)
        except Exception as exc:
            if is_transient_network_error(exc) and attempt < retry_transient and not (abort_check and abort_check()):
                attempt += 1
                await asyncio.sleep(retry_delay)
                continue
            return None, ParseError(classify_exception(exc), f"接口请求失败：{exc_text(exc)}", cause=exc)
    return None, ParseError(ErrorKind.NETWORK, "接口请求失败")


# ---------------- FxTwitter / vx 系字段映射 ---------------- #


def collect_media(media: Any) -> tuple[list[str], list[str], list[str]]:
    images: list[str] = []
    videos: list[str] = []
    thumbnails: list[str] = []
    if not isinstance(media, dict):
        return images, videos, thumbnails

    def _add(bucket: list[str], url: Any) -> None:
        if isinstance(url, str) and url.startswith("http") and url not in bucket:
            bucket.append(url)

    for item in media.get("all") or []:
        if not isinstance(item, dict):
            continue
        item_type = (item.get("type") or "").lower()
        if item_type in ("photo", "mosaic_photo"):
            formats = item.get("formats")
            if isinstance(formats, dict):
                _add(images, formats.get("jpeg") or formats.get("webp"))
            _add(images, item.get("url"))
        elif item_type in ("video", "gif"):
            variants = item.get("variants") or []
            chosen = ""
            for variant in variants:
                if isinstance(variant, dict) and (variant.get("content_type") or "").lower() == "video/mp4":
                    chosen = variant.get("url") or ""
                    break
            _add(videos, chosen or item.get("url"))
            _add(thumbnails, item.get("thumbnail_url"))

    for item in media.get("photos") or []:
        if isinstance(item, dict):
            _add(images, item.get("url"))
    for item in media.get("videos") or []:
        if isinstance(item, dict):
            _add(videos, item.get("url"))
            _add(thumbnails, item.get("thumbnail_url"))
    return images, videos, thumbnails


def apply_fx_translation(data: TweetData, tweet: dict[str, Any]) -> None:
    translation = tweet.get("translation")
    if not isinstance(translation, dict):
        return
    text = (translation.get("text") or "").strip()
    if not text or text == (data.text or "").strip():
        return
    data.translation_text = text
    data.translation_lang = translation.get("target_lang") or ""
    data.translation_source_lang = translation.get("source_lang") or ""
    data.translation_provider = f"fxtwitter({translation.get('provider') or 'grok'})"


def fill_from_fx_tweet(data: TweetData, tweet: dict[str, Any], *, source: str = "fxtwitter") -> TweetData:
    """把 FxTwitter 的 tweet 对象填充进 TweetData（不含顶层 translation，由调用方按需写入）。"""
    author = tweet.get("author") or {}
    media = tweet.get("media") or {}
    data.possibly_sensitive = truthy(tweet.get("possibly_sensitive")) or (
        isinstance(media, dict) and truthy(media.get("possibly_sensitive"))
    )
    data.url = tweet.get("url") or data.url
    data.text = tweet.get("text") or ""
    data.author_name = (author.get("name") or "").strip()
    data.author_screen_name = (author.get("screen_name") or "").strip()
    data.author_avatar = author.get("avatar_url") or ""
    verification = author.get("verification")
    if isinstance(verification, dict):
        data.author_verified = truthy(verification.get("verified"))
        v_type = str(verification.get("type") or "").strip().lower()
        data.author_verified_type = v_type if v_type in ("business", "government") else "individual"
    elif verification is not None:
        data.author_verified = truthy(verification)
    else:
        data.author_verified = truthy(author.get("is_blue_verified"))
    data.created_timestamp = _to_int(tweet.get("created_timestamp")) or _to_int(tweet.get("date_epoch"))
    data.likes = _to_int(tweet.get("likes"))
    data.bookmarks = (
        _to_int(tweet.get("bookmarks")) if tweet.get("bookmarks") is not None else _to_int(tweet.get("bookmark_count"))
    )
    data.retweets = (
        _to_int(tweet.get("reposts")) if tweet.get("reposts") is not None else _to_int(tweet.get("retweets"))
    )
    data.replies = _to_int(tweet.get("replies"))
    data.views = _to_int(tweet.get("views"))
    data.lang = tweet.get("lang") or ""
    data.is_note_tweet = bool(tweet.get("is_note_tweet"))

    article = tweet.get("article")
    if isinstance(article, dict):
        article_text = article.get("text") or ""
        if article_text and len(article_text) > len(data.text):
            data.text = article_text

    data.images, data.videos, data.video_thumbnails = collect_media(media)

    quote = tweet.get("quote")
    if isinstance(quote, dict):
        data.quote_url = quote.get("url") or ""
        quote_text = quote.get("text") or ""
        if quote_text:
            quote_author = (quote.get("author") or {}).get("screen_name") or ""
            prefix = f"@{quote_author}: " if quote_author else ""
            from ..urls import truncate_text

            data.quote_text = truncate_text(prefix + quote_text, 500)
        data.quote_id = str(quote.get("id") or "").strip() or (normalize_tweet_ref(data.quote_url) or "")
        qtr = quote.get("translation")
        if isinstance(qtr, dict):
            translated = (qtr.get("text") or "").strip()
            if translated and translated != quote_text.strip():
                data.quote_translation_text = translated
                data.quote_translation_lang = qtr.get("target_lang") or ""
                data.quote_translation_provider = f"fxtwitter({qtr.get('provider') or 'grok'})"
        data.quote_images, data.quote_videos, data.quote_video_thumbnails = collect_media(quote.get("media") or {})

    # FxTwitter 返回的 replying_to 可能是 handle 字符串（如 "Isolation8964"），replying_to_status 是父推文 ID 字符串；
    # 部分镜像源则返回 dict（含 status/id/screen_name/url）。两者必须同时兼容，否则 parent_tweet_id 为空导致楼中楼无法向上追溯！
    raw_reply = tweet.get("replying_to")
    raw_reply_st = tweet.get("replying_to_status")
    if isinstance(raw_reply, dict):
        data.reply_to_id = str(raw_reply.get("status") or raw_reply.get("id") or "").strip()
        data.reply_to_author = str(raw_reply.get("screen_name") or raw_reply.get("author") or "").strip().lstrip("@")
        data.reply_to_url = str(raw_reply.get("url") or "")
    if isinstance(raw_reply_st, dict):
        data.reply_to_id = data.reply_to_id or str(raw_reply_st.get("status") or raw_reply_st.get("id") or "").strip()
        data.reply_to_author = data.reply_to_author or str(raw_reply_st.get("screen_name") or "").strip().lstrip("@")
        data.reply_to_url = data.reply_to_url or str(raw_reply_st.get("url") or "")
    elif raw_reply_st and not data.reply_to_id:
        # raw_reply_st 是直接的父推文 ID（或含 status/xxxx 的链接）
        data.reply_to_id = str(raw_reply_st).strip()
    if not data.reply_to_id and raw_reply and not isinstance(raw_reply, dict):
        _m = normalize_tweet_ref(str(raw_reply))
        if _m:
            data.reply_to_id = _m
    if not data.reply_to_author and isinstance(raw_reply, str) and not raw_reply.isdigit() and "/" not in raw_reply:
        data.reply_to_author = raw_reply.strip().lstrip("@")
    if data.reply_to_url and not data.reply_to_id:
        data.reply_to_id = normalize_tweet_ref(data.reply_to_url) or ""
    if data.reply_to_id:
        data.reply_to_url = data.reply_to_url or build_tweet_url(data.reply_to_author or None, data.reply_to_id)

    data.text = clean_tweet_text(data.text)
    if not data.text and not data.has_any_media:
        return data.set_error("推文内容为空（可能是纯转推或已被删除）", kind=ErrorKind.NOT_FOUND)
    data.url = data.url or build_tweet_url(data.author_screen_name or None, data.tweet_id)
    data.source = source
    import time

    data.fetched_at = time.time()
    return data


def parse_vx_payload(payload: dict[str, Any], tweet_id: str) -> TweetData:
    """映射 vx 系镜像格式（vxtwitter 等）。"""
    import time
    from ..urls import truncate_text

    data = TweetData(tweet_id=str(payload.get("tweetID") or tweet_id), url=build_tweet_url(None, tweet_id))
    data.text = html_unescape(payload.get("text") or "")
    data.author_name = clean_str(payload.get("user_name"))
    data.author_screen_name = clean_str(payload.get("user_screen_name"))
    data.author_avatar = clean_str(payload.get("user_profile_image_url"))
    data.author_verified = truthy(payload.get("user_verified")) or truthy(payload.get("verified"))
    data.created_timestamp = _to_int(payload.get("date_epoch"))
    data.lang = clean_str(payload.get("lang"))
    data.likes = _to_int(payload.get("likes"))
    data.bookmarks = _to_int(payload.get("bookmarks"))
    data.retweets = _to_int(payload.get("retweets"))
    data.replies = _to_int(payload.get("replies"))
    data.views = None
    data.is_note_tweet = False
    data.possibly_sensitive = truthy(payload.get("possibly_sensitive"))

    for item in payload.get("media_extended") or []:
        if not isinstance(item, dict):
            continue
        kind = (item.get("type") or "").lower()
        url = item.get("url") or ""
        if kind in ("image", "photo"):
            if url and url not in data.images:
                data.images.append(url)
        elif kind in ("video", "gif"):
            if url and url not in data.videos:
                data.videos.append(url)
            thumb = item.get("thumbnail_url") or ""
            if thumb and thumb not in data.video_thumbnails:
                data.video_thumbnails.append(thumb)

    qrt = payload.get("qrt")
    if isinstance(qrt, dict) and qrt:
        qrt_id = str(qrt.get("tweetID") or "").strip()
        quoted = parse_vx_payload(qrt, qrt_id)
        if quoted.ok:
            data.quote_id = quoted.tweet_id
            data.quote_url = quoted.url
            prefix = f"@{quoted.author_screen_name}: " if quoted.author_screen_name else ""
            data.quote_text = truncate_text(prefix + (quoted.text or ""), 500)
            data.quote_images = quoted.images
            data.quote_videos = quoted.videos
            data.quote_video_thumbnails = quoted.video_thumbnails
    if not data.quote_id:
        qrt_url = payload.get("qrtURL") or ""
        if qrt_url:
            data.quote_url = qrt_url
            data.quote_id = normalize_tweet_ref(qrt_url) or ""

    reply_id = str(payload.get("replyingToID") or "").strip()
    if not reply_id:
        reply_url = payload.get("replyingTo") or ""
        if isinstance(reply_url, str) and reply_url.startswith("http"):
            reply_id = normalize_tweet_ref(reply_url) or ""
    if reply_id:
        import re

        data.reply_to_id = reply_id
        reply_author = ""
        reply_url = payload.get("replyingTo")
        if isinstance(reply_url, str):
            m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]+)/", reply_url)
            if m:
                reply_author = m.group(1)
        data.reply_to_author = reply_author
        data.reply_to_url = build_tweet_url(reply_author or None, reply_id)

    translation = payload.get("translation")
    if isinstance(translation, dict):
        translated = (translation.get("text") or "").strip()
        if translated and translated != (data.text or "").strip():
            data.translation_text = translated
            data.translation_lang = translation.get("target_lang") or ""
            data.translation_provider = "mirror"
    elif isinstance(translation, str) and translation.strip() and translation.strip() != (data.text or "").strip():
        data.translation_text = translation.strip()
        data.translation_provider = "mirror"

    data.text = clean_tweet_text(data.text)
    if not data.text and not data.has_any_media:
        return data.set_error("推文内容为空（可能是纯转推或已被删除）", kind=ErrorKind.NOT_FOUND)
    data.url = build_tweet_url(data.author_screen_name or None, data.tweet_id)
    data.source = "mirror"
    data.fetched_at = time.time()
    return data


def html_unescape(s: str) -> str:
    import html

    return html.unescape(s or "")


__all__ = [
    "StatusSource",
    "FXTWITTER_API_BASE",
    "TWEET_API_V2",
    "TWEET_API_V1",
    "PROFILE_API",
    "SEARCH_STATUSES_API",
    "TYPEAHEAD_API",
    "SYNDICATION_API",
    "OEMBED_API",
    "VX_MIRROR_REFERER",
    "fetch_json",
    "default_headers",
    "fill_from_fx_tweet",
    "apply_fx_translation",
    "parse_vx_payload",
    "collect_media",
    "retry_after_seconds",
]
