# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""SourceChain：多源降级编排器（健康熔断、预算截断、长文补全、免费翻译重试、短链展开）。"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from ..errors import ErrorKind
from ..models import ProfileData, TweetData
from ..net import is_allowed_url, redact_url
from ..search import DEFAULT_SOURCE_ORDER, PARSE_SOURCE_CHOICES, parse_source_order_list
from ..urls import DEFAULT_USER_AGENT, exc_text, extract_client_redirect, extract_tweet_ids
from .base import StatusSource, fetch_json
from .fxtwitter import FxTwitterSource
from .mirrors import MirrorSource
from .oembed import OEmbedSource
from .syndication import SyndicationSource

_logger = logging.getLogger("astrbot.plugin.astrbot_plugin_x_tweet")


@dataclass
class SourceHealth:
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    half_open_in_flight: bool = False
    last_error: str = ""
    last_success_at: float = 0.0
    total_success: int = 0
    total_fail: int = 0


class SourceChain:
    """管理四个数据源客户端编排、429/失败熔断、剩余预算分配与长文截断补全。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        source_order: str | list[str] = "fxtwitter, mirror, syndication, oembed",
        timeout: float = 20.0,
        total_timeout: float = 90.0,
        user_agent: str = DEFAULT_USER_AGENT,
        enable_mirror_sources: bool = True,
        mirror_fx_instances: list[str] | None = None,
        not_found_fast_fail: bool = True,
        circuit_threshold: int = 3,
        circuit_cooldown_seconds: float = 300.0,
        max_concurrency: int = 6,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.client = client
        self.timeout = float(timeout)
        self.total_timeout = float(total_timeout)
        self.user_agent = user_agent
        self.not_found_fast_fail = not_found_fast_fail
        self.circuit_threshold = max(1, int(circuit_threshold))
        self.circuit_cooldown = float(circuit_cooldown_seconds)
        self.abort_check = abort_check
        self._gate = asyncio.Semaphore(max(1, int(max_concurrency)))

        fx = FxTwitterSource(client, user_agent=user_agent, abort_check=abort_check)
        self.fx = fx
        mirrors = MirrorSource(
            client,
            mirror_fx_instances or [],
            enabled=enable_mirror_sources,
            user_agent=user_agent,
            abort_check=abort_check,
        )
        synd = SyndicationSource(client, user_agent=user_agent, abort_check=abort_check)
        oembed = OEmbedSource(client, user_agent=user_agent, abort_check=abort_check)
        self.sources: dict[str, Any] = {
            "fxtwitter": fx,
            "mirror": mirrors,
            "syndication": synd,
            "oembed": oembed,
        }
        requested = (
            parse_source_order_list(source_order)
            if isinstance(source_order, str)
            else [k for k in (source_order or []) if k in PARSE_SOURCE_CHOICES]
        )
        self.source_order: list[str] = []
        for k in [*requested, *DEFAULT_SOURCE_ORDER]:
            if k not in self.source_order:
                self.source_order.append(k)
        self._health: dict[str, SourceHealth] = {k: SourceHealth() for k in self.sources}

    def _aborted(self) -> bool:
        return bool(self.abort_check and self.abort_check())

    def _is_skipped(self, key: str, now: float) -> tuple[bool, str]:
        """检查源是否应跳过（冷却中、未启用镜像）。"""
        if key == "mirror" and not self.sources["mirror"].instances:
            return True, "not_configured"
        h = self._health[key]
        if now < h.cooldown_until:
            return True, "cooldown"
        # 冷却刚结束，进入半开探测：限制只有一个半开在途请求
        if h.cooldown_until > 0 and h.half_open_in_flight:
            return True, "half_open_busy"
        return False, ""

    def _record_result(self, key: str, ok: bool, err: Optional[TweetData] = None) -> None:
        h = self._health[key]
        now = time.monotonic()
        was_half_open = h.cooldown_until > 0 and h.cooldown_until <= now
        h.half_open_in_flight = False
        if ok:
            h.consecutive_failures = 0
            h.cooldown_until = 0.0
            h.last_error = ""
            h.last_success_at = time.time()
            h.total_success += 1
            return
        # NOT_CONFIGURED / CANCELLED / INVALID_INPUT 不计入源故障
        kind = err.kind if err is not None else ErrorKind.UNKNOWN
        if kind in (
            ErrorKind.NOT_CONFIGURED,
            ErrorKind.CANCELLED,
            ErrorKind.INVALID_INPUT,
            ErrorKind.NOT_FOUND,
            ErrorKind.PRIVATE,
        ):
            # 明确的推文业务状态不是源故障；半开探测拿到明确响应也说明源活着
            if was_half_open and kind in (ErrorKind.NOT_FOUND, ErrorKind.PRIVATE):
                h.cooldown_until = 0.0
                h.consecutive_failures = 0
            return
        h.total_fail += 1
        h.consecutive_failures += 1
        h.last_error = (err.error if err else "")[:120]
        if kind is ErrorKind.RATE_LIMITED or h.consecutive_failures >= self.circuit_threshold or was_half_open:
            ra = (err.retry_after or 0) if err else 0
            # 429 冷却时间取 Retry-After（封顶 30s）与常规冷却中较小者，避免一个源长期禁闭
            cool = min(
                self.circuit_cooldown,
                max(10.0, min(30.0, ra))
                if kind is ErrorKind.RATE_LIMITED and ra > 0
                else min(60.0, self.circuit_cooldown),
            )
            h.cooldown_until = now + cool
            h.consecutive_failures = max(h.consecutive_failures, self.circuit_threshold)

    async def _call_source(self, key: str, tweet_id: str, *, translate_lang: str, budget: float) -> TweetData:
        src = self.sources[key]
        now = time.monotonic()
        h = self._health[key]
        if h.cooldown_until > 0 and h.cooldown_until <= now:
            h.half_open_in_flight = True
        try:
            coro = src.fetch_status(tweet_id, translate_lang=translate_lang, timeout=budget)
            return await asyncio.wait_for(coro, timeout=max(1.0, budget + 2.0))
        except asyncio.TimeoutError:
            return TweetData(tweet_id=tweet_id).set_error("单源请求预算超时", kind=ErrorKind.NETWORK)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return TweetData(tweet_id=tweet_id).set_error(f"源内部异常：{exc_text(exc)}", kind=ErrorKind.SERVER)

    async def fetch_status(
        self,
        tweet_id: str,
        *,
        translate_lang: str = "",
        deadline: float | None = None,
        use_cache: bool = True,
    ) -> TweetData:
        """按源顺序拉取推文；自动跳过冷却源、对 429 有界退避、Syndication 截断继续补全。

        Args:
            deadline: time.monotonic() 绝对截止时间；为空则用 self.total_timeout。
        """
        end = deadline if deadline is not None else (time.monotonic() + self.total_timeout)
        async with self._gate:
            return await self._fetch_fallback(tweet_id, translate_lang=translate_lang, end=end)

    async def _fetch_fallback(self, tweet_id: str, *, translate_lang: str, end: float) -> TweetData:
        best_partial: Optional[TweetData] = None
        first_error: Optional[TweetData] = None
        not_found_votes = 0

        for key in self.source_order:
            if self._aborted():
                return TweetData(tweet_id=tweet_id).set_error("解析已中止", kind=ErrorKind.CANCELLED)
            remaining = end - time.monotonic()
            if remaining < 1.5:
                break
            skip, reason = self._is_skipped(key, time.monotonic())
            if skip:
                if reason == "cooldown":
                    _logger.debug("[x_tweet] 源 %s 处于冷却期，跳过", key)
                continue

            # 剩余预算下最多分给当前源 45%，保留足够余量给后续异构备用源；最后一个源可用剩余全部
            budget = min(self.timeout, max(3.0, remaining * 0.45))
            lang_arg = translate_lang if key == "fxtwitter" else ""
            cand = await self._call_source(key, tweet_id, translate_lang=lang_arg, budget=budget)

            # 429 处理：若 Retry-After 较短且在预算内，退避后原地重试一次
            if not cand.ok and cand.kind is ErrorKind.RATE_LIMITED:
                ra = min(30.0, cand.retry_after or 2.0)
                if ra <= (end - time.monotonic()) - 3.0 and ra <= 10.0:
                    await asyncio.sleep(ra)
                    if not self._aborted() and (end - time.monotonic()) > 3.0:
                        cand = await self._call_source(
                            key,
                            tweet_id,
                            translate_lang=lang_arg,
                            budget=min(self.timeout, end - time.monotonic() - 1.0),
                        )

            self._record_result(key, cand.ok, None if cand.ok else cand)

            if cand.ok:
                if cand.text_truncated:
                    _logger.info("[x_tweet] 源 %s 返回的推文 %s 正文被截断，继续尝试后续源补全文", key, tweet_id)
                    if best_partial is None or len(cand.text) > len(best_partial.text):
                        best_partial = cand
                    continue  # 继续寻找完整正文
                return cand

            if cand.kind is ErrorKind.NOT_CONFIGURED:
                continue
            if first_error is None:
                first_error = cand
            if cand.kind in (ErrorKind.NOT_FOUND, ErrorKind.PRIVATE):
                not_found_votes += 1
                # 明确 404/私有：如果已有完整部分结果直接返回，否则快路径早停（再给一个源交叉验证一次）
                if not_found_votes >= 2 or (
                    self.not_found_fast_fail
                    and key in ("fxtwitter", "oembed")
                    and not_found_votes >= 1
                    and best_partial is not None
                ):
                    return best_partial if best_partial is not None else cand
                if self.not_found_fast_fail and not_found_votes >= 2:
                    return cand

        if best_partial is not None:
            best_partial.error = ""
            best_partial.error_kind = ""
            return best_partial

        if first_error is not None:
            return first_error
        return TweetData(tweet_id=tweet_id).set_error("所有可用解析源均未在预算内返回结果", kind=ErrorKind.NETWORK)

    # 兼容旧命名别名
    parse = fetch_status

    async def retry_free_translation_once(self, tweet_id: str, target_lang: str, timeout: float = 10.0) -> TweetData:
        """仅向 FxTwitter 主站请求一次免费译文（不触发整条多源链）。"""
        return await self.fx.fetch_status(tweet_id, translate_lang=target_lang, timeout=timeout)

    async def fetch_profile(self, handle: str, *, timeout: float | None = None, use_cache: bool = True) -> ProfileData:
        """拉取主页资料，FxTwitter 主站失败时可尝试镜像的同路径接口。"""
        budget = timeout or self.timeout
        async with self._gate:
            prof = await self.fx.fetch_profile(handle, timeout=budget)
            if prof.ok:
                return prof
            # 镜像 fallback
            mirror: MirrorSource = self.sources["mirror"]
            for inst in mirror.instances[:3]:
                url = f"{inst}/2/profile/{urllib.parse.quote(handle)}"
                host = url.split("://", 1)[-1].split("/", 1)[0]
                payload, err = await fetch_json(
                    self.client, url, timeout=budget, allow_suffixes=None, allow_hosts=(host,), retry_transient=0
                )
                if not err and isinstance(payload, dict) and isinstance(payload.get("user"), dict):
                    user = payload["user"]
                    from ..urls import clean_str, to_int, truthy

                    p2 = ProfileData(handle=clean_str(user.get("screen_name")) or handle)
                    p2.url = clean_str(user.get("url")) or f"https://x.com/{p2.handle}"
                    p2.name = clean_str(user.get("name"))
                    p2.description = clean_str(user.get("description"))
                    p2.avatar = clean_str(user.get("avatar_url"))
                    p2.banner = clean_str(user.get("banner_url"))
                    p2.location = clean_str(user.get("location"))
                    p2.website = clean_str(user.get("website"))
                    p2.joined = clean_str(user.get("joined"))
                    p2.followers = to_int(user.get("followers"))
                    p2.following = to_int(user.get("following"))
                    p2.verified = truthy(user.get("verification") or user.get("is_blue_verified"))
                    p2.source = "mirror"
                    p2.fetched_at = time.time()
                    return p2
            return prof

    async def fetch_timeline(
        self,
        handle: str,
        *,
        with_replies: bool = True,
        since: Optional[int] = None,
        count: int = 30,
        timeout: Optional[float] = None,
    ) -> tuple[list[dict[str, Any]], Optional[Exception]]:
        """拉取账号时间线（搜索与主页「最近推文」共用）。"""
        async with self._gate:
            statuses, err = await self.fx.fetch_timeline(
                handle, with_replies=with_replies, since=since, count=count, timeout=timeout or self.timeout
            )
            if statuses or err is None:
                return statuses, err
            # FxTwitter 主站时间线失败时尝试镜像实例的 /2/profile/{handle}/statuses
            mirror: MirrorSource = self.sources["mirror"]
            for inst in mirror.instances[:2]:
                from .base import SEARCH_STATUSES_API

                u = inst + SEARCH_STATUSES_API.split(".com", 1)[1].format(handle=urllib.parse.quote(handle))
                host = u.split("://", 1)[-1].split("/", 1)[0]
                payload, ferr = await fetch_json(
                    self.client,
                    u,
                    params={"count": str(max(5, min(100, count)))},
                    timeout=timeout or self.timeout,
                    allow_suffixes=None,
                    allow_hosts=(host,),
                    retry_transient=0,
                )
                if not ferr and isinstance(payload, dict) and isinstance(payload.get("results"), list):
                    return [x for x in payload["results"] if isinstance(x, dict)], None
            return [], err

    def status_report(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        out = []
        for key in self.source_order:
            h = self._health[key]
            state = "healthy"
            if key == "mirror" and not self.sources["mirror"].instances:
                state = "未配置镜像"
            elif now < h.cooldown_until:
                state = f"冷却中({int(h.cooldown_until - now)}s)"
            elif h.cooldown_until > 0:
                state = "半开探测"
            out.append(
                {
                    "key": key,
                    "label": PARSE_SOURCE_CHOICES.get(key, key),
                    "state": state,
                    "success": h.total_success,
                    "fail": h.total_fail,
                    "last_error": h.last_error,
                }
            )
        return out

    async def expand_tco(self, url: str, max_redirects: int = 5, timeout: float = 12.0) -> str:
        """展开 t.co 短链（兼容 HTTP 301/302 与 HTTP 200 + HTML meta/title/JS 跳转）。

        逐跳做公网安全校验、限制 64KB 响应体；失败原样返回传入的 url。
        """
        if not url or not url.lower().startswith("https://t.co/"):
            return url
        current = url
        try:
            for _ in range(max_redirects):
                if not is_allowed_url(current, allow_any_host=True):
                    return url
                async with self.client.stream(
                    "GET",
                    current,
                    headers={"User-Agent": self.user_agent, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                    timeout=timeout,
                    follow_redirects=False,
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                        candidate = urllib.parse.urljoin(current, resp.headers["location"])
                        if not is_allowed_url(candidate, allow_any_host=True):
                            return url
                        current = candidate
                        if extract_tweet_ids(current):
                            return current
                        continue
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in resp.aiter_bytes(4096):
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= 65536:
                            break
                    body = b"".join(chunks).decode("utf-8", errors="ignore")
                    target = extract_client_redirect(body)
                    if target and target != current:
                        candidate = urllib.parse.urljoin(current, target)
                        if not is_allowed_url(candidate, allow_any_host=True):
                            return url
                        current = candidate
                        if extract_tweet_ids(current):
                            return current
                        continue
                    return current
        except Exception as exc:
            _logger.debug("[x_tweet] t.co 展开失败（%s）：%s", redact_url(url), type(exc).__name__)
        return current

    async def close(self) -> None:
        """关闭共享 HTTP 客户端（仅在插件 terminate 排空任务后调用）。"""
        try:
            await self.client.aclose()
        except Exception:
            pass


__all__ = [
    "SourceChain",
    "SourceHealth",
    "FxTwitterSource",
    "MirrorSource",
    "SyndicationSource",
    "OEmbedSource",
    "StatusSource",
]
