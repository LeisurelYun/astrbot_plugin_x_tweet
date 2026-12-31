# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""astrbot_plugin_x_tweet v2 —— 薄入口（框架接线：事件 / 命令 / LLM 工具 / 按钮 / 生命周期）。

导入期第一动作执行旧平铺配置 → 6 分组的无损迁移（赶在 AstrBot AstrBotConfig 裁剪未知键之前）。
测试可通过环境变量 X_TWEET_SKIP_BOOT_MIGRATE=1 跳过启动迁移。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from astrbot.core.message.message_event_result import MessageEventResult

from .x_tweet.config import AppConfig, migrate_legacy_config_file

if os.environ.get("X_TWEET_SKIP_BOOT_MIGRATE", "0") != "1":
    _mig = migrate_legacy_config_file()
    if _mig.get("migrated"):
        logger.info("[x_tweet] 配置已自动迁移至 v2 分组结构（变更 %s 项），原配置已备份。", _mig.get("changed", 0))
    elif _mig.get("error"):
        logger.warning("[x_tweet] 配置迁移已跳过（原配置未改动）：%s", _mig["error"])

from .x_tweet.cache import CacheManager
from .x_tweet import compat as _compat
from .x_tweet.compat import AB_VERSION_STR, Comp, storage_data_dir
from .x_tweet.delivery import (
    plan_profile_messages,
    plan_search_messages,
    plan_thread_messages,
    plan_tweet_messages,
)
from .x_tweet.errors import ErrorKind, error_hint
from .x_tweet.media import MediaDownloader
from .x_tweet.models import TweetData
from .x_tweet.net import build_http_client, is_allowed_url
from .x_tweet.platforms.caps import event_platform_name, platform_caps
from .x_tweet.platforms.onebot import OneBotAdapter
from .x_tweet.render import Renderer
from .x_tweet.search import parse_instance_list
from .x_tweet.service import PluginService, help_text, tweet_to_tool_json
from .x_tweet.sources import SourceChain
from .x_tweet.translate import Translator
from .x_tweet.urls import (
    DEFAULT_USER_AGENT,
    PLUGIN_NAME,
    TRIGGER_RE,
    extract_profile_handles,
    extract_tco_urls,
    extract_tweet_ids,
    normalize_handle,
    normalize_translate_lang,
    truncate_text,
)

_NL = chr(10)
_DEADLINE: ContextVar[float] = ContextVar("x_tweet_deadline", default=0.0)
_BTN_TOGGLE_ID = "xt_toggle_lang"
_BTN_EXPAND_ID = "xt_expand_quote"


