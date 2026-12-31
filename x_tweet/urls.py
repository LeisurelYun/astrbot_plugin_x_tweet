# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""URL/ID 提取与文本/语言格式化纯工具函数（无任何 AstrBot 依赖）。"""

from __future__ import annotations

import hashlib
import html
import math
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Optional

PLUGIN_NAME = "astrbot_plugin_x_tweet"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MAX_TEXT_LEN = 3000
MAX_DESC_LEN = 4000
DEFAULT_TRANSLATE_LANG = "zh-cn"

IMAGE_SIZE_CHOICES: dict[str, tuple[str, str]] = {
    "orig": ("orig", "原图"),
    "large": ("large", "大图（2048px）"),
    "medium": ("medium", "中图（1200px）"),
    "small": ("small", "小图（680px）"),
}

TRANSLATE_LANG_CHOICES: dict[str, str] = {
    "zh-cn": "简体中文",
    "zh-tw": "繁體中文",
    "zh": "中文（同简体）",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
    "ru": "Русский",
    "fr": "Français",
    "de": "Deutsch",
    "es": "Español",
    "pt": "Português",
    "it": "Italiano",
    "ar": "العربية",
    "th": "ไทย",
    "vi": "Tiếng Việt",
    "id": "Bahasa Indonesia",
    "tr": "Türkçe",
    "hi": "हिन्दी",
    "pl": "Polski",
    "nl": "Nederlands",
    "uk": "Українська",
    "fa": "فارسی",
    "he": "עברית",
    "ms": "Bahasa Melayu",
}
_TRANSLATE_LANG_ALIASES: dict[str, str] = {
    "zh_cn": "zh-cn",
    "zh-hans": "zh-cn",
    "zh_hans": "zh-cn",
    "cn": "zh-cn",
    "zhongwen": "zh-cn",
    "中文": "zh-cn",
    "简体": "zh-cn",
    "简体中文": "zh-cn",
    "zh_tw": "zh-tw",
    "zh-hant": "zh-tw",
    "zh_hant": "zh-tw",
    "tw": "zh-tw",
    "繁體": "zh-tw",
    "繁体": "zh-tw",
    "繁體中文": "zh-tw",
    "繁体中文": "zh-tw",
    "jp": "ja",
    "kr": "ko",
    "eng": "en",
}

_TWEET_HOSTS = (
    r"(?:mobile\.|www\.|m\.)?(?:x\.com|twitter\.com)"
    r"|(?:www\.)?(?:fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com|nitter\.[a-z0-9.-]+)"
)
# ID 下限从 \d{5,25} 放宽为 \d{1,25}，支持 status/20 等早期短 ID
STATUS_RE = re.compile(
    r"https?://(?:" + _TWEET_HOSTS + r")/(?:([A-Za-z0-9_]{1,20})/)?(?:i/)?status(?:es)?/(\d{1,25})",
    re.IGNORECASE,
)
BARE_ID_RE = re.compile(r"^\d{1,25}$")
TCO_RE = re.compile(r"https?://t\.co/[A-Za-z0-9_-]{4,30}", re.IGNORECASE)
ANY_URL_RE = re.compile(r"https?://[^\s\u200b]+", re.IGNORECASE)
PROFILE_URL_RE = re.compile(
    r"https?://(?:" + _TWEET_HOSTS + r")/([A-Za-z0-9_]{1,15})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_PROFILE_RESERVED = {
    "i",
    "home",
    "explore",
    "notifications",
    "messages",
    "settings",
    "search",
    "compose",
    "intent",
    "share",
    "hashtag",
    "login",
    "logout",
    "signup",
    "tos",
    "privacy",
    "about",
    "jobs",
    "help",
    "download",
    "account",
    "following",
    "followers",
    "lists",
    "bookmarks",
    "communities",
    "topics",
    "media",
    "with_replies",
    "status",
    "statuses",
    "tweet",
    "twitter",
    "x",
}
_RESERVED_ALT = "|".join(sorted(_PROFILE_RESERVED))

