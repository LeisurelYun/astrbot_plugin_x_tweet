# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""纯数据模型（不依赖 AstrBot）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any, Optional

from .errors import ErrorKind, classify_error


def _known_fields(cls: type) -> set[str]:
    return {f.name for f in fields(cls)}


@dataclass
class TweetData:
    """归一化后的推文数据。"""

    tweet_id: str
    url: str = ""
    text: str = ""
    author_name: str = ""
    author_screen_name: str = ""
    author_avatar: str = ""
    author_verified: bool = False
    author_verified_type: str = ""  # individual / business / government
    created_timestamp: Optional[int] = None
    likes: Optional[int] = None
    bookmarks: Optional[int] = None
    is_pinned: bool = False
    retweets: Optional[int] = None
    replies: Optional[int] = None
    views: Optional[int] = None
    lang: str = ""
    images: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    video_thumbnails: list[str] = field(default_factory=list)
    quote_url: str = ""
    quote_text: str = ""
    quote_id: str = ""
    quote_images: list[str] = field(default_factory=list)
    quote_videos: list[str] = field(default_factory=list)
    quote_video_thumbnails: list[str] = field(default_factory=list)
    quote_translation_text: str = ""
    quote_translation_lang: str = ""
    quote_translation_provider: str = ""
    reply_to_id: str = ""
    reply_to_author: str = ""
    reply_to_url: str = ""
    is_note_tweet: bool = False
    translation_text: str = ""
    translation_lang: str = ""
    translation_provider: str = ""
    translation_source_lang: str = ""
    source: str = ""
    fetched_at: float = 0.0
    error: str = ""
    error_kind: str = ""  # ErrorKind.value，由 set_error() 或解析器填充
    text_truncated: bool = False  # Syndication 等源返回截断正文时为 True
    retry_after: float | None = None
    possibly_sensitive: bool = False
    skip_reason: str = ""

    def set_error(
        self,
        message: str,
        *,
        kind: ErrorKind | str | None = None,
        retry_after: float | None = None,
    ) -> "TweetData":
        """统一写入失败状态与结构化错误类别。"""
        self.error = message
        k: ErrorKind
        if kind is None:
            k = classify_error(message)
        elif isinstance(kind, ErrorKind):
            k = kind
        else:
            k = ErrorKind(kind)
        self.error_kind = k.value
        self.retry_after = retry_after
        return self

    @property
    def kind(self) -> ErrorKind:
        if self.error_kind:
            try:
                return ErrorKind(self.error_kind)
            except ValueError:
                pass
        return classify_error(self.error)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TweetData":
        if not isinstance(data, dict):
            return cls(tweet_id="", error="invalid cache payload")
        known = _known_fields(cls)
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def ok(self) -> bool:
        return not self.error and bool(self.tweet_id)

    @property
    def translated(self) -> bool:
        return bool(self.translation_text)

    def needs_translation(self, target_lang: str, normalize_lang) -> bool:
        """判断正文与目标语言主码是否不同。normalize_lang 为语言码归一函数（避免循环导入）。"""
        if not self.text:
            return False
        source = (self.lang or "").strip().lower()
        target = normalize_lang(target_lang)
        if not source or not target:
            return True
        return source.split("-")[0] != target.split("-")[0]

    @property
    def author_display(self) -> str:
        if self.author_name and self.author_screen_name:
            return f"{self.author_name} (@{self.author_screen_name})"
        return self.author_name or (f"@{self.author_screen_name}" if self.author_screen_name else "未知作者")

    @property
    def media_urls(self) -> list[str]:
        return [*self.images, *self.videos]

    @property
    def quote_media_urls(self) -> list[str]:
        return [*self.quote_images, *self.quote_videos]

    @property
    def has_any_media(self) -> bool:
        return bool(self.media_urls or self.quote_media_urls)

    @property
    def parent_tweet_id(self) -> str:
        return self.quote_id or self.reply_to_id

    @property
    def parent_kind(self) -> str:
        if self.quote_id:
            return "quote"
        if self.reply_to_id:
            return "reply"
        return ""


@dataclass
class ProfileData:
    """归一化后的 X 个人主页数据。"""

    handle: str
    url: str = ""
    name: str = ""
    description: str = ""
    avatar: str = ""
    banner: str = ""
    location: str = ""
    website: str = ""
    joined: str = ""
    followers: Optional[int] = None
    following: Optional[int] = None
    statuses: Optional[int] = None
    likes: Optional[int] = None
    media_count: Optional[int] = None
    verified: bool = False
    protected: bool = False
    source: str = ""
    fetched_at: float = 0.0
    error: str = ""
    error_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProfileData":
        known = _known_fields(cls)
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def ok(self) -> bool:
        return not self.error and bool(self.handle)


__all__ = ["TweetData", "ProfileData"]
