# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""业务编排服务层：搜索执行、主页聚合、工具结果序列化与状态文本（被 main.py 薄入口调用）。"""

from __future__ import annotations

import asyncio
from typing import Any

from .models import ProfileData, TweetData
from .net import redact_proxy
from .search import parse_account_list, parse_keyword_list, parse_search_query, status_passes_filters
from .sources.base import fill_from_fx_tweet
from .urls import (
    build_tweet_url,
    normalize_handle,
    normalize_tweet_ref,
    status_is_repost,
    truncate_text,
    extract_tweet_ids,
)

_NL = chr(10)


class PluginService:
    """持有插件核心服务引用，集中实现搜索 / 主页 / 工具输出。"""

    def __init__(self, owner: Any) -> None:
        self.o = owner

    def _now(self) -> float:
        return self.o._now()

    def text_filter_reason(self, text: str, screen_name: str) -> str:
        from .search import match_keywords

        bcfg = self.o.cfg.basic
        sn = (screen_name or "").lstrip("@").lower()
        for b in bcfg.blocked_authors or []:
            if str(b).strip().lstrip("@").lower() == sn and sn:
                return f"作者 @{sn} 在黑名单中"
        hit = match_keywords(text or "", parse_keyword_list(bcfg.blocked_keywords))
        return f"正文命中关键词「{hit}」" if hit else ""

    async def do_search(
        self,
        keywords: list[str],
        explicit_accounts: list[str],
        excludes: list[str],
        min_likes: int,
        max_results: int,
    ) -> tuple[list[tuple[TweetData, str]], str, list[str]]:
        o = self.o
        cfg_s = o.cfg.search
        required = [k.lower() for k in keywords if k.strip()] or parse_keyword_list(cfg_s.search_required_keywords)
        blocked = parse_keyword_list(o.cfg.basic.blocked_keywords)
        targets = list(explicit_accounts or parse_account_list(cfg_s.search_accounts))
        limit_accounts = max(1, int(cfg_s.search_account_limit or 5))
        targets = targets[:limit_accounts]
        if not targets and required:
            q = " ".join(required)
            cached = o.cache.get_typeahead(q)
            if cached is not None:
                handles = cached[0][:limit_accounts]
            else:
                handles, _err_o = await o.chain.fx.fetch_typeahead(
                    q, limit_accounts, timeout=float(o.cfg.network.request_timeout)
                )
                o.cache.put_typeahead(q, handles, "")
            if handles:
                targets = handles
            else:
                return [], "未配置搜索账号，按关键词自动匹配账号也失败。", targets
        if not targets:
            return [], "未配置搜索账号列表，且没有可用于自动匹配的关键词。", []

        since = int(self._now()) - int(cfg_s.search_max_age_hours) * 3600 if cfg_s.search_max_age_hours else None
        include_replies = bool(cfg_s.search_with_replies)
        sem = asyncio.Semaphore(limit_accounts)

        async def _one(h: str):
            async with sem:
                return h, await o.chain.fetch_timeline(
                    h, with_replies=include_replies, since=since, count=max(15, max_results * 4)
                )

        fetched = await asyncio.gather(*(_one(h) for h in targets))
        collected: list[tuple[TweetData, str]] = []
        seen: set[str] = set()
        errs: list[str] = []
        for handle, (statuses, err_obj) in fetched:
            if err_obj is not None and not statuses:
                errs.append(f"@{handle}: {str(err_obj)[:80]}")
                continue
            for st in statuses:
                tid = str(st.get("id") or "")
                if not tid or tid in seen or status_is_repost(st, handle):
                    continue
                txt = st.get("text") or ""
                if not include_replies and txt.lstrip().startswith("@"):
                    continue
                passed, hit = status_passes_filters(st, required, blocked, excludes, max(0, int(min_likes or 0)))
                if not passed:
                    continue
                data = TweetData(tweet_id=tid)
                fill_from_fx_tweet(data, st, source="fxtwitter")
                if not data.author_screen_name:
                    data.author_screen_name = handle
                if not data.url:
                    data.url = build_tweet_url(data.author_screen_name, tid)
                if not data.text or self.text_filter_reason("", handle):
                    continue
                seen.add(tid)
                collected.append((data, hit))
        collected.sort(key=lambda x: x[0].created_timestamp or 0, reverse=True)
        top = collected[:max_results]
        if cfg_s.search_translate and top:
            lang = o.cfg.translate_target_lang
            sem_tr = asyncio.Semaphore(max(1, int(cfg_s.search_translate_concurrency or 3)))

            async def _tr(d: TweetData):
                async with sem_tr:
                    await o.translator.enrich_tweet(d, lang, chain=o.chain)

            await asyncio.gather(*(_tr(d) for d, _ in top))
        return top, "；".join(errs[:3]), targets

    async def run_search_query(
        self, raw: str, max_results: int | None = None
    ) -> tuple[list[tuple[TweetData, str]], str, list[str], str]:
        q_acc, q_kw, q_ex, q_min = parse_search_query(raw or "")
        limit_n = max(1, min(5, int(max_results or self.o.cfg.search.search_count)))
        res, err, targets = await self.do_search(q_kw, q_acc, q_ex, q_min, limit_n)
        return res, err, targets, " ".join(q_kw) or (raw or "").strip()

    async def profile_with_recent(self, handle: str, count: int | None = None) -> tuple[ProfileData, list[TweetData]]:
        o = self.o
        n = int(o.cfg.search.profile_post_count if count is None else count)
        prof = await o.cache.get_profile(handle)
        if prof is None:
            prof = await o.chain.fetch_profile(handle)
            if prof.ok:
                await o.cache.put_profile(prof)
        recent: list[TweetData] = []
        if prof.ok and n > 0 and o.cfg.search.profile_enabled:
            statuses, _err = await o.chain.fetch_timeline(handle, with_replies=False, count=max(12, n * 4))
            collected_all: list[TweetData] = []
            for st in statuses:
                if not isinstance(st, dict):
                    continue
                if status_is_repost(st, handle):
                    continue
                d = TweetData(tweet_id=str(st.get("id") or ""))
                fill_from_fx_tweet(d, st, source="fxtwitter")
                # 显式置顶字段（部分镜像/接口提供）
                d.is_pinned = bool(st.get("pinned") or st.get("is_pinned"))
                if d.ok and d.text:
                    collected_all.append(d)
            # 兜底判断置顶：首条非转帖的时间戳明显早于后续最新推文（>48h），说明是人为置顶上去的
            if collected_all and not any(d.is_pinned for d in collected_all[:3]):
                ts_list = [d.created_timestamp for d in collected_all[:8] if d.created_timestamp]
                if len(ts_list) >= 2 and collected_all[0].created_timestamp:
                    max_other_ts = max(ts_list[1:]) if len(ts_list) > 1 else ts_list[0]
                    if max_other_ts - collected_all[0].created_timestamp > 48 * 3600:
                        collected_all[0].is_pinned = True
            # 置顶帖放最前展示（若识别到），其余保持时间倒序
            pinned_list = [d for d in collected_all if d.is_pinned][:1]
            normal_list = [d for d in collected_all if not d.is_pinned]
            recent = (pinned_list + normal_list)[:n]
        return prof, recent

    async def tool_parse_tweet(self, raw_url: str, umo: str) -> dict[str, Any]:
        o = self.o
        raw = (raw_url or "").strip()
        lang = await o.get_session_lang_by_umo(umo)
        handle = normalize_handle(raw) if raw and not normalize_tweet_ref(raw) else ""
        if handle and not extract_tweet_ids(raw):
            prof_t = await self.profile_with_recent(handle, count=3)
            return profile_to_tool_json(prof_t)
        if not raw:
            tid = o.cache.last_tweet_for(umo) or (
                o._session_tweets_mem.get(umo).tweet_id if o._session_tweets_mem.get(umo) else ""
            )
        else:
            tid = normalize_tweet_ref(raw) or ""
        if not tid:
            return {"success": False, "error": "未提供有效推文链接，且本会话没有最近解析过的推文。"}
        data = await o.resolve_tweet_cached(tid, lang, umo)
        if not data.ok:
            from .errors import error_hint

            return {
                "success": False,
                "tweet_id": tid,
                "error": data.error or "解析失败",
                "hint": error_hint(data.kind),
                "note": "请如实告知用户无法读取该推文，不要编造内容。",
            }
        return tweet_to_tool_json(data)

    def status_text(self) -> str:
        o = self.o
        st = o.cache.cache_stats()
        proxy_desc = redact_proxy(o.cfg.proxy) if o.cfg.proxy else "未配置（跟随环境变量）"
        enabled_txt = "开" if o.cfg.enabled else "关"
        from .compat import AB_VERSION_STR

        lines = [
            f"X/Twitter 解析插件 v2（AstrBot {AB_VERSION_STR}）",
            f"自动解析：{enabled_txt}，冷却 {o.cfg.cooldown_seconds}s，总时限 {o.cfg.total_timeout}s",
            f"推文交付：{o.cfg.tweet_delivery}（渲染后端 {o.cfg.render.render_backend}）",
            f"翻译：{o.cfg.translate_mode} -> {o.cfg.translate_target_lang}（正文：{o.cfg.text_content_mode}）",
            f"代理：{proxy_desc}",
            f"累计成功解析：{o.parse_count} 次",
            f"缓存：媒体 {st.get('media_files', 0)} 个 / 数据 {st.get('data_files', 0)} 个 / 共 {st.get('total_mb', 0)} MB",
            "解析源状态：",
        ]
        for r in o.chain.status_report():
            lines.append(f"  - {r['key']}: {r['state']}（成功 {r['success']} / 失败 {r['fail']}）")
        return _NL.join(lines)


