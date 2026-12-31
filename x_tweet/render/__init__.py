# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""Renderer 门面：默认纯本地 Pillow 1:1 原生 X 界面绘制 + 可选用户自填 t2i 服务。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from PIL import Image, ImageDraw

from ..models import ProfileData, TweetData
from ..net import is_safe_media_url
from ..urls import apply_image_size, format_count, format_join_date, format_relative_time, stable_digest
from .pillow_cards import resolve_theme
from .t2i_client import ProbeResult, T2iClient
from .templates import PROFILE_CARD_TMPL, X_CARD_TMPL
from .x_native_cards import (
    PALETTE,
    NativeXCanvas,
    draw_post_detail,
    draw_profile_page,
    draw_search_page,
    draw_thread_timeline,
)

_log = logging.getLogger("astrbot.plugin.astrbot_plugin_x_tweet")


def build_card_item(
    data: TweetData,
    *,
    text_mode: str = "both",
    with_quote: bool = True,
    avatar_uri: str = "",
    media_suffix: str = "",
    show_stats: bool = True,
) -> dict[str, Any]:
    translation = ""
    text = ""
    if text_mode != "original" and data.translation_text:
        translation = data.translation_text[:1200]
        if text_mode == "both":
            text = (data.text or "")[:1200]
    else:
        text = (data.text or "")[:1200]

    quote = None
    if with_quote and (data.quote_text or data.quote_url or data.quote_id):
        quote = {
            "name": "引用推文",
            "handle": "",
            "date": "",
            "text": (data.quote_text or "")[:500],
            "translation": (data.quote_translation_text or "")[:500] if text_mode != "original" else "",
            "avatar": "",
            "images_count": len(data.quote_images),
            "videos_count": len(data.quote_videos),
            "url": data.quote_url,
        }

    stats = []
    if show_stats:
        stats = [
            {"kind": "reply", "value": format_count(data.replies or 0)},
            {"kind": "retweet", "value": format_count(data.retweets or 0)},
            {"kind": "like", "value": format_count(data.likes or 0)},
            {"kind": "views", "value": format_count(data.views or 0)},
        ]

    return {
        "id": data.tweet_id,
        "name": data.author_name or data.author_screen_name or "未知作者",
        "handle": data.author_screen_name or "",
        "date": format_relative_time(data.created_timestamp) if data.created_timestamp else "",
        "verified": bool(data.author_verified),
        "badge_type": data.author_verified_type or "individual",
        "avatar": avatar_uri,
        "text": text,
        "translation": translation,
        "trans_provider": data.translation_provider or "",
        "media_hint": (f"{len(data.images)} 张图片" if data.images else ""),
        "images_count": len(data.images),
        "videos_count": len(data.videos),
        "quote": quote,
        "stats": stats,
        "url": data.url,
    }


