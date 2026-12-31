# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""媒体下载器：流式读满、大小/Content-Type 校验、SSRF 逐跳复验、yt-dlp 代理透传与子进程回收。"""

from __future__ import annotations

import asyncio
import os
import sys
import urllib.parse
import weakref
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from .net import is_safe_media_url, is_safe_public_url, redact_url
from .urls import DEFAULT_USER_AGENT, apply_image_size, stable_digest, strip_url_query

MEDIA_DOWNLOAD_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0)


class _MediaTooLargeError(Exception):
    pass


class MediaDownloader:
    """共享插件 HTTP 客户端的媒体下载器（不自行关闭共享 client）。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        cache_dir: Path | str,
        max_image_size: float = 10.0,
        max_video_size: float = 50.0,
        *,
        timeout: float = 20.0,
        download_timeout: float = 180.0,
        user_agent: str = DEFAULT_USER_AGENT,
        yt_dlp_path: str = "",
        cookie_file: str = "",
        proxy: str = "",
        cache_max_files: int = 300,
        abort_check: Optional[Callable[[], bool]] = None,
        logger: Any = None,
    ) -> None:
        self.client = client
        self.cache_dir = Path(cache_dir)
        self.max_image_size = max(1, int(max_image_size))
        self.max_video_size = max(1, int(max_video_size))
        self.timeout = float(timeout)
        self.download_timeout = float(download_timeout)
        self.user_agent = user_agent
        self.yt_dlp_path = (yt_dlp_path or "").strip()
        self.cookie_file = (cookie_file or "").strip()
        self.proxy = (proxy or "").strip()
        self.cache_max_files = max(0, int(cache_max_files))
        self.abort_check = abort_check
        self.log = logger
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._procs: set[Any] = set()
        self._closing = False
        self.ensure_cache_dir()

    def _warn(self, msg: str) -> None:
        if self.log is not None:
            self.log.warning(msg)

    def ensure_cache_dir(self) -> bool:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            return True
        except Exception:
            self._warn(f"[x_tweet] 媒体缓存目录不可用：{self.cache_dir}")
            return False

    def _should_abort(self) -> bool:
        if self._closing:
            return True
        return bool(self.abort_check and self.abort_check())

    def build_cache_path(self, tweet_id: str, url: str, suffix: str = "", variant: str = "") -> Path:
        clean = strip_url_query(url)
        name = Path(urllib.parse.urlsplit(clean).path).name or "media"
        safe_tid = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(tweet_id))[:64] or "item"
        _stem, dot, ext = name.rpartition(".")
        ext_part = f".{ext}" if dot and len(ext) <= 5 and ext.isalnum() else ".jpg"
        digest = stable_digest(f"{clean}|{variant}")
        return self.cache_dir / f"{safe_tid}_{digest}{suffix}{ext_part}"

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def download_image(self, tweet_id: str, url: str, variant: str = "") -> Optional[Path]:
        if not url:
            return None
        sized = apply_image_size(url, variant) if variant else url
        return await self._download_media(
            tweet_id=tweet_id,
            url=sized,
            max_bytes=self.max_image_size * 1024 * 1024,
            kind="图片",
            variant=variant,
            expected_prefix="image/",
        )

    async def download_video(self, tweet_id: str, url: str) -> Optional[Path]:
        if not url:
            return None
        max_bytes = self.max_video_size * 1024 * 1024
        clean_url = strip_url_query(url)
        if self._should_abort():
            return None
        target = self.cache_dir / f"{tweet_id}_video_{stable_digest(clean_url)}.mp4"
        lock = self._lock_for(f"video:{clean_url}")
        async with lock:
            if target.exists() and target.stat().st_size > 0:
                try:
                    os.utime(target, None)
                except OSError:
                    pass
                return target
            if clean_url.lower().endswith(".mp4") or "video.twimg.com" in clean_url:
                path = await self._download_media(
                    tweet_id=tweet_id,
                    url=clean_url,
                    max_bytes=max_bytes,
                    kind="视频",
                    explicit_path=target,
                    expected_prefix="video/",
                )
                if path is not None:
                    return path
            return await self._download_with_ytdlp(tweet_id, url, target, max_bytes)

    async def _download_media(
        self,
        tweet_id: str,
        url: str,
        max_bytes: int,
        kind: str,
        *,
        explicit_path: Optional[Path] = None,
        variant: str = "",
        expected_prefix: str = "",
    ) -> Optional[Path]:
        if not is_safe_media_url(url):
            self._warn(f"[x_tweet] {kind}地址不在允许域名内，已跳过：{redact_url(url)}")
            return None
        target = explicit_path or self.build_cache_path(tweet_id, url, variant=variant)
        if target.resolve().parent != self.cache_dir.resolve():
            target = self.cache_dir / f"{tweet_id}_{target.name}"
        lock = self._lock_for(str(target))

        async with lock:
            if target.exists() and target.stat().st_size > 0:
                try:
                    os.utime(target, None)
                except OSError:
                    pass
                return target
            temp = target.with_name(target.name + ".part")
            attempt = 0
            while True:
                if self._should_abort():
                    temp.unlink(missing_ok=True)
                    return None
                try:
                    ok = await self._download_to_file(temp, url, max_bytes, expected_prefix)
                    if not ok:
                        temp.unlink(missing_ok=True)
                        return None
                    break
                except _MediaTooLargeError:
                    temp.unlink(missing_ok=True)
                    return None
                except httpx.TimeoutException:
                    temp.unlink(missing_ok=True)
                    self._warn(f"[x_tweet] {kind}下载超时：{redact_url(url)}")
                    return None
                except asyncio.CancelledError:
                    temp.unlink(missing_ok=True)
                    raise
                except Exception as exc:
                    temp.unlink(missing_ok=True)
                    is_transient = isinstance(exc, (httpx.NetworkError, httpx.ProtocolError))
                    if is_transient and attempt < len(MEDIA_DOWNLOAD_RETRY_DELAYS):
                        delay = MEDIA_DOWNLOAD_RETRY_DELAYS[attempt]
                        attempt += 1
                        await asyncio.sleep(delay)
                        continue
                    self._warn(f"[x_tweet] {kind}下载失败（{type(exc).__name__}）：{redact_url(url)}")
                    return None

            if not temp.exists() or temp.stat().st_size == 0:
                temp.unlink(missing_ok=True)
                return None
            try:
                os.replace(temp, target)
            except OSError:
                temp.unlink(missing_ok=True)
                return None
            return target

    async def _download_to_file(self, temp: Path, url: str, max_bytes: int, expected_prefix: str = "") -> bool:
        current = url
        for _ in range(5):
            if self._should_abort() or not is_safe_media_url(current):
                return False
            async with self.client.stream(
                "GET",
                current,
                headers={"User-Agent": self.user_agent, "Referer": "https://x.com/"},
                timeout=self.timeout,
                follow_redirects=False,
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        return False
                    current = urllib.parse.urljoin(current, location)
                    continue
                if response.status_code >= 400:
                    return False
                content_type = (response.headers.get("content-type", "") or "").split(";")[0].strip().lower()
                allowed_types = ("image/", "video/") if not expected_prefix else (expected_prefix,)
                if content_type and not (
                    content_type.startswith(allowed_types)
                    or (not expected_prefix and content_type in ("application/octet-stream", "binary/octet-stream"))
                ):
                    return False
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    return False
                downloaded = 0
                with open(temp, "wb") as fp:
                    async for chunk in response.aiter_bytes(64 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > max_bytes:
                            raise _MediaTooLargeError
                        if self._should_abort():
                            raise asyncio.CancelledError
                        fp.write(chunk)
                return True
        return False

    async def _resolve_yt_dlp(self) -> list[str]:
        if self.yt_dlp_path:
            p = Path(self.yt_dlp_path)
            if p.exists():
                if p.stem.lower() in ("python", "python3", "py"):
                    return [str(p), "-m", "yt_dlp"]
                return [str(p)]
            if self.yt_dlp_path.lower() in ("python", "python3"):
                return [self.yt_dlp_path, "-m", "yt_dlp"]
        import shutil

        found = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
        if found:
            return [found]
        try:
            import importlib.util

            if importlib.util.find_spec("yt_dlp") is not None:
                return [sys.executable, "-m", "yt_dlp"]
        except Exception:
            pass
        return []

    def _subprocess_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "APPDATA", "TEMP", "TMP", "USERPROFILE", "HOME", "LANG", "PATHEXT"):
            v = os.environ.get(key)
            if v:
                env[key] = v
        env["PYTHONIOENCODING"] = "utf-8"
        if self.proxy:
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                env[k] = self.proxy
        return env

    async def _terminate_process(self, proc: Any) -> None:
        if proc is None or getattr(proc, "returncode", None) is not None:
            self._procs.discard(proc)
            return
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
        self._procs.discard(proc)

    async def _download_with_ytdlp(self, tweet_id: str, url: str, target: Path, max_bytes: int) -> Optional[Path]:
        if self._should_abort() or not is_safe_public_url(url):
            return None
        cmd_prefix = await self._resolve_yt_dlp()
        if not cmd_prefix:
            self._warn("[x_tweet] 未找到 yt-dlp，无法下载该无直链视频，降级为发送链接")
            return None
        template = str(target.with_suffix("")) + ".%(ext)s"
        cmd = [
            *cmd_prefix,
            "--no-playlist",
            "--no-warnings",
            "--no-progress",
            "--retries",
            "3",
            "--socket-timeout",
            str(int(self.timeout)),
            "--max-filesize",
            str(max_bytes),
            "-f",
            "mp4/bv*+ba/b",
            "-o",
            template,
        ]
        if self.cookie_file and Path(self.cookie_file).exists():
            cmd.extend(["--cookies", self.cookie_file])
        if self.proxy:
            cmd.extend(["--proxy", self.proxy])
        cmd.extend(["--", url])

        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._subprocess_env(),
            )
            self._procs.add(process)
            _out, _err = await asyncio.wait_for(process.communicate(), timeout=self.download_timeout)
        except asyncio.TimeoutError:
            self._warn(f"[x_tweet] yt-dlp 下载超时（{self.download_timeout} 秒）")
            if process is not None:
                await self._terminate_process(process)
            return None
        except asyncio.CancelledError:
            if process is not None:
                await self._terminate_process(process)
            raise
        except Exception as exc:
            self._warn(f"[x_tweet] 调用 yt-dlp 失败：{type(exc).__name__}")
            if process is not None:
                await self._terminate_process(process)
            return None
        finally:
            if process is not None and process.returncode is not None:
                self._procs.discard(process)

        if process.returncode != 0:
            return None
        produced: Optional[Path] = None
        if target.exists() and target.stat().st_size > 0:
            produced = target
        else:
            candidates = sorted(
                self.cache_dir.glob(f"{target.stem}.*"),
                key=lambda p: p.stat().st_size if p.exists() else 0,
                reverse=True,
            )
            for c in candidates:
                if c.name.endswith((".part", ".ytdl", ".json", ".part-Frag")):
                    continue
                if c.is_file() and c.stat().st_size > 0:
                    produced = c
                    break
        if produced is None:
            return None
        if produced.stat().st_size > max_bytes:
            produced.unlink(missing_ok=True)
            return None
        return produced

    async def terminate_children(self) -> None:
        self._closing = True
        procs = list(self._procs)
        if procs:
            await asyncio.gather(*(self._terminate_process(p) for p in procs), return_exceptions=True)
        self._locks.clear()

    async def close(self) -> None:
        await self.terminate_children()


__all__ = ["MediaDownloader"]
