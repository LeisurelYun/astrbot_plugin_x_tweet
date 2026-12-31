# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""Twitter oEmbed 纯文本兜底源。"""

from __future__ import annotations

import html
import re
import time
from typing import Callable, Optional

import httpx

from ..models import TweetData
from ..urls import DEFAULT_USER_AGENT, build_tweet_url
from .base import OEMBED_API, default_headers, fetch_json

try:
    from bs4 import BeautifulSoup
except Exception:  # pragma: no cover
    BeautifulSoup = None  # type: ignore[assignment]


def _strip_oembed_signature(text: str) -> str:
    if not text:
        return ""
    text = re.sub(
        r"\s*[—–-]{1,2}\s*[^\n()]{0,50}\((?:@)?[A-Za-z0-9_]{1,15}\)[^\n]*$",
        "",
        text,
    )
    return text.strip()


def extract_oembed_text(html_block: str) -> str:
    if not html_block:
        return ""
    if BeautifulSoup is not None:
        try:
            soup = BeautifulSoup(html_block, "html.parser")
            paragraph = soup.find("p")
            if paragraph is not None:
                for br in paragraph.find_all("br"):
                    br.replace_with("\n")
                return _strip_oembed_signature(html.unescape(paragraph.get_text()))
        except Exception:
            pass
    match = re.search(r"<p[^>]*>(.*?)</p>", html_block, re.DOTALL | re.IGNORECASE)
    raw = match.group(1) if match else html_block
    raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    raw = re.sub(r"<[^>]+>", "", raw)
    return _strip_oembed_signature(html.unescape(raw))


class OEmbedSource:
    key = "oembed"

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
        params = {
            "url": build_tweet_url(None, tweet_id),
            "omit_script": "true",
            "dnt": "true",
            "lang": "en",
        }
        h = default_headers(self.user_agent)
        h["Accept"] = "application/json"
        payload, err = await fetch_json(
            self.client,
            OEMBED_API,
            params=params,
            headers=h,
            timeout=timeout,
            retry_transient=0,
            abort_check=self.abort_check,
        )
        if err is not None:
            return TweetData(tweet_id=tweet_id).set_error(
                f"oEmbed：{err.message}", kind=err.kind, retry_after=err.retry_after
            )
        if not isinstance(payload, dict):
            return TweetData(tweet_id=tweet_id).set_error("oEmbed 返回格式异常")
        author_name = (payload.get("author_name") or "").strip()
        author_url = payload.get("author_url") or ""
        screen_name = ""
        if author_url:
            m = re.search(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)", author_url)
            if m:
                screen_name = m.group(1)
        text = extract_oembed_text(payload.get("html") or "")
        if not text:
            return TweetData(tweet_id=tweet_id).set_error("oEmbed 未返回可用正文")
        data = TweetData(tweet_id=tweet_id)
        data.text = text
        data.author_name = author_name
        data.author_screen_name = screen_name
        data.url = build_tweet_url(screen_name or None, tweet_id)
        data.source = "oembed"
        data.fetched_at = time.time()
        return data


__all__ = ["OEmbedSource"]