class XTweetPlugin(Star):
    """X / Twitter 推文解析插件 v2。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.context = context
        self.config = config or {}
        self._reload_settings(self.config)
        self._stopping = False
        self._bg_tasks: set[asyncio.Task] = set()
        self._inflight: set[asyncio.Task] = set()
        self._cooldown_map: dict[str, float] = {}
        self._session_lang_mem: dict[str, str] = {}
        self._session_disabled_mem: dict[str, bool] = {}
        self._session_tweets_mem: dict[str, TweetData] = {}
        self._cleanup_task: asyncio.Task | None = None
        self.parse_count = 0

        self.plugin_data_dir = storage_data_dir(PLUGIN_NAME)
        cache_raw = str(self.cfg.basic.cache_dir or "").strip()
        cache_dir = Path(cache_raw) if cache_raw else self.plugin_data_dir / "cache"
        self.cache = CacheManager(
            cache_dir, max_media_files=self.cfg.basic.cache_max_files, plugin_data_root=self.plugin_data_dir
        )
        self.client = build_http_client(self.cfg.proxy, timeout=float(self.cfg.network.request_timeout))
        self.chain = SourceChain(
            self.client,
            source_order=self.cfg.network.parse_source_order,
            timeout=float(self.cfg.network.request_timeout),
            total_timeout=float(self.cfg.network.total_timeout),
            user_agent=DEFAULT_USER_AGENT,
            enable_mirror_sources=self.cfg.network.enable_mirror_sources,
            mirror_fx_instances=parse_instance_list(
                self.cfg.network.mirror_fx_instances, lambda u: is_allowed_url(u, allow_any_host=True)
            ),
            not_found_fast_fail=self.cfg.network.not_found_fast_fail,
            abort_check=lambda: self._stopping,
        )
        self.downloader = self._build_downloader()
        self.translator = self._build_translator()
        self.renderer = self._build_renderer()
        self.onebot = OneBotAdapter(logging.getLogger("astrbot.plugin.astrbot_plugin_x_tweet"))
        self.svc = PluginService(self)
        self.help_image_path = Path(__file__).resolve().parent / "assets" / "search_help.png"

    # ---- 生命周期 ----
    def _reload_settings(self, config: Any) -> None:
        self.config = config or {}
        self.cfg = AppConfig.from_mapping(self.config)

    def _build_downloader(self) -> MediaDownloader:
        c, d, n = self.cfg, self.cfg.delivery, self.cfg.network
        return MediaDownloader(
            self.client,
            self.cache.cache_dir,
            max_image_size=d.max_image_size,
            max_video_size=d.max_video_size,
            timeout=float(n.request_timeout),
            download_timeout=float(d.download_timeout),
            yt_dlp_path=d.yt_dlp_path,
            cookie_file=d.cookie_file,
            proxy=n.proxy,
            cache_max_files=c.basic.cache_max_files,
            abort_check=lambda: self._stopping,
        )

    def _build_translator(self) -> Translator:
        t = self.cfg.translate
        return Translator(
            self.context,
            provider_id=t.translate_provider_id,
            timeout=float(t.translate_timeout),
            mode=t.translate_mode,
            allow_llm_fallback=t.translate_llm_fallback,
            retry_free=t.translate_retry,
            min_chars=t.translate_llm_min_chars,
        )

    def _build_renderer(self) -> Renderer:
        r = self.cfg.render
        return Renderer(
            render_backend=r.render_backend,
            output_dir=self.cache.cache_dir,
            http_client=self.client,
            t2i_endpoint=r.t2i_custom_endpoint,
            t2i_protocol=r.t2i_protocol,
            t2i_timeout=float(r.t2i_timeout),
            fallback_to_pillow=r.render_fallback_to_pillow,
            theme=r.card_theme,
            dark_start_hour=r.card_dark_start_hour,
            dark_end_hour=r.card_dark_end_hour,
            font_path=r.card_font_path,
            inline_media=r.card_inline_media,
            show_stats_footer=self.cfg.delivery.show_stats_footer,
        )

    async def initialize(self) -> None:
        self._stopping = False
        self._reload_settings(self.config)
        logger.info(
            "[x_tweet] v2 已加载（AstrBot %s，按钮能力=%s，渲染后端=%s）",
            AB_VERSION_STR,
            _compat.HAS_BUTTONS,
            self.cfg.render.render_backend,
        )
        if int(self.cfg.basic.cache_cleanup_interval or 0) > 0 and self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())
            self._bg_tasks.add(self._cleanup_task)

    async def terminate(self) -> None:
        """先停新请求 → 有界等待在途任务 → 终止子进程 → 最后关闭共享 HTTP 客户端。"""
        self._stopping = True
        for t in list(self._bg_tasks):
            t.cancel()
        inflight = [t for t in self._inflight if not t.done()]
        if inflight:
            _done, pending = await asyncio.wait(inflight, timeout=15.0)
            for t in pending:
                t.cancel()
        with contextlib.suppress(Exception):
            await self.downloader.terminate_children()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        if not getattr(self.client, "is_closed", False):
            with contextlib.suppress(Exception):
                await self.client.aclose()

    async def _cleanup_loop(self) -> None:
        try:
            while not self._stopping:
                await self.cache.cleanup_expired()
                await asyncio.sleep(max(1, int(self.cfg.basic.cache_cleanup_interval or 24)) * 3600)
        except asyncio.CancelledError:
            return

    # ---- 会话状态与通用辅助 ----
    async def get_session_lang_by_umo(self, umo: str) -> str:
        if umo in self._session_lang_mem:
            return self._session_lang_mem[umo]
        val = await self.cache.get_kv_safe(self, f"session_lang:{umo}", "")
        lang = normalize_translate_lang(str(val)) if val else self.cfg.translate_target_lang
        self._session_lang_mem[umo] = lang
        return lang

    async def resolve_tweet_cached(self, tweet_ref: str, lang: str, umo: str = "") -> TweetData:
        from .x_tweet.urls import normalize_tweet_ref

        tid = normalize_tweet_ref(tweet_ref) or ""
        if not tid:
            from .x_tweet.urls import normalize_tweet_ref as _ntr

            tid = _ntr(tweet_ref) or ""
        if not tid:
            d = TweetData(tweet_id="")
            d.set_error("未能识别出有效的 X 推文链接", kind=ErrorKind.INVALID_INPUT)
            return d
        cached = await self.cache.get_tweet(tid)
        if cached is not None and (self.cfg.translate_mode == "off" or cached.translated or not lang):
            self.cache.record_session_tweet(umo, tid)
            self._session_tweets_mem[umo] = cached
            return cached
        deadline = _DEADLINE.get() or (time.monotonic() + self.cfg.total_timeout)
        fx_lang = lang if self.cfg.translate_mode in ("auto", "fxtwitter") else ""
        data = await self.chain.fetch_status(tid, translate_lang=fx_lang, deadline=deadline)
        if data.ok:
            self.parse_count += 1
            self.cache.record_session_tweet(umo, tid)
            await self.translator.enrich_tweet(data, lang, chain=self.chain, umo=umo, deadline=deadline)
            await self.cache.put_tweet(data)
            self._session_tweets_mem[umo] = data
        return data

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    @contextlib.asynccontextmanager
    async def _tracked(self, budget: float | None = None):
        task = asyncio.current_task()
        if task is not None:
            self._inflight.add(task)
        tok = _DEADLINE.set(time.monotonic() + float(budget or self.cfg.total_timeout))
        try:
            yield
        finally:
            _DEADLINE.reset(tok)
            if task is not None:
                self._inflight.discard(task)

    # ---- 核心准备函数 ----
    async def _prepare_tweet_chains(self, event: AstrMessageEvent, tweet_ref: str) -> tuple[list[list[Any]], bool]:
        umo = event.unified_msg_origin or ""
        lang = await self.get_session_lang_by_umo(umo)
        data = await self.resolve_tweet_cached(tweet_ref, lang, umo)
        platform = event_platform_name(event)
        if not data.ok:
            msg = error_hint(data.kind, data.tweet_id)
            if self._is_admin(event) and data.error and data.kind not in (ErrorKind.NOT_FOUND, ErrorKind.PRIVATE):
                msg += _NL + "（详情：" + truncate_text(data.error, 120) + "）"
            return [[Comp.Plain(msg)]], False
        if self.svc.text_filter_reason(data.text, data.author_screen_name):
            return [[Comp.Plain("该推文命中黑名单，已跳过解析。" + _NL + data.url)]], False

        # 追溯引用/回复链
        max_depth = max(1, int(self.cfg.delivery.thread_chain_depth))
        chain_up, seen, cur = [data], {data.tweet_id}, data
        for _ in range(max_depth - 1):
            pid = cur.parent_tweet_id
            if not pid or pid in seen:
                break
            seen.add(pid)
            p = await self.resolve_tweet_cached(pid, lang, umo)
            if not p.ok:
                break
            chain_up.append(p)
            cur = p
        ladder: list[tuple[str, TweetData]] = []
        for idx, d in enumerate(reversed(chain_up)):
            tag = ("主贴" if idx == 0 else f"第 {idx + 1} 层") if len(chain_up) > 1 else d.author_screen_name
            ladder.append((tag, d))

        if len(ladder) > 1 and self.cfg.delivery.thread_split:
            td = self.cfg.thread_delivery
            cards = (
                await self.renderer.render_thread_async(ladder, text_content_mode=self.cfg.text_content_mode)
                if td == "card"
                else []
            )
            if td == "card" and not cards:
                td = "forward"
            if td == "bubble" and platform == "aiocqhttp" and self.cfg.delivery.onebot_enable_bubble:
                layers = [
                    (
                        [
                            s
                            for ch in plan_tweet_messages(
                                d, tweet_delivery="media", platform="aiocqhttp", cfg=self.cfg, attach_buttons=False
                            ).chains
                            for s in ch
                        ],
                        "",
                    )
                    for _, d in ladder
                ]
                ok_b, sent_cnt, _err = await self.onebot.send_bubble_thread(event, layers)
                if ok_b:
                    return [], True
                remain = ladder[sent_cnt:]
                return (
                    plan_thread_messages(remain, thread_delivery="forward", platform=platform, cfg=self.cfg).chains
                    if remain
                    else []
                ), (not remain)
            media_map = {}
            if self.cfg.delivery.thread_merge_media:
                for _, d in ladder:
                    media_map[d.tweet_id] = (await self._download_media_for(d))[0] if not d.skip_reason else []
            return plan_thread_messages(
                ladder, thread_delivery=td, platform=platform, cfg=self.cfg, card_paths=cards, media_paths=media_map
            ).chains, False

        cards = (
            await self.renderer.render_tweet_async(data, text_content_mode=self.cfg.text_content_mode)
            if self.cfg.tweet_delivery == "card"
            else []
        )
        imgs, vids = await self._download_media_for(data)
        return plan_tweet_messages(
            data,
            tweet_delivery=self.cfg.tweet_delivery,
            platform=platform,
            cfg=self.cfg,
            card_paths=cards,
            image_paths=imgs,
            video_paths=vids,
            ab_version=AB_VERSION_STR,
        ).chains, False

    async def _download_media_for(self, data: TweetData) -> tuple[list[Path], list[Path]]:
        if not data.ok or data.skip_reason:
            return [], []
        imgs: list[Path] = []
        vids: list[Path] = []
        if self.cfg.delivery.send_images and data.images:
            rs = await asyncio.gather(
                *(
                    self.downloader.download_image(data.tweet_id, u, self.cfg.image_size)
                    for u in data.images[: self.cfg.max_images]
                ),
                return_exceptions=True,
            )
            imgs = [r for r in rs if isinstance(r, Path)]
        if self.cfg.delivery.send_videos and data.videos:
            v = await self.downloader.download_video(data.tweet_id, data.videos[0])
            if v:
                vids.append(v)
        return imgs, vids

    async def _profile_chains(self, handle: str) -> list[list[Any]]:
        prof, recent = await self.svc.profile_with_recent(handle)
        if not prof.ok:
            return [[Comp.Plain(f"没能解析主页 @{handle}：{truncate_text(prof.error, 120)}")]]
        cards = (
            await self.renderer.render_profile_async(
                prof,
                recent,
                text_content_mode=self.cfg.text_content_mode,
                post_count=int(self.cfg.search.profile_post_count),
            )
            if self.cfg.search.profile_delivery == "card"
            else []
        )
        av = (
            await self.downloader.download_image("avatar", prof.avatar, "medium")
            if (prof.avatar and not cards)
            else None
        )
        return plan_profile_messages(
            prof,
            recent,
            profile_delivery=self.cfg.search.profile_delivery,
            platform="",
            cfg=self.cfg,
            card_paths=cards,
            avatar_path=av,
        ).chains

    # ---- 框架 Handler ----
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.regex(TRIGGER_RE)
    async def on_group_message(self, event: AstrMessageEvent):
        """自动解析群聊与私聊中的 X/Twitter 链接与主页链接。"""
        umo = event.unified_msg_origin or ""
        if self._stopping or not self.cfg.enabled:
            return
        is_disabled = self._session_disabled_mem.get(umo)
        if is_disabled is None:
            saved = await self.cache.get_kv_safe(self, f"session_disabled:{umo}", False)
            is_disabled = bool(saved) or (umo in set(self.cfg.basic.disabled_sessions or []))
            self._session_disabled_mem[umo] = is_disabled
        if is_disabled:
            return
        msg = (event.get_message_str() or "").strip()
        if not extract_tweet_ids(msg) and extract_tco_urls(msg):
            for u in extract_tco_urls(msg)[:2]:
                exp = await self.chain.expand_tco(u)
                if extract_tweet_ids(exp):
                    msg += " " + exp
                    break
        tids = extract_tweet_ids(msg)[:2]
        handles = extract_profile_handles(msg)[:1] if self.cfg.search.profile_enabled else []
        if not tids and not handles:
            return
        cd, now = max(0, int(self.cfg.cooldown_seconds)), time.time()
        fresh = [t for t in tids if cd == 0 or (now - self._cooldown_map.get(umo + ":" + t, 0)) >= cd]
        for t in fresh:
            self._cooldown_map[umo + ":" + t] = now

        chains: list[list[Any]] = []
        async with self._tracked():
            for h in handles:
                chains.extend(await self._profile_chains(h))
            for tid in fresh:
                chs, stop_now = await self._prepare_tweet_chains(event, tid)
                if stop_now:
                    event.stop_event()
                    continue
                chains.extend(chs)
        chains = [c for c in chains if c]
        if not chains:
            return
        if len(chains) > 4:
            chains = [*chains[:3], [s for sub in chains[3:] for s in sub]]
        for ch in chains[:-1]:
            with contextlib.suppress(Exception):
                await event.send(MessageChain(ch))
        yield event.chain_result(chains[-1])
        event.stop_event()
        # 贴表情在 stop_event 前异步发送（不阻塞结果返回）
        if self.cfg.basic.emoji_reply:
            await self._safe_react(event)

    async def _safe_react(self, event: AstrMessageEvent) -> None:
        try:
            if platform_caps(event_platform_name(event)).supports_emoji_like:
                await self.onebot.react_emoji(event, self.cfg.basic.emoji_id)
        except Exception:
            pass

    @filter.command("xt")
    async def xt_command(self, event: AstrMessageEvent):
        """/xt 子命令：状态 / 翻译 / 主页 / 搜索 / 帮助 / 关闭 / 开启 / 清理 / 渲染自检。"""
        raw = (event.get_message_str() or "").strip()
        parts = raw.split()
        body = raw[len(parts[0]) :].strip() if parts and parts[0].lstrip("/").lower() == "xt" else raw
        sp = body.split(maxsplit=1)
        sub = (sp[0] if sp and sp[0] else "帮助").strip().lower()
        arg = sp[1].strip() if len(sp) > 1 else ""
        umo = event.unified_msg_origin or ""

        async with self._tracked():
            if sub in ("帮助", "help", "h"):
                parts_c: list[Any] = [Comp.Plain(help_text())]
                if self.help_image_path.exists():
                    parts_c.append(Comp.Image.fromFileSystem(path=str(self.help_image_path)))
                yield MessageEventResult(chain=parts_c)
            elif sub == "状态":
                yield event.plain_result(self.svc.status_text())
            elif sub == "翻译":
                if arg in ("", "默认", "default", "reset"):
                    self._session_lang_mem.pop(umo, None)
                    await self.cache.put_kv_safe(self, f"session_lang:{umo}", "")
                    yield event.plain_result(f"本会话翻译目标语言已恢复默认：{self.cfg.translate_target_lang}")
                else:
                    lang = normalize_translate_lang(arg)
                    self._session_lang_mem[umo] = lang
                    await self.cache.put_kv_safe(self, f"session_lang:{umo}", lang)
                    yield event.plain_result(f"本会话翻译目标语言已切换为：{lang}")
            elif sub == "主页":
                handle = normalize_handle(arg)
                if not handle:
                    yield event.plain_result("用法：/xt 主页 <账号>")
                else:
                    chs = await self._profile_chains(handle)
                    for ch in chs[:-1]:
                        with contextlib.suppress(Exception):
                            await event.send(MessageChain(ch))
                    yield event.chain_result(chs[-1] if chs else [Comp.Plain("解析失败")])
            elif sub == "搜索":
                async for item in self._cmd_search(event, arg):
                    yield item
            elif sub in ("关闭", "开启") and self._is_admin(event):
                flag = sub == "关闭"
                self._session_disabled_mem[umo] = flag
                await self.cache.put_kv_safe(self, f"session_disabled:{umo}", flag)
                yield event.plain_result(("已关闭" if flag else "已恢复") + "当前会话的自动解析。")
            elif sub == "清理" and self._is_admin(event):
                if arg != "确认":
                    pv = await self.cache.cleanup_expired(max_age_seconds=0, dry_run=True)
                    yield event.plain_result(
                        f"预计可清理 {pv['deleted_files']} 个文件（约 {pv['freed_bytes'] // 1024} KB）。确认请发：/xt 清理 确认"
                    )
                else:
                    rs = await self.cache.cleanup_expired(max_age_seconds=0, dry_run=False)
                    self.cache.clear_memory()
                    yield event.plain_result(
                        f"清理完成：删除 {rs['deleted_files']} 个文件，释放 {rs['freed_bytes'] // 1024} KB。"
                    )
            elif sub == "渲染自检" and self._is_admin(event):
                pr = await self.renderer.probe_t2i()
                yield event.plain_result(pr.summary(self.cfg.render.t2i_custom_endpoint))
            elif sub in ("关闭", "开启", "清理", "渲染自检"):
                yield event.plain_result("仅管理员可执行该操作。")
            else:
                yield event.plain_result("未识别的子命令，发送 /xt 帮助 查看用法。")

    async def _cmd_search(self, event: AstrMessageEvent, arg: str):
        if not self.cfg.search.search_enabled:
            yield event.plain_result("X 搜索功能未开启。")
            return
        if not arg.strip():
            yield MessageEventResult(chain=[Comp.Plain(help_text())])
            return
        results, err, targets, kw_text = await self.svc.run_search_query(arg)
        if not results:
            yield event.plain_result("未检索到符合条件的近期推文。" + (f"（{truncate_text(err, 100)}）" if err else ""))
            return
        for d, _ in results:
            self.cache.record_session_tweet(event.unified_msg_origin, d.tweet_id)
            self._session_tweets_mem[event.unified_msg_origin] = d
        sd = self.cfg.search.search_delivery
        cards = (
            await self.renderer.render_search_async(
                results, keyword=arg.strip(), accounts=targets, text_content_mode=self.cfg.text_content_mode
            )
            if sd == "image"
            else []
        )
        plan = plan_search_messages(
            results,
            search_delivery=sd if cards or sd != "image" else "forward",
            platform=event_platform_name(event),
            cfg=self.cfg,
            keyword=kw_text,
            accounts=targets,
            card_paths=cards,
        )
        for ch in plan.chains[:-1]:
            with contextlib.suppress(Exception):
                await event.send(MessageChain(ch))
        if plan.chains:
            yield event.chain_result(plan.chains[-1])

    @filter.llm_tool(name="parse_x_tweet")
    async def parse_x_tweet(self, event: AstrMessageEvent, tweet_url: str = "") -> str:
        """解析 X（Twitter）推文或主页，返回结构化 JSON（作者、正文、译文、媒体、互动数据、引用关系）。

        当用户发来 x.com / twitter.com 链接并要求总结、翻译或解释，或询问某 X 账号资料时调用。
        留空 tweet_url 时使用当前会话最近解析过的推文。

        Args:
            tweet_url(string): 推文链接、主页链接、@账号或推文 ID；留空用最近解析的推文
        """
        async with self._tracked():
            try:
                payload = await self.svc.tool_parse_tweet(tweet_url, event.unified_msg_origin or "")
                return json.dumps(payload, ensure_ascii=False)
            except Exception as exc:
                return json.dumps({"success": False, "error": "工具异常：" + type(exc).__name__}, ensure_ascii=False)

    @filter.llm_tool(name="search_x_posts")
    async def search_x_posts_tool(
        self, event: AstrMessageEvent, keyword: str = "", accounts: str = "", limit: int = 0
    ) -> str:
        """检索 X 上指定关键词或账号的近期推文，返回结构化 JSON。受接口限制采用「账号时间线+关键词过滤」，请传核心实体词而非长句，支持 from:账号 / -排除词 / min_faves:N。

        Args:
            keyword(string): 核心实体或关键词（如 OpenAI），支持搜索语法
            accounts(string): 指定检索账号（逗号分隔），留空用插件配置或自动匹配
            limit(int): 最多返回条数，0 用默认值
        """
        async with self._tracked():
            if not self.cfg.search.search_enabled:
                return json.dumps({"success": False, "error": "搜索功能未开启"}, ensure_ascii=False)
            from .x_tweet.search import parse_account_list

            max_n = max(1, min(int(limit or self.cfg.search.search_count), int(self.cfg.search.search_count)))
            q_res = (
                await self.svc.run_search_query(keyword or "")
                if not accounts
                else (
                    await self.svc.do_search([keyword or ""], parse_account_list(accounts), [], 0, max_n)
                    + (keyword or "",)
                )
            )
            res, err, targets, kw_text = q_res
            payload: dict[str, Any] = {
                "success": bool(res),
                "keyword": kw_text,
                "queried_accounts": targets,
                "count": len(res),
                "results": [tweet_to_tool_json(d, hit=h) for d, h in res],
            }
            if err:
                payload["warning"] = err[:200]
            return json.dumps(payload, ensure_ascii=False)

    async def _on_xt_button(self, event: AstrMessageEvent):
        """处理消息按钮点击（仅 4.29+ 挂载，且只响应本插件按钮）。"""
        if self._stopping:
            return
        interaction = event.get_button_interaction() if hasattr(event, "get_button_interaction") else None
        action_id = str(getattr(interaction, "action_id", "") or "")
        data = getattr(interaction, "data", None)
        if not isinstance(data, dict):
            data = {}
        if not (data.get("v") == 1 or action_id in (_BTN_TOGGLE_ID, _BTN_EXPAND_ID)):
            return
        platform = event_platform_name(event)
        if not platform_caps(platform, AB_VERSION_STR).supports_callback_buttons:
            return
        op = str(data.get("op") or ("toggle" if action_id == _BTN_TOGGLE_ID else ""))
        tid = str(data.get("tid") or "")
        if not tid:
            return
        umo = event.unified_msg_origin or ""
        async with self._tracked(45):
            d = await self.cache.get_tweet(tid) or await self.resolve_tweet_cached(tid, "zh-cn", umo)
            if not d.ok:
                yield event.plain_result("推文内容暂时无法获取，请稍后重试。")
                return
            if op == "toggle":
                yield event.plain_result("【原文】" + _NL + truncate_text(d.text, 2500))
            elif op == "expand":
                qid = d.quote_id or d.reply_to_id
                if not qid:
                    yield event.plain_result("这条推文没有可展开的引用或回复主贴。")
                    return
                q = await self.resolve_tweet_cached(qid, await self.get_session_lang_by_umo(umo), umo)
                imgs, vids = await self._download_media_for(q)
                plan = plan_tweet_messages(
                    q,
                    tweet_delivery="media",
                    platform=platform,
                    cfg=self.cfg,
                    image_paths=imgs,
                    video_paths=vids,
                    ab_version=AB_VERSION_STR,
                )
                for ch in plan.chains[:-1]:
                    with contextlib.suppress(Exception):
                        await event.send(MessageChain(ch))
                if plan.chains:
                    yield event.chain_result(plan.chains[-1])


if _compat.HAS_BUTTONS:
    XTweetPlugin._on_xt_button = filter.button_action(action_id=None)(XTweetPlugin._on_xt_button)

__all__ = ["XTweetPlugin"]