TRIGGER_RE = re.compile(
    r"https?://(?:" + _TWEET_HOSTS + r")/(?:([A-Za-z0-9_]{1,20})/)?(?:i/)?status(?:es)?/(\d{1,25})"
    r"|https?://t\.co/[A-Za-z0-9_-]{4,30}"
    r"|https?://(?:"
    + _TWEET_HOSTS
    + r")/(?!(?:"
    + _RESERVED_ALT
    + r")(?![A-Za-z0-9_]))[A-Za-z0-9_]{1,15}(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_URL_ONLY_RE = re.compile(r"https?://\S+")
_MENTION_ONLY_RE = re.compile(r"@[A-Za-z0-9_]{1,15}")
_MEANINGFUL_CHAR_RE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_LANG_CHAR_RANGES: dict[str, tuple[tuple[int, int], ...]] = {
    "zh": ((0x4E00, 0x9FFF), (0x3400, 0x4DBF)),
    "ja": ((0x3040, 0x30FF),),
    "ko": ((0xAC00, 0xD7AF), (0x1100, 0x11FF)),
    "ru": ((0x0400, 0x04FF),),
    "uk": ((0x0400, 0x04FF),),
    "ar": ((0x0600, 0x06FF),),
    "fa": ((0x0600, 0x06FF),),
    "he": ((0x0590, 0x05FF),),
    "th": ((0x0E00, 0x0E7F),),
    "hi": ((0x0900, 0x097F),),
}
_PLACEHOLDER_STRINGS = frozenset({"", "none", "null", "false", "nil", "undefined"})
_META_REFRESH_RE = re.compile(
    r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]*content=["'][^"']*?url=([^"'>\s]+)""",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_JS_REDIRECT_RE = re.compile(
    r"""(?:location(?:\.href)?\s*=\s*|location\.replace\s*\(\s*)["']([^"']+)["']""",
    re.IGNORECASE,
)
_URL_LIKE_RE = re.compile(r"^https?://[^\s\"'<>]+$", re.IGNORECASE)
_SYNDICATION_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _to_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        text = str(value).strip()
    except Exception:
        return None
    if not text or text.lower() in ("none", "null", "-"):
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def to_int(value: Any) -> Optional[int]:
    return _to_int(value)


def clean_str(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        return str(value).strip()
    text = value.strip()
    return "" if text.lower() in _PLACEHOLDER_STRINGS else text


def truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def clean_tweet_text(text: str) -> str:
    """去掉指向自身的状态链接与 t.co 媒体短链，规范空白。"""
    if not text:
        return ""
    text = re.sub(r"https?://(?:x\.com|twitter\.com)/\S*?/status/\d+\S*", "", text)
    text = re.sub(r"https?://t\.co/[A-Za-z0-9_-]+", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


def extract_tweet_refs(text: str) -> list[tuple[str, str]]:
    if not text:
        return []
    refs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for match in STATUS_RE.finditer(text):
        screen_name = (match.group(1) or "").strip()
        tweet_id = match.group(2)
        if screen_name.lower() == "i":
            screen_name = ""
        if tweet_id not in seen:
            seen.add(tweet_id)
            refs.append((tweet_id, screen_name))
    if not refs:
        for match in re.finditer(
            r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]{0,20})/?[^\s\u200b]*?status(?:es)?/(\d{1,25})",
            text,
            re.IGNORECASE,
        ):
            screen_name = (match.group(1) or "").strip()
            tweet_id = match.group(2)
            if screen_name.lower() == "i":
                screen_name = ""
            if tweet_id not in seen:
                seen.add(tweet_id)
                refs.append((tweet_id, screen_name))
    return refs


def extract_tweet_ids(text: str) -> list[str]:
    return [r[0] for r in extract_tweet_refs(text)]


def extract_tco_urls(text: str) -> list[str]:
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in TCO_RE.finditer(text):
        u = m.group(0)
        if u.lower() not in seen:
            seen.add(u.lower())
            out.append(u)
    return out


def extract_profile_handles(text: str) -> list[str]:
    if not text:
        return []
    handles: list[str] = []
    seen: set[str] = set()
    for match in PROFILE_URL_RE.finditer(text):
        handle = (match.group(1) or "").strip()
        if not handle or handle.lower() in _PROFILE_RESERVED:
            continue
        token = ANY_URL_RE.match(text[match.start() :])
        if token and STATUS_RE.search(token.group(0)):
            continue
        key = handle.lower()
        if key not in seen:
            seen.add(key)
            handles.append(handle)
    return handles


def normalize_handle(raw: str) -> str:
    if not raw:
        return ""
    candidate = str(raw).strip()
    if not candidate:
        return ""
    for handle in extract_profile_handles(candidate):
        return handle
    candidate = candidate.lstrip("@").strip()
    candidate = re.sub(
        r"^(?:https?://)?(?:mobile\.|www\.|m\.)?(?:x\.com|twitter\.com)/",
        "",
        candidate,
        flags=re.IGNORECASE,
    )
    candidate = candidate.split("?")[0].split("#")[0].strip().strip("/")
    if "/" in candidate:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_]{1,15}", candidate) and candidate.lower() not in _PROFILE_RESERVED:
        return candidate
    return ""


def normalize_tweet_ref(raw: str) -> Optional[str]:
    if not raw:
        return None
    raw = str(raw).strip().strip("<>\"'").strip()
    if not raw:
        return None
    if BARE_ID_RE.match(raw):
        return raw
    ids = extract_tweet_ids(raw)
    return ids[0] if ids else None


def strip_url_query(url: str) -> str:
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    except Exception:
        return url.split("?", 1)[0].split("#", 1)[0]


def stable_digest(source: str, length: int = 12) -> str:
    digest = hashlib.blake2s(str(source).encode("utf-8"), digest_size=8).hexdigest()
    return digest[: max(1, length)]


def build_tweet_url(screen_name: Optional[str], tweet_id: str) -> str:
    if screen_name:
        return f"https://x.com/{screen_name}/status/{tweet_id}"
    return f"https://x.com/i/status/{tweet_id}"


def truncate_text(text: str, limit: int = MAX_TEXT_LEN) -> str:
    if not text:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "……（内容过长已截断）"


def exc_text(exc: BaseException) -> str:
    try:
        message = str(exc).strip()
    except Exception:
        message = ""
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def escape_zero_width(text: str) -> str:
    return ("\u200b" + text + "\u200b") if text else ""


def format_relative_time(timestamp: Optional[int]) -> str:
    if not timestamp:
        return ""
    try:
        created = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
    except Exception:
        return ""
    delta = datetime.now(timezone.utc) - created
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return created.strftime("%Y-%m-%d %H:%M")
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{seconds // 60} 分钟前"
    if seconds < 86400:
        return f"{seconds // 3600} 小时前"
    if seconds < 86400 * 30:
        return f"{seconds // 86400} 天前"
    return created.strftime("%Y-%m-%d %H:%M")


def parse_twitter_time(raw: Any) -> Optional[int]:
    if not raw:
        return None
    try:
        parsed = datetime.strptime(str(raw).strip(), "%a %b %d %H:%M:%S %z %Y")
    except Exception:
        return None
    return int(parsed.timestamp())


def format_join_date(raw: Any) -> str:
    text = clean_str(raw)
    if not text:
        return ""
    parsed = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        try:
            parsed = datetime.strptime(text, "%a %b %d %H:%M:%S %z %Y")
        except Exception:
            return ""
    return f"{parsed.year}年{parsed.month}月"


def status_is_repost(status: dict[str, Any], handle: str = "") -> bool:
    if not isinstance(status, dict):
        return False
    if status.get("reposted_by"):
        return True
    if handle:
        author = (status.get("author") or {}).get("screen_name") or ""
        if author and author.lstrip("@").lower() != handle.lstrip("@").lower():
            return True
    return False


def format_count(value: Optional[int]) -> str:
    if value is None:
        return "0"
    try:
        value = int(value)
    except Exception:
        return str(value)
    if value >= 100000000:
        return f"{value / 100000000:.1f}亿".replace(".0亿", "亿")
    if value >= 10000:
        return f"{value / 10000:.1f}万".replace(".0万", "万")
    return str(value)


def normalize_translate_lang(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return DEFAULT_TRANSLATE_LANG
    lowered = value.lower().replace(" ", "")
    if lowered in _TRANSLATE_LANG_ALIASES:
        return _TRANSLATE_LANG_ALIASES[lowered]
    if lowered in TRANSLATE_LANG_CHOICES:
        return lowered
    simplified = re.split(r"[（(]", value, maxsplit=1)[0].strip().lower()
    if simplified in _TRANSLATE_LANG_ALIASES:
        return _TRANSLATE_LANG_ALIASES[simplified]
    if simplified in TRANSLATE_LANG_CHOICES:
        return simplified
    return lowered


def text_looks_like_lang(text: str, lang: str) -> bool:
    if not text:
        return False
    main = normalize_translate_lang(lang).split("-")[0]
    ranges = _LANG_CHAR_RANGES.get(main)
    if not ranges:
        return False
    meaningful = _MEANINGFUL_CHAR_RE.findall(text)
    if len(meaningful) < 4:
        return False
    hits = 0
    for char in meaningful:
        code = ord(char)
        if any(low <= code <= high for low, high in ranges):
            hits += 1
    return hits / len(meaningful) >= 0.3


def already_in_target_lang(data, target_lang: str) -> bool:
    if not target_lang or not data.text:
        return False
    source = (getattr(data, "lang", "") or "").strip().lower()
    target = normalize_translate_lang(target_lang)
    if source and source.split("-")[0] == target.split("-")[0]:
        return True
    if not source:
        return text_looks_like_lang(data.text, target)
    return False


def meaningful_text_length(text: str) -> int:
    if not text:
        return 0
    cleaned = _URL_ONLY_RE.sub(" ", text)
    cleaned = _MENTION_ONLY_RE.sub(" ", cleaned)
    return len(_MEANINGFUL_CHAR_RE.findall(cleaned))


def apply_image_size(url: str, image_size: str) -> str:
    if not url:
        return url
    size = IMAGE_SIZE_CHOICES.get((image_size or "").strip().lower())
    if size is None:
        return url
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:
        return url
    if "twimg.com" not in (parts.netloc or "").lower():
        return url
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query = [(k, v) for k, v in query if k.lower() != "name"]
    query.append(("name", size[0]))
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment)
    )


def build_translate_prompt(text: str, target_lang: str, source_lang: str = "") -> str:
    lang_name = TRANSLATE_LANG_CHOICES.get(target_lang, target_lang)
    source = f"（源语言代码：{source_lang}）" if source_lang else ""
    return (
        f"把下面这条推文翻译成{lang_name}{source}。要求：\n"
        "1. 只输出译文本身，不要任何解释、前缀、引号或 Markdown 代码块；\n"
        "2. 保留原文的语气、换行与话题标签（#）、提及（@）和链接；\n"
        "3. 如果原文已经是目标语言，原样输出。\n\n"
        f"{text}"
    )


def profile_avatar_url(url: str) -> str:
    if not url:
        return ""
    return url.replace("_normal.", "_400x400.") if "_normal." in url else url


def _unescape_js_url(raw: str) -> str:
    if not raw:
        return ""
    text = raw.strip().replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    text = text.replace("\\", "")
    text = html.unescape(text)
    return text.strip().strip("\"'")


def extract_client_redirect(body: str) -> str:
    """从 t.co 客户端跳转 HTML 中提取目标 URL。"""
    if not body:
        return ""
    candidates: list[str] = []
    m = _META_REFRESH_RE.search(body)
    if m:
        candidates.append(m.group(1))
    m = _TITLE_RE.search(body)
    if m:
        candidates.append(m.group(1))
    for m in _JS_REDIRECT_RE.finditer(body):
        candidates.append(m.group(1))
    for candidate in candidates:
        url = _unescape_js_url(candidate)
        if _URL_LIKE_RE.match(url):
            return url
    return ""


def generate_syndication_token(tweet_id: str) -> str:
    """生成 Syndication CDN 的 token（与浏览器 JS 算法一致）。"""

    def _base36(value: int) -> str:
        if value <= 0:
            return "0"
        digits: list[str] = []
        while value:
            value, rem = divmod(value, 36)
            digits.append(_SYNDICATION_BASE36[rem])
        return "".join(reversed(digits))

    try:
        numeric = float(int(str(tweet_id).strip()))
    except (TypeError, ValueError):
        return ""
    if math.isnan(numeric) or math.isinf(numeric):
        return ""
    value = abs((numeric / 1e15) * math.pi)
    token = ("-" if (numeric / 1e15) * math.pi < 0 else "") + _base36(int(value))
    fraction = value - int(value)
    if fraction > 0:
        digits: list[str] = []
        for _ in range(30):
            fraction *= 36
            digit = int(fraction)
            digits.append(_SYNDICATION_BASE36[digit])
            fraction -= digit
            if fraction <= 0:
                break
        token += "." + "".join(digits)
    return re.sub(r"0+|\.", "", token)
