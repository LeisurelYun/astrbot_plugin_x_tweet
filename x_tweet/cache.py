# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""缓存管理器：内存 LRU + 磁盘原子写缓存 + 媒体 LRU 清理 + 会话 KV 状态。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

from .models import ProfileData, TweetData
from .urls import stable_digest

OWNER_MARKER_NAME = ".x_tweet_cache_owner"
DISK_CACHE_MAX_AGE_SECONDS = 7 * 86400


class _BoundedLRU:
    def __init__(self, max_entries: int, ttl: float) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl = float(ttl)
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any | None:
        item = self._data.get(key)
        if item is None:
            return None
        ts, val = item
        if self.ttl > 0 and (time.time() - ts) > self.ttl:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return val

    def put(self, key: str, value: Any) -> None:
        self._data[key] = (time.time(), value)
        self._data.move_to_end(key)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


class CacheManager:
    def __init__(
        self,
        cache_dir: Path | str,
        *,
        max_media_files: int = 300,
        disk_ttl_seconds: float = DISK_CACHE_MAX_AGE_SECONDS,
        memory_ttl_seconds: float = 1800.0,
        plugin_data_root: Path | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.data_cache_dir = self.cache_dir / "data"
        self.card_cache_dir = self.cache_dir / "cards"
        self.avatar_cache_dir = self.cache_dir / "avatars"
        for d in (self.cache_dir, self.data_cache_dir, self.card_cache_dir, self.avatar_cache_dir):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        self._ensure_owner_marker()
        self.max_media_files = max(0, int(max_media_files))
        self.disk_ttl_seconds = float(disk_ttl_seconds)
        self._mem: _BoundedLRU = _BoundedLRU(500, memory_ttl_seconds)
        self._profiles: _BoundedLRU = _BoundedLRU(64, memory_ttl_seconds)
        self._typeahead: _BoundedLRU = _BoundedLRU(64, 900.0)
        self._session_last_tweet: _BoundedLRU = _BoundedLRU(512, 7 * 86400)
        self._locks: dict[str, asyncio.Lock] = {}
        self.plugin_data_root = Path(plugin_data_root) if plugin_data_root else self.cache_dir.parent

    def _ensure_owner_marker(self) -> None:
        try:
            marker = self.cache_dir / OWNER_MARKER_NAME
            if not marker.exists():
                marker.write_text("owned by astrbot_plugin_x_tweet\n", encoding="utf-8")
        except OSError:
            pass

    def _path_for_tweet(self, tweet_id: str) -> Path:
        safe = "".join(ch for ch in tweet_id if ch.isdigit())[:25]
        if not safe:
            safe = stable_digest(tweet_id)
        return self.data_cache_dir / f"{safe}.json"

    def _path_for_profile(self, handle: str) -> Path:
        safe = stable_digest(handle.lower())
        return self.data_cache_dir / f"profile_{safe}.json"

    async def get_tweet(self, tweet_id: str) -> Optional[TweetData]:
        hit = self._mem.get(tweet_id)
        if isinstance(hit, TweetData):
            return hit
        path = self._path_for_tweet(tweet_id)
        try:
            if not path.exists():
                return None
            if (time.time() - path.stat().st_mtime) > self.disk_ttl_seconds:
                return None
            raw = await asyncio.to_thread(path.read_text, "utf-8")
            data = TweetData.from_dict(json.loads(raw))
            if data.ok and data.tweet_id == tweet_id and not data.text_truncated:
                self._mem.put(tweet_id, data)
                return data
        except Exception:
            return None
        return None

    async def put_tweet(self, data: TweetData) -> None:
        if not data or not data.ok or not data.tweet_id:
            return
        self._mem.put(data.tweet_id, data)
        path = self._path_for_tweet(data.tweet_id)
        tmp = path.with_name(path.name + ".part")
        try:
            content = json.dumps(data.to_dict(), ensure_ascii=False)
            await asyncio.to_thread(tmp.write_text, content, "utf-8")
            await asyncio.to_thread(os.replace, tmp, path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    async def get_profile(self, handle: str) -> Optional[ProfileData]:
        key = handle.lower()
        hit = self._profiles.get(key)
        if isinstance(hit, ProfileData):
            return hit
        path = self._path_for_profile(handle)
        try:
            if path.exists() and (time.time() - path.stat().st_mtime) <= self.disk_ttl_seconds:
                raw = await asyncio.to_thread(path.read_text, "utf-8")
                prof = ProfileData.from_dict(json.loads(raw))
                if prof.ok:
                    self._profiles.put(key, prof)
                    return prof
        except Exception:
            pass
        return None

    async def put_profile(self, prof: ProfileData) -> None:
        if not prof or not prof.ok:
            return
        self._profiles.put(prof.handle.lower(), prof)
        path = self._path_for_profile(prof.handle)
        tmp = path.with_name(path.name + ".part")
        try:
            await asyncio.to_thread(tmp.write_text, json.dumps(prof.to_dict(), ensure_ascii=False), "utf-8")
            await asyncio.to_thread(os.replace, tmp, path)
        except Exception:
            pass

    def get_typeahead(self, query: str) -> Optional[tuple[list[str], str]]:
        hit = self._typeahead.get(query.lower())
        return (list(hit[0]), hit[1]) if isinstance(hit, tuple) else None

    def put_typeahead(self, query: str, handles: list[str], err: str = "") -> None:
        self._typeahead.put(query.lower(), (list(handles), err))

    def record_session_tweet(self, umo: str, tweet_id: str) -> None:
        if umo and tweet_id:
            self._session_last_tweet.put(umo, tweet_id)

    def last_tweet_for(self, umo: str) -> str:
        return str(self._session_last_tweet.get(umo) or "")

    async def put_kv_safe(self, star: Any, key: str, value: Any) -> bool:
        try:
            if hasattr(star, "put_kv_data"):
                await star.put_kv_data(key, value)
                return True
        except Exception:
            pass
        return False

    async def get_kv_safe(self, star: Any, key: str, default: Any = None) -> Any:
        try:
            if hasattr(star, "get_kv_data"):
                return await star.get_kv_data(key, default)
        except Exception:
            pass
        return default

    def clear_memory(self) -> None:
        self._mem.clear()
        self._profiles.clear()
        self._typeahead.clear()

    def cache_stats(self) -> dict[str, Any]:
        media_files = 0
        data_files = 0
        media_bytes = 0
        for p in self.cache_dir.iterdir() if self.cache_dir.exists() else []:
            try:
                if p.is_file() and not p.name.startswith(".") and p.suffix != ".part":
                    media_files += 1
                    media_bytes += p.stat().st_size
            except OSError:
                pass
        for sub in (self.data_cache_dir, self.card_cache_dir):
            for p in sub.iterdir() if sub.exists() else []:
                try:
                    if p.is_file() and p.suffix.lower() in (".json", ".png", ".jpg", ".jpeg"):
                        data_files += 1
                        media_bytes += p.stat().st_size
                except OSError:
                    pass
        return {
            "media_files": media_files,
            "data_files": data_files,
            "total_mb": round(media_bytes / 1048576, 2),
            "memory_entries": len(self._mem),
        }

    async def cleanup_expired(self, *, max_age_seconds: float | None = None, dry_run: bool = False) -> dict[str, int]:
        max_age = self.disk_ttl_seconds if max_age_seconds is None else float(max_age_seconds)
        return await asyncio.to_thread(self._cleanup_sync, max_age, dry_run)

    def _cleanup_sync(self, max_age: float, dry_run: bool) -> dict[str, int]:
        now = time.time()
        deleted = 0
        freed = 0

        # 1) 数据缓存目录（由本插件专属管理的 data 子目录）：清理过期 JSON 与 .part
        try:
            for p in self.data_cache_dir.iterdir():
                if not p.is_file() or not (p.name.endswith(".json") or p.name.endswith(".json.part")):
                    continue
                try:
                    st = p.stat()
                    if now - st.st_mtime > max_age:
                        if not dry_run:
                            p.unlink(missing_ok=True)
                        deleted += 1
                        freed += st.st_size
                except OSError:
                    continue
        except OSError:
            pass

        # 2) 媒体与卡片目录 LRU 容量淘汰：只删本插件命名规范的文件，绝不误删用户自命名图片
        if self.max_media_files >= 0:
            candidates: list[tuple[float, int, Path]] = []
            for folder in (self.cache_dir, self.card_cache_dir, self.avatar_cache_dir):
                try:
                    items = list(folder.iterdir())
                except OSError:
                    continue
                for p in items:
                    if not p.is_file() or p.name == OWNER_MARKER_NAME or p.name.startswith("."):
                        continue
                    stem = p.stem.lower()
                    first_part = stem.split("_")[0]
                    is_own_named = (stem.startswith(("nx_", "av_", "m_", "bn_", "avatar_")) and len(stem) >= 12) or (
                        first_part.isdigit() and 5 <= len(first_part) <= 25
                    )
                    if folder == self.cache_dir and not is_own_named:
                        continue
                    if folder != self.cache_dir and p.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                        continue
                    try:
                        st = p.stat()
                        candidates.append((st.st_mtime, st.st_size, p))
                    except OSError:
                        continue
            candidates.sort(key=lambda x: x[0])
            excess = max(0, len(candidates) - self.max_media_files)
            for _mtime, size, p in candidates[:excess]:
                try:
                    if not dry_run:
                        p.unlink(missing_ok=True)
                    deleted += 1
                    freed += size
                except OSError:
                    continue
        return {"deleted_files": deleted, "freed_bytes": freed}


__all__ = ["CacheManager"]