def help_text() -> str:
    return _NL.join(
        [
            "X/Twitter 插件指令：",
            "/xt 状态 —— 运行状态与解析源健康",
            "/xt 搜索 <关键词> —— 支持 from:账号、-排除词、min_faves:点赞数",
            "/xt 主页 <账号> —— 查看个人主页卡片",
            "/xt 翻译 <语言> —— 当前会话翻译语言（如 ja / zh-cn / en）",
            "/xt 关闭 / 开启 —— 当前会话开关自动解析（管理员）",
            "/xt 清理 [确认] —— 预览并清理缓存（管理员）",
            "/xt 渲染自检 —— 检测自定义 t2i 服务（管理员）",
        ]
    )


def tweet_to_tool_json(d: TweetData, hit: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {
        "success": d.ok,
        "tweet_id": d.tweet_id,
        "url": d.url or build_tweet_url(None, d.tweet_id),
        "author": {"name": d.author_name, "handle": d.author_screen_name, "verified": d.author_verified},
        "text": truncate_text(d.text, 4000),
        "created_timestamp": d.created_timestamp,
        "metrics": {"replies": d.replies, "reposts": d.retweets, "likes": d.likes, "views": d.views},
        "media": [{"type": "image", "url": u} for u in d.images] + [{"type": "video", "url": u} for u in d.videos],
        "source": d.source,
    }
    if d.translation_text:
        out["translation"] = truncate_text(d.translation_text, 4000)
    if d.quote_id or d.quote_text:
        out["quoted"] = {"id": d.quote_id, "url": d.quote_url, "preview": d.quote_text[:500]}
    if d.text_truncated:
        out["text_truncated"] = True
    if hit:
        out["matched_keyword"] = hit
    return out


def profile_to_tool_json(prof_tuple: tuple[ProfileData, list[TweetData]]) -> dict[str, Any]:
    p, recent = prof_tuple
    if not p.ok:
        return {"success": False, "handle": p.handle, "error": p.error or "主页解析失败"}
    return {
        "success": True,
        "handle": p.handle,
        "name": p.name,
        "description": p.description,
        "url": p.url or f"https://x.com/{p.handle}",
        "location": p.location,
        "website": p.website,
        "followers": p.followers,
        "following": p.following,
        "verified": p.verified,
        "recent_tweets": [tweet_to_tool_json(d) for d in recent],
    }


__all__ = ["PluginService", "help_text", "tweet_to_tool_json", "profile_to_tool_json"]
