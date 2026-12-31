# -*- coding: utf-8 -*-
"""统一平台投递规划层（纯函数组装 MessageChain 组件列表，不直接发网络）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .config import AppConfig
from .models import ProfileData, TweetData
from .platforms.caps import platform_caps
from .urls import build_tweet_url, format_count, format_join_date, normalize_translate_lang, truncate_text

NL = chr(10)
ZWSP = chr(0x200B)
TRANS_UNAVAILABLE_HINT = "翻译不可用，以下为原文"


def _comp() -> Any:
    from .compat import Comp

    return Comp


@dataclass
class DeliveryPlan:
    chains: list[list[Any]] = field(default_factory=list)
    extra_text_hint: str = ""


def text_body_for(data: TweetData, text_mode: str) -> str:
    orig = (data.text or "").strip()
    trans = (data.translation_text or "").strip()
    if text_mode == "original":
        return orig
    if text_mode == "translation":
        return trans or orig
    if trans and trans != orig:
        return (orig + NL + NL + trans) if orig else trans
    return orig


def has_callback_button_support(platform: str, ab_version: str) -> bool:
    return platform_caps(platform, ab_version).supports_callback_buttons


def build_action_row(
    *, tid: str, url: str, platform: str, cfg: AppConfig, supports_cb: bool, ab_version: str = "4.29.4"
) -> Optional[Any]:
    """按平台构造按钮行：aiocqhttp 只放 URL 跳转按钮，绝不含回调按钮。"""
    C = _comp()
    if C is None or not hasattr(C, "Button") or not hasattr(C, "ActionRow"):
        return None
    buttons: list[Any] = []
    if url and platform_caps(platform, ab_version).supports_url_buttons:
        buttons.append(C.Button(id="xt_view_origin", label="查看原推", action=C.Button.UrlAction(type="url", url=url)))
    if supports_cb and tid:
        buttons.append(
            C.Button(
                id="xt_toggle_lang",
                label="原文 / 译文",
                action=C.Button.CallbackAction(type="callback", data={"v": 1, "op": "toggle", "tid": tid}),
                style=C.Button.Style.PRIMARY,
            )
        )
        buttons.append(
            C.Button(
                id="xt_expand_quote",
                label="展开引用",
                action=C.Button.CallbackAction(type="callback", data={"v": 1, "op": "expand", "tid": tid}),
            )
        )
    if not buttons:
        return None
    fallback_parts = ([f"原推：{url}"] if url else []) + ["如需查看原文或切换语言，请回复：原文"]
    return C.ActionRow(buttons=buttons, fallback_text=NL.join(fallback_parts), action_timeout=300.0)


def _plain(C: Any, s: str) -> Any:
    return C.Plain(ZWSP + s + ZWSP if s else "")


def _image_local(C: Any, p: Path | str) -> Any:
    return C.Image.fromFileSystem(path=str(p))


def _video_local(C: Any, p: Path | str) -> Any:
    return C.Video.fromFileSystem(path=str(p))


def build_tweet_caption(
    data: TweetData, cfg: AppConfig, *, text_mode: str | None = None, include_quote_text: bool = True
) -> str:
    mode = text_mode or cfg.text_content_mode
    link = data.url or build_tweet_url(data.author_screen_name or None, data.tweet_id)
    if data.skip_reason:
        return "已跳过解析：" + data.skip_reason + NL + link
    lines: list[str] = []
    if data.author_name or data.author_screen_name:
        handle = f" @{data.author_screen_name}" if data.author_screen_name else ""
        v = " [认证]" if data.author_verified else ""
        lines.append(f"{data.author_name or data.author_screen_name}{handle}{v}")
    body = text_body_for(data, mode)
    if mode == "translation" and not data.translation_text:
        src_main = (data.lang or "").split("-")[0]
        tgt_main = normalize_translate_lang(cfg.translate_target_lang).split("-")[0]
        if src_main != tgt_main:
            lines.append(TRANS_UNAVAILABLE_HINT)
    if body:
        lines.append(truncate_text(body, 2500))
    elif not data.media_urls:
        lines.append("（推文无文本内容）")
    if include_quote_text:
        if data.quote_text or data.quote_id:
            qtxt = (data.quote_text or f"ID {data.quote_id}").replace(NL, " ")[:260]
            lines.append("引用：" + qtxt)
        if data.reply_to_id and not data.quote_id:
            lines.append(
                f"回复 @{data.reply_to_author or '用户'}：{data.reply_to_url or build_tweet_url(None, data.reply_to_id)}"
            )
    if data.images or data.videos:
        parts = []
        if data.images:
            parts.append(f"{len(data.images)} 张图片")
        if data.videos:
            parts.append(f"{len(data.videos)} 个视频")
        lines.append("媒体：" + "、".join(parts))
    lines.append(link)
    if cfg.delivery.show_stats_footer:
        lines.append(
            f"回复 {format_count(data.replies or 0)} · 转发 {format_count(data.retweets or 0)} · 点赞 {format_count(data.likes or 0)} · 浏览 {format_count(data.views or 0)}"
        )
    return NL.join(lines)


def _media_chain_for_tweet(
    data: TweetData, cfg: AppConfig, image_paths: list[Path], video_paths: list[Path]
) -> list[Any]:
    C = _comp()
    segs: list[Any] = []
    if cfg.delivery.send_images:
        for ip in image_paths[: cfg.max_images]:
            segs.append(_image_local(C, ip))
    if cfg.delivery.send_videos:
        for vp in video_paths[:2]:
            segs.append(_video_local(C, vp))
    return segs


def _build_nodes_for_layers(C: Any, items: list[tuple[str, list[Any]]]) -> Any:
    nodes = []
    for uname, content in items:
        nodes.append(C.Node(uin=2854196310, name=(uname[:30] or "X/Twitter"), content=content))
    return C.Nodes(nodes)


def plan_tweet_messages(
    data: TweetData,
    *,
    tweet_delivery: str,
    platform: str,
    cfg: AppConfig,
    card_paths: list[Path] | None = None,
    image_paths: list[Path] | None = None,
    video_paths: list[Path] | None = None,
    block_sensitive: bool = True,
    text_mode: str | None = None,
    ab_version: str = "4.29.4",
    attach_buttons: bool = True,
) -> DeliveryPlan:
    C = _comp()
    card_paths = card_paths or []
    image_paths = image_paths or []
    video_paths = video_paths or []
    mode = text_mode or cfg.text_content_mode
    link = data.url or build_tweet_url(data.author_screen_name or None, data.tweet_id)

    if data.skip_reason or (block_sensitive and data.possibly_sensitive and cfg.basic.block_sensitive):
        msg = (
            ("🚫 跳过解析：" + data.skip_reason)
            if data.skip_reason
            else "⚠️ 上游标记该内容可能为敏感内容，已按配置跳过解析。"
        )
        return DeliveryPlan(chains=[[_plain(C, msg + NL + link)]])

    supports_cb = has_callback_button_support(platform, ab_version)
    btn_row = (
        build_action_row(
            tid=data.tweet_id, url=link, platform=platform, cfg=cfg, supports_cb=supports_cb, ab_version=ab_version
        )
        if (attach_buttons and not data.skip_reason)
        else None
    )

    def _attach(ch: list[Any]) -> list[Any]:
        return [*ch, btn_row] if btn_row is not None else ch

    chains: list[list[Any]] = []
    inline_in_card = bool(getattr(cfg.render, "card_inline_media", True))
    media_segs = (
        []
        if (tweet_delivery == "card" and inline_in_card)
        else _media_chain_for_tweet(data, cfg, image_paths, video_paths)
    )
    if tweet_delivery == "card" and card_paths:
        # 卡片本身已 1:1 包含详情页（X Logo、正文、媒体、互动数据），不再额外发一条纯文本链接刷屏
        for idx, cp in enumerate(card_paths):
            ch: list[Any] = [_image_local(C, cp)]
            if idx == len(card_paths) - 1 and btn_row is not None:
                ch.append(btn_row)
            chains.append(ch)
        if media_segs:
            chains.append(media_segs)
        if btn_row is None and chains:
            chains[-1].append(_plain(C, "原推：" + link))
    elif tweet_delivery == "text":
        chains.append(_attach([_plain(C, build_tweet_caption(data, cfg, text_mode=mode))]))
    else:
        chains.append(_attach([_plain(C, build_tweet_caption(data, cfg, text_mode=mode)), *media_segs]))

    sent_v = len(data.videos) if inline_in_card else (len(video_paths) if cfg.delivery.send_videos else 0)
    if data.videos and sent_v < len(data.videos):
        vlinks = NL.join("视频直链：" + v for v in data.videos[sent_v:][:2])
        chains.append([_plain(C, vlinks)])
    return DeliveryPlan(chains=[c for c in chains if c])


def plan_thread_messages(
    ladder: list[tuple[str, TweetData]],
    *,
    thread_delivery: str,
    platform: str,
    cfg: AppConfig,
    card_paths: list[Path] | None = None,
    media_paths: dict[str, list[Path]] | None = None,
    video_links_ok: bool = True,
    ab_version: str = "4.29.4",
) -> DeliveryPlan:
    C = _comp()
    card_paths = card_paths or []
    media_paths = media_paths or {}
    caps = platform_caps(platform, ab_version)
    mode = cfg.text_content_mode
    ladder = [(t, d) for t, d in ladder if d is not None]
    if not ladder:
        return DeliveryPlan()
    visible = [(t, d) for t, d in ladder if not d.skip_reason]
    chains: list[list[Any]] = []

    if thread_delivery == "card" and card_paths:
        for i, cp in enumerate(card_paths):
            ch = [_image_local(C, cp)]
            if i == 0:
                turl = ladder[-1][1].url or build_tweet_url(None, ladder[-1][1].tweet_id)
                row = build_action_row(
                    tid=ladder[-1][1].tweet_id,
                    url=turl,
                    platform=platform,
                    cfg=cfg,
                    supports_cb=caps.supports_callback_buttons,
                    ab_version=ab_version,
                )
                if row is not None:
                    ch.append(row)
            chains.append(ch)
        inline_in_thread = bool(getattr(cfg.render, "card_inline_media", True))
        for _tag, d in [] if inline_in_thread else visible:
            msegs = _media_chain_for_tweet(d, cfg, media_paths.get(d.tweet_id, []), [])
            if msegs and cfg.delivery.thread_merge_media:
                chains.append(msegs)
        vlinks = [f"视频 {d.author_screen_name or d.tweet_id}：" + v for _, d in visible for v in d.videos[:1]]
        if vlinks and cfg.delivery.send_videos and not inline_in_thread:
            chains.append([_plain(C, NL.join(vlinks[:8]))])
        return DeliveryPlan(chains=[c for c in chains if c])

    layer_blocks: list[tuple[str, list[Any], list[Any], TweetData]] = []
    for idx, (tag, d) in enumerate(ladder):
        if d.skip_reason:
            layer_blocks.append((tag, [_plain(C, f"{tag}：已跳过（{d.skip_reason}）")], [], d))
            continue
        who = f"@{d.author_screen_name}" if d.author_screen_name else "未知作者"
        quote_line = ""
        if cfg.delivery.thread_forward_quote and idx > 0:
            prev = ladder[idx - 1][1]
            prev_short = text_body_for(prev, mode).replace(NL, " ")[:60]
            if prev_short:
                quote_line = f"回复 @{prev.author_screen_name or ''}：" + prev_short + NL
        head = f"{tag} · {who}" + NL
        body = text_body_for(d, mode)[:1800]
        link = d.url or build_tweet_url(d.author_screen_name or None, d.tweet_id)
        txt = head + quote_line + body + NL + link
        layer_blocks.append(
            (tag, [_plain(C, txt)], _media_chain_for_tweet(d, cfg, media_paths.get(d.tweet_id, []), []), d)
        )

    use_forward = (
        thread_delivery == "forward"
        and caps.supports_forward
        and len(layer_blocks) >= cfg.delivery.thread_merge_min_nodes
    )
    if use_forward:
        nodes_items = [
            (tag, [*tsegs, *(msegs if cfg.delivery.thread_merge_media else [])])
            for tag, tsegs, msegs, _d in layer_blocks
        ]
        chains.append([_build_nodes_for_layers(C, nodes_items)])
        vlines = [
            f"视频 {tag}：" + d.videos[0] for (tag, _t, _m, d) in layer_blocks if d.videos and cfg.delivery.send_videos
        ]
        if vlines and video_links_ok:
            chains.append([_plain(C, NL.join(vlines[:6]))])
        return DeliveryPlan(chains=chains)

    merged_parts = [
        s.text.strip(ZWSP)
        for _tag, tsegs, _m, _d in layer_blocks
        for s in tsegs
        if isinstance(getattr(s, "text", None), str)
    ]
    txt = (NL + NL + "————————————" + NL + NL).join(merged_parts)
    ch: list[Any] = [_plain(C, truncate_text(txt, 3800))]
    if cfg.delivery.thread_merge_media:
        for _t, _s, msegs, _d in layer_blocks:
            ch.extend(msegs)
    chains.append(ch)
    return DeliveryPlan(chains=chains)


def plan_search_messages(
    results: list[tuple[TweetData, str]],
    *,
    search_delivery: str,
    platform: str,
    cfg: AppConfig,
    keyword: str = "",
    accounts: list[str] | None = None,
    card_paths: list[Path] | None = None,
    ab_version: str = "4.29.4",
) -> DeliveryPlan:
    C = _comp()
    card_paths = card_paths or []
    caps = platform_caps(platform, ab_version)
    if search_delivery == "image" and card_paths:
        return DeliveryPlan(chains=[[_image_local(C, p)] for p in card_paths])
    if search_delivery == "forward" and caps.supports_forward and len(results) >= 2:
        nodes_items = []
        for idx, (d, hit) in enumerate(results):
            lines = [f"#{idx + 1} @{d.author_screen_name or '未知'}"]
            if hit:
                lines.append("命中：" + hit)
            lines.append(text_body_for(d, cfg.text_content_mode)[:700])
            lines.append(d.url or build_tweet_url(None, d.tweet_id))
            nodes_items.append(("X 搜索结果", [_plain(C, NL.join(lines))]))
        return DeliveryPlan(chains=[[_build_nodes_for_layers(C, nodes_items)]])
    parts = [f"X 搜索：{keyword or '最新推文'}（共 {len(results)} 条）" + NL]
    for idx, (d, _) in enumerate(results):
        body = text_body_for(d, cfg.text_content_mode).replace(NL, " ")[:200]
        link = d.url or build_tweet_url(None, d.tweet_id)
        extra = ("图：" + " ".join(d.images[:2])) if (cfg.search.get("search_include_media") and d.images) else ""
        parts.append(
            NL
            + f"#{idx + 1} @{d.author_screen_name or '未知'}"
            + NL
            + body
            + NL
            + link
            + (NL + extra if extra else "")
            + NL
        )
    return DeliveryPlan(chains=[[_plain(C, "".join(parts))]])


def plan_profile_messages(
    profile: ProfileData,
    recent: list[TweetData],
    *,
    profile_delivery: str,
    platform: str,
    cfg: AppConfig,
    card_paths: list[Path] | None = None,
    avatar_path: Path | None = None,
    ab_version: str = "4.29.4",
) -> DeliveryPlan:
    C = _comp()
    card_paths = card_paths or []
    if profile_delivery == "card" and card_paths:
        return DeliveryPlan(chains=[[_image_local(C, p)] for p in card_paths])
    lines = [f"{profile.name or profile.handle} (@{profile.handle})"]
    if profile.description:
        lines.append(profile.description[:400])
    if profile.location:
        lines.append(profile.location)
    if profile.website:
        lines.append(profile.website)
    jd = format_join_date(profile.joined)
    if jd:
        lines.append(f"{jd} 加入")
    lines.append(f"关注 {format_count(profile.following or 0)} · 粉丝 {format_count(profile.followers or 0)}")
    lines.append("主页：https://x.com/" + profile.handle)
    if recent:
        lines.append(NL + "最近推文：")
        for i, d in enumerate(recent):
            body = text_body_for(d, cfg.text_content_mode).replace(NL, " ")[:140]
            lines.append(f"{i + 1}. {body}  ({d.url or build_tweet_url(profile.handle, d.tweet_id)})")
    segs: list[Any] = [_plain(C, NL.join(lines))]
    if avatar_path and Path(avatar_path).exists():
        segs.insert(0, _image_local(C, avatar_path))
    return DeliveryPlan(chains=[segs])


__all__ = [
    "DeliveryPlan",
    "text_body_for",
    "plan_tweet_messages",
    "plan_thread_messages",
    "plan_search_messages",
    "plan_profile_messages",
    "build_action_row",
    "has_callback_button_support",
]