class Renderer:
    """默认本地 Pillow 绘制（1:1 还原 X 原生网页界面）；自定义 t2i 服务仅作为用户显式开启的可选后端。"""

    def __init__(
        self,
        render_backend: str = "pillow",
        *,
        output_dir: Path | str,
        http_client: httpx.AsyncClient | None = None,
        t2i_endpoint: str = "",
        t2i_protocol: str = "auto",
        t2i_timeout: float = 15.0,
        fallback_to_pillow: bool = True,
        theme: str = "auto",
        dark_start_hour: int = 20,
        dark_end_hour: int = 8,
        font_path: str = "",
        inline_media: bool = True,
        show_stats_footer: bool = True,
        image_size: str = "large",
        max_image_mb: int = 15,
    ) -> None:
        self.render_backend = render_backend if render_backend in ("pillow", "t2i", "auto") else "pillow"
        self.output_dir = Path(output_dir)
        self.card_dir = self.output_dir / "cards"
        self.card_dir.mkdir(parents=True, exist_ok=True)
        self.avatar_dir = self.output_dir / "avatars"
        self.avatar_dir.mkdir(parents=True, exist_ok=True)
        self._client = http_client
        self._own_client = http_client is None
        self.t2i_endpoint = (t2i_endpoint or "").strip()
        self.fallback_to_pillow = bool(fallback_to_pillow)
        self.theme = theme
        self.dark_start_hour = dark_start_hour
        self.dark_end_hour = dark_end_hour
        self.font_path = font_path
        self.inline_media = inline_media
        self.show_stats_footer = show_stats_footer
        self.image_size = image_size
        self.max_image_mb = max_image_mb

        self.t2i_client: T2iClient | None = None
        if self.t2i_endpoint:
            self.t2i_client = T2iClient(
                self._ensure_client(),
                self.t2i_endpoint,
                protocol=t2i_protocol,
                timeout=t2i_timeout,
                out_dir=self.card_dir,
            )
        self._avatar_local_cache: dict[str, Path] = {}

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0)
            self._own_client = True
        return self._client

    def _palette(self, theme: str | None = None) -> dict[str, str]:
        mode = (theme or self.theme or "light").lower()
        if mode == "auto":
            h = datetime.now().hour
            mode = "dark" if (h >= self.dark_start_hour or h < self.dark_end_hour) else "light"
        if mode not in ("light", "dark"):
            mode = "light"
        return dict(PALETTE[mode])

    def _theme_key(self, theme: str | None) -> str:
        pal = self._palette(theme)
        return "dark" if pal["bg"] == "#000000" else "light"

    def _t2i_theme_dict(self, theme: str | None) -> dict[str, str]:
        return dict(resolve_theme(self._theme_key(theme)))

    # ---------------- 资源预取 ----------------
    async def _fetch_to_local(self, url: str, subdir: str, kind: str = "img") -> Path | None:
        folder = self.output_dir / subdir
        folder.mkdir(parents=True, exist_ok=True)
        local = folder / f"{kind}_{stable_digest(url)}.jpg"
        if local.exists() and local.stat().st_size > 0:
            return local
        if not is_safe_media_url(url):
            return None
        client = self._ensure_client()
        try:
            current = url
            for _hop in range(4):
                if not is_safe_media_url(current):
                    return None
                async with client.stream(
                    "GET",
                    current,
                    headers={"User-Agent": "Mozilla/5.0", "Referer": "https://x.com/"},
                    timeout=12.0,
                    follow_redirects=False,
                ) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        current = urljoin(current, r.headers.get("location") or "")
                        continue
                    if r.status_code != 200:
                        return None
                    buf = bytearray()
                    async for ch in r.aiter_bytes(64 * 1024):
                        buf.extend(ch)
                        if len(buf) > self.max_image_mb * 1024 * 1024:
                            return None
                    if not buf:
                        return None
                    tmp = local.with_name(local.name + ".part")
                    tmp.write_bytes(bytes(buf))
                    tmp.replace(local)
                    return local
        except Exception:
            return None
        return None

    async def _prefetch_images(self, datas: list[TweetData]) -> tuple[dict[str, Path], dict[str, list[Path]]]:
        avatars: dict[str, Path] = {}
        media_map: dict[str, list[Path]] = {}
        av_urls: set[str] = set()
        media_items: list[tuple[str, str]] = []
        for d in datas:
            if d.author_avatar:
                av_urls.add(d.author_avatar)
            if self.inline_media and not d.skip_reason:
                for u in d.images[:4]:
                    media_items.append((d.tweet_id, apply_image_size(u, self.image_size)))

        sem = asyncio.Semaphore(6)

        async def _get_av(u: str) -> tuple[str, Path | None]:
            if u in self._avatar_local_cache:
                return u, self._avatar_local_cache[u]
            async with sem:
                p = await self._fetch_to_local(u, "avatars", "av")
                if p:
                    self._avatar_local_cache[u] = p
                return u, p

        async def _get_m(tid: str, u: str) -> tuple[str, Path | None]:
            async with sem:
                p = await self._fetch_to_local(u, "media", "m")
                return tid, p

        av_res = await asyncio.gather(*(_get_av(u) for u in av_urls)) if av_urls else []
        m_res = await asyncio.gather(*(_get_m(tid, u) for tid, u in media_items)) if media_items else []
        for u, p in av_res:
            if p:
                avatars[u] = p
        for tid, p in m_res:
            if p:
                media_map.setdefault(tid, []).append(p)
        return avatars, media_map

    def _cache_paths(self, key: str) -> list[Path] | None:
        h = hashlib.blake2s(f"native-x-1to1-v4|{self.font_path}|{key}".encode(), digest_size=10).hexdigest()
        found = sorted(self.card_dir.glob(f"nx_{h}_*.png"))
        return found if found and all(p.exists() and p.stat().st_size > 1000 for p in found) else None

    def _save_to_cache(self, paths: list[Path], key: str) -> list[Path]:
        h = hashlib.blake2s(f"native-x-1to1-v4|{self.font_path}|{key}".encode(), digest_size=10).hexdigest()
        out = []
        for idx, src in enumerate(paths):
            dst = self.card_dir / f"nx_{h}_{idx:02d}.png"
            if Path(src).resolve() != dst.resolve():
                shutil.copyfile(src, dst)
            out.append(dst)
        for stale in self.card_dir.glob(f"nx_{h}_*.png"):
            if stale not in out:
                try:
                    stale.unlink()
                except OSError:
                    pass
        return out

    # ---------------- 同步本地渲染入口 ----------------
    def render_tweet(
        self,
        data: TweetData,
        *,
        theme: str | None = None,
        text_content_mode: str = "both",
        with_quote: bool = True,
        media_paths: list[Path] | None = None,
        avatar_paths: dict[str, Path] | None = None,
    ) -> list[Path]:
        c = NativeXCanvas(self._palette(theme), self.font_path)
        draw_post_detail(
            c,
            data,
            text_mode=text_content_mode,
            media_paths=media_paths or [],
            inline_media=self.inline_media,
            avatar_paths=avatar_paths,
        )
        return [c.save(self.card_dir / f"nx_direct_{data.tweet_id}.png")]

    def render_thread(
        self,
        ladder: list[tuple[str, TweetData]],
        *,
        theme: str | None = None,
        text_content_mode: str = "both",
        media_map: dict[str, list[Path]] | None = None,
        avatar_paths: dict[str, Path] | None = None,
        max_height_px: int = 12000,
    ) -> list[Path]:
        pal = self._palette(theme)
        big = NativeXCanvas(pal, self.font_path)
        big.image = Image.new("RGBA", (1200, 60000), pal["bg"])
        big.draw = ImageDraw.Draw(big.image)
        draw_thread_timeline(
            big,
            ladder,
            text_mode=text_content_mode,
            media_map=media_map,
            inline_media=self.inline_media,
            max_height_px=max_height_px,
            avatar_paths=avatar_paths,
        )
        full = big.save(self.card_dir / f"nx_thread_full_{len(ladder)}_{ladder[0][1].tweet_id if ladder else '0'}.png")
        im = Image.open(full)
        max_h = max(2400, min(12000, int(max_height_px)))
        if im.height <= max_h:
            return [full]
        out_list: list[Path] = []
        bg_hex = pal["bg"].lstrip("#")
        bg_rgb = tuple(int(bg_hex[i : i + 2], 16) for i in (0, 2, 4))
        y = 0
        part = 0
        while y < im.height:
            end_y = min(im.height, y + max_h)
            if end_y < im.height:
                best_cut = end_y
                for scan_y in range(end_y, max(y + 1600, end_y - 900), -2):
                    blank_px = sum(
                        1
                        for sx in range(160, im.width - 120, 12)
                        if sum(abs(im.getpixel((sx, scan_y))[k] - bg_rgb[k]) for k in range(3)) < 18
                    )
                    if blank_px >= 55:
                        best_cut = scan_y
                        break
                end_y = max(y + 800, best_cut)
            piece = im.crop((0, y, im.width, end_y))
            p_path = self.card_dir / f"nx_thread_p{part}_{full.stem}.png"
            piece.save(p_path, format="PNG")
            out_list.append(p_path)
            y = end_y
            part += 1
        return out_list

    def render_profile(
        self,
        profile: ProfileData,
        recent: list[TweetData],
        *,
        theme: str | None = None,
        text_content_mode: str = "both",
        post_count: int = 3,
        banner_path: Path | None = None,
        avatar_path: Path | None = None,
        media_map: dict[str, list[Path]] | None = None,
        avatar_paths: dict[str, Path] | None = None,
    ) -> list[Path]:
        c = NativeXCanvas(self._palette(theme), self.font_path)
        draw_profile_page(
            c,
            profile,
            recent,
            text_mode=text_content_mode,
            post_count=post_count,
            banner_path=banner_path,
            avatar_path=avatar_path,
            media_map=media_map,
            inline_media=self.inline_media,
            avatar_paths=avatar_paths,
        )
        return [c.save(self.card_dir / f"nx_profile_{profile.handle.lower()}.png")]

    def render_search(
        self,
        results: list[tuple[TweetData, str]],
        *,
        keyword: str = "",
        accounts: list[str] | None = None,
        theme: str | None = None,
        text_content_mode: str = "both",
        media_map: dict[str, list[Path]] | None = None,
        avatar_paths: dict[str, Path] | None = None,
    ) -> list[Path]:
        c = NativeXCanvas(self._palette(theme), self.font_path)
        draw_search_page(
            c,
            results,
            keyword=keyword,
            text_mode=text_content_mode,
            media_map=media_map,
            inline_media=self.inline_media,
            avatar_paths=avatar_paths,
        )
        return [c.save(self.card_dir / f"nx_search_{abs(hash(keyword)) & 0xFFFF}.png")]

    # ---------------- 异步主链路 ----------------
    async def render_tweet_async(
        self,
        data: TweetData,
        *,
        text_content_mode: str = "both",
        with_quote: bool = True,
        theme: str | None = None,
    ) -> list[Path]:
        key = f"tw2|{data.tweet_id}|{data.text}|{data.translation_text}|{data.bookmarks}|{text_content_mode}|{self._theme_key(theme)}|{self.render_backend}|{self.inline_media}|{len(data.images)}|{with_quote}"
        cached = self._cache_paths(key)
        if cached:
            return cached
        av_map, media_map = await self._prefetch_images([data]) if self.render_backend != "t2i" else ({}, {})
        m_paths = media_map.get(data.tweet_id, []) if self.inline_media else []
        if self.render_backend in ("t2i", "auto") and self.t2i_client is not None:
            item = build_card_item(
                data, text_mode=text_content_mode, with_quote=with_quote, show_stats=self.show_stats_footer
            )
            path = await self.t2i_client.render(
                X_CARD_TMPL, {"theme": self._t2i_theme_dict(theme), "items": [item], "show_line": False}
            )
            if path and path.exists():
                return self._save_to_cache([path], key)
        paths = await asyncio.to_thread(
            self.render_tweet,
            data,
            theme=theme,
            text_content_mode=text_content_mode,
            with_quote=with_quote,
            media_paths=m_paths,
            avatar_paths=av_map,
        )
        return self._save_to_cache(paths, key)

    async def render_thread_async(
        self,
        ladder: list[tuple[str, TweetData]],
        *,
        text_content_mode: str = "both",
        theme: str | None = None,
    ) -> list[Path]:
        key = f"th2|{[(d.tweet_id, d.text, d.translation_text, d.bookmarks) for _, d in ladder]}|{text_content_mode}|{self._theme_key(theme)}|{self.render_backend}|{self.inline_media}"
        cached = self._cache_paths(key)
        if cached:
            return cached
        av_map, media_map = (
            await self._prefetch_images([d for _, d in ladder]) if self.render_backend != "t2i" else ({}, {})
        )
        paths = await asyncio.to_thread(
            self.render_thread,
            ladder,
            theme=theme,
            text_content_mode=text_content_mode,
            media_map=media_map,
            avatar_paths=av_map,
        )
        return self._save_to_cache(paths, key)

    async def render_profile_async(
        self,
        profile: ProfileData,
        recent: list[TweetData],
        *,
        text_content_mode: str = "both",
        post_count: int = 3,
        theme: str | None = None,
    ) -> list[Path]:
        key = f"pr2|{profile.handle}|{profile.banner}|{profile.avatar}|{[(d.tweet_id, d.text, d.translation_text, d.bookmarks, d.is_pinned) for d in recent[:post_count]]}|{post_count}|{text_content_mode}|{self._theme_key(theme)}|{self.render_backend}"
        cached = self._cache_paths(key)
        if cached:
            return cached
        if self.render_backend in ("t2i", "auto") and self.t2i_client is not None:
            td = self._t2i_theme_dict(theme)
            items = [
                build_card_item(d, text_mode=text_content_mode, with_quote=False, show_stats=False)
                for d in recent[:post_count]
            ]
            pdata = profile.to_dict()
            pdata["joined_text"] = format_join_date(profile.joined)
            pdata["followers_fmt"] = format_count(profile.followers)
            pdata["following_fmt"] = format_count(profile.following)
            pdata["items"] = items
            path = await self.t2i_client.render(PROFILE_CARD_TMPL, {"theme": td, "profile": pdata, "items": items})
            if path and path.exists():
                return self._save_to_cache([path], key)
            if self.render_backend == "t2i" and not self.fallback_to_pillow:
                return []
        av_map, media_map = (
            await self._prefetch_images(
                [*(recent[:post_count]), TweetData(tweet_id="__prof__", author_avatar=profile.avatar)]
            )
            if self.render_backend != "t2i"
            else ({}, {})
        )
        b_path = (
            await self._fetch_to_local(profile.banner, "avatars", "bn")
            if (profile.banner and self.render_backend != "t2i")
            else None
        )
        av_p = av_map.get(profile.avatar)
        paths = await asyncio.to_thread(
            self.render_profile,
            profile,
            recent,
            theme=theme,
            text_content_mode=text_content_mode,
            post_count=post_count,
            banner_path=b_path,
            avatar_path=av_p,
            media_map=media_map,
            avatar_paths=av_map,
        )
        return self._save_to_cache(paths, key)

    async def render_search_async(
        self,
        results: list[tuple[TweetData, str]],
        *,
        keyword: str = "",
        accounts: list[str] | None = None,
        text_content_mode: str = "both",
        theme: str | None = None,
    ) -> list[Path]:
        key = f"se2|{[(d.tweet_id, d.bookmarks) for d, _ in results]}|{keyword}|{text_content_mode}|{self._theme_key(theme)}|{self.render_backend}"
        cached = self._cache_paths(key)
        if cached:
            return cached
        if self.render_backend in ("t2i", "auto") and self.t2i_client is not None:
            td = self._t2i_theme_dict(theme)
            items = [
                build_card_item(
                    d, text_mode=text_content_mode, with_quote=False, media_suffix="（链接）", show_stats=True
                )
                for d, _ in results
            ]
            payload = {
                "theme": td,
                "header": {"title": f"X 搜索：{keyword or '最新动态'}", "sub": f"共 {len(results)} 条结果"},
                "items": items,
                "show_line": False,
            }
            path = await self.t2i_client.render(X_CARD_TMPL, payload)
            if path and path.exists():
                return self._save_to_cache([path], key)
            if self.render_backend == "t2i" and not self.fallback_to_pillow:
                return []
        av_map, media_map = (
            await self._prefetch_images([d for d, _ in results]) if self.render_backend != "t2i" else ({}, {})
        )
        paths = await asyncio.to_thread(
            self.render_search,
            results,
            keyword=keyword,
            accounts=accounts,
            theme=theme,
            text_content_mode=text_content_mode,
            media_map=media_map,
            avatar_paths=av_map,
        )
        return self._save_to_cache(paths, key)

    async def probe_t2i(self) -> ProbeResult:
        if self.t2i_client is None:
            return ProbeResult(ok=False, error="未配置自定义 t2i 端点（render.t2i_custom_endpoint 为空）")
        return await self.t2i_client.probe(force=True)

    async def close(self) -> None:
        if self._own_client and self._client is not None:
            await self._client.aclose()
            self._client = None


__all__ = ["Renderer"]
