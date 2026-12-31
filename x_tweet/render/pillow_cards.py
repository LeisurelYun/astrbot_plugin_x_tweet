# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""纯本地 Pillow X 风格卡片绘制（720px 逻辑基准 × 2x 超采样 = 1440px 输出）。

视觉基准（严格对齐原插件 X_CARD_STYLE）：
    背景 #fff / #000，正文 #0f1419 / #e7e9ea，次要 #536471 / #71767b，边框 #cfd9de / #2f3336；
    逻辑宽 720、左右内边距 24、上下 22、头像 48、名字 15 加粗、handle 15、正文 17（行高 26）、
    引用卡 radius 16 border 1px、stats 14 gap 34、图标 18、右上方 X 标。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

from ..models import ProfileData, TweetData
from ..urls import format_count, format_join_date, format_relative_time
from .draw_utils import (
    SCALE,
    clean_card_text,
    draw_avatar,
    draw_badge,
    draw_stat_icon,
    draw_x_logo,
    load_image_safe,
    measure,
    px,
    wrap_text,
)
from .fonts import get_font

THEMES: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#ffffff",
        "text": "#0f1419",
        "muted": "#536471",
        "border": "#cfd9de",
        "chip": "#eff3f4",
        "link": "#1d9bf0",
        "badge": "#1d9bf0",
        "line_bg": "#d8dee4",
        "trans_bg": "#f7f9f9",
    },
    "dark": {
        "bg": "#000000",
        "text": "#e7e9ea",
        "muted": "#71767b",
        "border": "#2f3336",
        "chip": "#16181c",
        "link": "#1d9bf0",
        "badge": "#1d9bf0",
        "line_bg": "#2f3336",
        "trans_bg": "#0a0a0a",
    },
}

LOGICAL_W = 720
CANVAS_W = px(LOGICAL_W)


def resolve_theme(mode: str = "light", dark_start_hour: int = 19, dark_end_hour: int = 7) -> dict[str, str]:
    m = (mode or "light").lower()
    if m == "auto":
        h = datetime.now().hour
        m = "dark" if (h >= dark_start_hour or h < dark_end_hour) else "light"
    return dict(THEMES.get(m, THEMES["light"]))


def _pick_body_text(data: TweetData, mode: str) -> tuple[str, str]:
    """按 text_content_mode 返回 (主正文, 次正文译文)。

    original: 只显示原文
    translation: 有译文只显示译文，无译文回退原文（不报错）
    both: 原文 + 分隔 + 译文
    """
    orig = data.text or ""
    trans = data.translation_text or ""
    if mode == "original":
        return orig, ""
    if mode == "translation":
        return (trans or orig), ("" if trans else "")
    return orig, (trans if trans and trans.strip() != orig.strip() else "")


def _draw_paragraph(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    *,
    size: float,
    color: str,
    max_w: int,
    custom_font: str = "",
    max_lines: int | None = None,
    line_ratio: float = 1.52,
) -> int:
    if not text or not text.strip():
        return y
    f = get_font(px(size), False, custom_font)
    lines = wrap_text(draw, text, f, max_w, max_lines=max_lines)
    lh = px(size * line_ratio)
    for i, ln in enumerate(lines):
        draw.text((x, y + i * lh), ln, font=f, fill=color)
    return y + max(1, len(lines)) * lh


def _measure_paragraph(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    size: float,
    max_w: int,
    custom_font: str = "",
    max_lines: int | None = None,
    line_ratio: float = 1.52,
) -> int:
    if not text or not text.strip():
        return 0
    f = get_font(px(size), False, custom_font)
    lines = wrap_text(draw, text, f, max_w, max_lines=max_lines)
    return max(1, len(lines)) * px(size * line_ratio)


class PillowCards:
    def __init__(self, *, font_path: str = "", avatar_resolver=None) -> None:
        """avatar_resolver: 可选同步回调 (url: str) -> Path | None（已下载到本地）。"""
        self.font_path = font_path or ""
        self.avatar_resolver = avatar_resolver

    def _load_avatar(self, url: str) -> Image.Image | None:
        if not url or self.avatar_resolver is None:
            return None
        try:
            p = self.avatar_resolver(url)
            return load_image_safe(p) if p else None
        except Exception:
            return None

    def _measure_item(
        self,
        draw: ImageDraw.ImageDraw,
        data: TweetData,
        theme: dict,
        text_mode: str,
        *,
        with_quote: bool,
        include_stats: bool,
        inline_media: bool,
        label_text: str = "",
    ) -> int:
        """预估单个推文块高度（单位：物理像素）。"""
        inner_w = CANVAS_W - px(48)
        text_w = inner_w - px(68)
        h = px(22)
        if label_text:
            h += px(26)
        h += px(48) + px(10)
        main_txt, trans_txt = _pick_body_text(data, text_mode)
        h += _measure_paragraph(draw, main_txt, size=17, max_w=text_w, custom_font=self.font_path, max_lines=30)
        if trans_txt:
            h += px(10) + _measure_paragraph(
                draw, trans_txt, size=15.5, max_w=text_w - px(12), custom_font=self.font_path, max_lines=30
            )
        if data.images or data.videos:
            h += px(28)
        if with_quote and (data.quote_text or data.quote_url or data.quote_id):
            qtext = data.quote_text or data.quote_url
            qh = (
                px(36)
                + _measure_paragraph(
                    draw, qtext, size=15, max_w=inner_w - px(68) - px(28), custom_font=self.font_path, max_lines=10
                )
                + px(14)
            )
            h += px(10) + max(px(90), qh) + px(8)
        if include_stats:
            h += px(14) + px(1) + px(14) + px(26)
        h += px(12)
        return int(h)

    def _draw_item(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        x: int,
        y: int,
        right: int,
        data: TweetData,
        theme: dict,
        *,
        text_mode: str,
        with_quote: bool,
        include_stats: bool,
        inline_media: bool,
        tag_text: str = "",
        is_last: bool = True,
    ) -> int:
        """在 (x,y)-(right,?) 区域（均为物理像素）绘制一个推文块，返回下一个 y（物理像素）。"""
        start_y = y
        tx = x
        right - x
        if tag_text:
            draw.text((x, y), tag_text, font=get_font(px(13), True, self.font_path), fill=theme["link"])
            y += px(24)
            # 标签行放在头像右侧或上方均可：这里放在正文列起点上方更整洁

        # 头像
        av = self._load_avatar(data.author_avatar)
        draw_avatar(canvas, draw, av, x, y, px(48), theme, data.author_name or data.author_screen_name)
        tx = x + px(68)
        tw = right - tx

        # 名字 + 徽章 + handle + 日期 + X 标
        name_f = get_font(px(15), True, self.font_path)
        nf = get_font(px(15), False, self.font_path)
        meta_f = get_font(px(13), False, self.font_path)
        name_str = clean_card_text(data.author_name or data.author_screen_name or "未知作者")
        logo_x = right - px(22)
        draw_x_logo(draw, logo_x, y + px(12), px(18), theme["text"])

        max_name_w = max(px(60), right - tx - px(110))
        while name_str and measure(draw, name_str, name_f) > max_name_w:
            name_str = name_str[:-1]
        if name_str and name_str != clean_card_text(data.author_name):
            name_str = name_str[:-1] + "…"
        draw.text((tx, y + px(3)), name_str, font=name_f, fill=theme["text"])
        nx_after = tx + measure(draw, name_str, name_f)
        if data.author_verified:
            draw_badge(draw, nx_after + px(5), y + px(4), px(15), data.author_verified_type)
            nx_after += px(24)
        handle_str = f"@{data.author_screen_name}" if data.author_screen_name else ""
        date_str = format_relative_time(data.created_timestamp) if data.created_timestamp else ""
        meta_parts = [p for p in (handle_str, date_str) if p]
        if meta_parts:
            # 优先放在名字同一行右侧，宽度不够放第二行
            mx = nx_after + px(8)
            meta_full = " · ".join(meta_parts)
            if measure(draw, meta_full, nf) <= (logo_x - px(12) - mx):
                draw.text((mx, y + px(4)), meta_full, font=nf, fill=theme["muted"])
                y_next = y + px(48)
            else:
                draw.text((tx, y + px(27)), meta_full[:48], font=meta_f, fill=theme["muted"])
                y_next = y + px(48)
        else:
            y_next = y + px(48)

        y = max(y_next, y + px(44)) + px(6)

        # 正文与译文
        main_txt, trans_txt = _pick_body_text(data, text_mode)
        if main_txt:
            y = _draw_paragraph(
                draw, tx, y, main_txt, size=17, color=theme["text"], max_w=tw, custom_font=self.font_path, max_lines=30
            )
        if trans_txt:
            y += px(8)
            # 译文用左侧浅蓝竖线做轻量提示
            draw.rectangle([tx, y + px(3), tx + px(3), y + px(60)], fill=theme["link"])
            y = _draw_paragraph(
                draw,
                tx + px(12),
                y,
                trans_txt,
                size=15.5,
                color=theme["text"],
                max_w=tw - px(12),
                custom_font=self.font_path,
                max_lines=30,
            )

        # 媒体提示或内嵌缩略图
        if data.images or data.videos:
            if inline_media:
                # 目前头像解析器只加载头像；内嵌媒体网格在 Renderer 异步下载后通过额外参数传入
                pass
            y += px(8)
            bits = []
            if data.images:
                bits.append(f"{len(data.images)} 张图片")
            if data.videos:
                bits.append(f"{len(data.videos)} 个视频")
            draw.text(
                (tx, y),
                " · ".join(bits) + ("（媒体见下方）" if not inline_media else ""),
                font=get_font(px(13), False, self.font_path),
                fill=theme["muted"],
            )
            y += px(24)

        # 引用块
        if with_quote and (data.quote_text or data.quote_url or data.quote_id):
            y += px(10)
            qx0 = tx
            qx1 = right
            qpad = px(14)
            qtext = data.quote_text or f"https://x.com/i/status/{data.quote_id}"
            q_inner_w = (qx1 - qx0) - qpad * 2
            qh_est = (
                px(22)
                + _measure_paragraph(draw, qtext, size=15, max_w=q_inner_w, custom_font=self.font_path, max_lines=10)
                + px(10)
            )
            qy1 = y + px(10) + qh_est + px(4)
            draw.rounded_rectangle([qx0, y, qx1, qy1], radius=px(16), outline=theme["border"], width=max(1, px(1)))
            # 引用头像缩略 + 作者 + 内容
            draw_avatar(canvas, draw, None, qx0 + qpad, y + px(10), px(20), theme, (data.quote_text or "Q")[:1])
            qhead = (
                data.quote_text.split(":")[0]
                if ":" in data.quote_text[:40] and data.quote_text.startswith("@")
                else "引用推文"
            )
            draw.text(
                (qx0 + qpad + px(26), y + px(12)),
                clean_card_text(qhead)[:22],
                font=get_font(px(13), True, self.font_path),
                fill=theme["muted"],
            )
            qbody = data.quote_text
            if qhead != "引用推文" and qbody.startswith(qhead + ":"):
                qbody = qbody[len(qhead) + 1 :].strip()
            yy = _draw_paragraph(
                draw,
                qx0 + qpad,
                y + px(36),
                qbody,
                size=15,
                color=theme["text"],
                max_w=q_inner_w,
                custom_font=self.font_path,
                max_lines=10,
            )
            y = max(yy + px(12), qy1 + px(2))

        # 互动栏
        if include_stats:
            y += px(14)
            draw.line([(x, y), (right, y)], fill=theme["border"], width=max(1, px(1)))
            y += px(14)
            stats = [
                ("reply", format_count(data.replies or 0)),
                ("retweet", format_count(data.retweets or 0)),
                ("like", format_count(data.likes or 0)),
                ("views", format_count(data.views or 0)),
            ]
            vf = get_font(px(14), False, self.font_path)
            gap = px(34)
            sx = x
            icon_sz = px(18)
            for kind, val in stats:
                draw_stat_icon(draw, kind, sx, y, icon_sz, theme["muted"])
                draw.text((sx + icon_sz + px(6), y + px(1)), val, font=vf, fill=theme["muted"])
                sx += icon_sz + px(6) + measure(draw, val, vf) + gap
            y += px(26)

        y += px(8)
        return max(y, start_y + px(40))

    # ---------------- 四种版式 ----------------
    def render_tweet(
        self,
        data: TweetData,
        out_dir: Path,
        theme: dict,
        *,
        text_mode: str = "both",
        with_quote: bool = True,
        include_stats: bool = True,
        inline_media: bool = False,
        max_height_px: int = 12000,
    ) -> list[Path]:
        probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        est = self._measure_item(
            probe, data, theme, text_mode, with_quote=with_quote, include_stats=include_stats, inline_media=inline_media
        )
        ch = min(px(max_height_px // SCALE), est + px(120))
        canvas = Image.new("RGBA", (CANVAS_W, ch), theme["bg"])
        draw = ImageDraw.Draw(canvas)
        end_y = self._draw_item(
            canvas,
            draw,
            px(24),
            px(22),
            CANVAS_W - px(24),
            data,
            theme,
            text_mode=text_mode,
            with_quote=with_quote,
            include_stats=include_stats,
            inline_media=inline_media,
        )
        final_h = min(ch, end_y + px(24))
        canvas = canvas.crop((0, 0, CANVAS_W, final_h))
        return [self._save(canvas, out_dir, f"tweet_{data.tweet_id}", theme["bg"])]

    def render_thread(
        self,
        ladder: list[tuple[str, TweetData]],
        out_dir: Path,
        theme: dict,
        *,
        text_mode: str = "both",
        include_stats: bool = True,
        inline_media: bool = False,
        max_height_px: int = 12000,
    ) -> list[Path]:
        if not ladder:
            return []
        page_limit = min(px(5200), max(px(2000), px(max_height_px // SCALE)))
        max_total = max(px(1000), px(len(ladder) * 2400) + px(500))
        big = Image.new("RGBA", (CANVAS_W, max_total), theme["bg"])
        draw = ImageDraw.Draw(big)
        draw.text((px(24), px(16)), "X 讨论楼", font=get_font(px(15), True, self.font_path), fill=theme["muted"])
        y = px(54)
        blocks: list[tuple[int, int]] = []  # physical [top, bottom] of each item content (incl tag)
        for idx, (tag, data) in enumerate(ladder):
            tag_line = tag or ("主贴" if idx == 0 else f"第 {idx + 1} 层")
            top_px = y
            ny = self._draw_item(
                big,
                draw,
                px(24),
                y,
                CANVAS_W - px(24),
                data,
                theme,
                text_mode=text_mode,
                with_quote=(idx == 0),
                include_stats=include_stats,
                inline_media=inline_media,
                tag_text=tag_line,
                is_last=(idx == len(ladder) - 1),
            )
            blocks.append((top_px, ny))
            y = ny + px(26)

        pages_idx: list[tuple[int, int]] = []
        start = 0
        while start < len(blocks):
            end = start + 1
            while end < len(blocks):
                span_h = blocks[end][1] - blocks[start][0] + px(40)
                if span_h > page_limit:
                    break
                end += 1
            pages_idx.append((start, end))
            start = end

        out: list[Path] = []
        total_pages = len(pages_idx)
        for pno, (b0, b1) in enumerate(pages_idx):
            top_crop = max(0, blocks[b0][0] - px(22))
            bot_crop = min(max_total, blocks[b1 - 1][1] + px(24))
            sub = big.crop((0, top_crop, CANVAS_W, bot_crop)).copy()
            # 左侧楼层竖向连接线（只在两层之间画，从上一层头像下方连到下一层头像上方）
            dsub = ImageDraw.Draw(sub)
            axis_x = px(12)  # 左侧装饰轴线，不碰头像与文字
            if b1 - b0 > 1:
                line_top = blocks[b0][0] - top_crop + px(74)
                line_bot = blocks[b1 - 1][1] - top_crop - px(8)
                dsub.line([(axis_x, line_top), (axis_x, line_bot)], fill=theme["line_bg"], width=px(2))
            if total_pages > 1:
                label = f"X 讨论楼（第 {pno + 1}/{total_pages} 页）"
                dsub.rectangle([0, 0, CANVAS_W, px(22)], fill=theme["bg"])
                dsub.text((px(24), px(4)), label, font=get_font(px(12), True, self.font_path), fill=theme["muted"])
            out.append(self._save(sub, out_dir, f"thread_p{pno + 1}_{total_pages}", theme["bg"]))
        return out

    def render_search(
        self,
        results: list[tuple[TweetData, str]],
        out_dir: Path,
        theme: dict,
        *,
        keyword: str = "",
        accounts: list[str] | None = None,
        text_mode: str = "both",
        max_height_px: int = 10000,
    ) -> list[Path]:
        ladder = [(f"#{i + 1}" + (f" · 命中 {hit}" if hit else ""), d) for i, (d, hit) in enumerate(results)]
        base_pages = self.render_thread(
            ladder, out_dir, theme, text_mode=text_mode, include_stats=True, max_height_px=max_height_px - px(48)
        )
        if not base_pages:
            return []
        title = "X 搜索：" + (keyword or "最新动态")
        sub_parts = [f"共 {len(results)} 条结果"]
        if accounts:
            sub_parts.append("检索范围 " + "、".join("@" + a for a in accounts[:5]))
        sub = " · ".join(sub_parts)
        first = Image.open(base_pages[0]).convert("RGBA")
        header_h = px(86)
        merged = Image.new("RGBA", (CANVAS_W, first.height + header_h), theme["bg"])
        merged.paste(first, (0, header_h))
        d = ImageDraw.Draw(merged)
        tf = get_font(px(18), True, self.font_path)
        sf = get_font(px(13), False, self.font_path)
        d.text((px(24), px(14)), clean_card_text(title), font=tf, fill=theme["text"])
        draw_x_logo(d, CANVAS_W - px(34), px(28), px(20), theme["text"])
        d.text((px(24), px(44)), clean_card_text(sub), font=sf, fill=theme["muted"])
        d.line([(px(24), header_h - px(10)), (CANVAS_W - px(24), header_h - px(10))], fill=theme["border"], width=px(1))
        merged_rgb = Image.new("RGBA", merged.size, theme["bg"])
        merged_rgb.alpha_composite(merged)
        merged_rgb.convert("RGB").save(base_pages[0], format="PNG")
        return base_pages

    def render_profile(
        self,
        profile: ProfileData,
        recent: list[TweetData],
        out_dir: Path,
        theme: dict,
        *,
        text_mode: str = "both",
        post_count: int = 3,
    ) -> list[Path]:
        banner_h = px(160)
        ch = px(6000)
        canvas = Image.new("RGBA", (CANVAS_W, ch), theme["bg"])
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([0, 0, CANVAS_W, banner_h], fill=theme["chip"])
        if profile.banner and not profile.banner.startswith("http"):
            bp = Path(profile.banner)
            bim = load_image_safe(bp) if bp.exists() else None
            if bim is not None:
                scale = max(CANVAS_W / bim.width, banner_h / bim.height)
                nw, nh = max(1, round(bim.width * scale)), max(1, round(bim.height * scale))
                br = bim.resize((nw, nh), Image.Resampling.LANCZOS)
                lc, tc = (nw - CANVAS_W) // 2, (nh - banner_h) // 2
                canvas.paste(br.crop((lc, tc, lc + CANVAS_W, tc + banner_h)), (0, 0))

        av_size = px(116)
        av_x, av_y = px(24), banner_h - px(58)
        draw.ellipse([av_x - px(5), av_y - px(5), av_x + av_size + px(5), av_y + av_size + px(5)], fill=theme["bg"])
        av = self._load_avatar(profile.avatar)
        draw_avatar(canvas, draw, av, av_x, av_y, av_size, theme, profile.name or profile.handle)
        draw_x_logo(draw, CANVAS_W - px(36), px(26), px(22), theme["text"])

        y = banner_h + px(68)
        name_f = get_font(px(22), True, self.font_path)
        name_str = clean_card_text(profile.name or profile.handle)
        draw.text((px(24), y), name_str, font=name_f, fill=theme["text"])
        nx = px(24) + measure(draw, name_str, name_f)
        if profile.verified:
            draw_badge(draw, nx + px(6), y + px(5), px(20), "individual")
        y += px(32)
        draw.text((px(24), y), f"@{profile.handle}", font=get_font(px(15), False, self.font_path), fill=theme["muted"])
        y += px(30)
        if profile.description:
            y = _draw_paragraph(
                draw,
                px(24),
                y,
                profile.description,
                size=15,
                color=theme["text"],
                max_w=CANVAS_W - px(48),
                custom_font=self.font_path,
                max_lines=6,
            ) + px(8)
        metas = []
        if profile.location:
            metas.append(profile.location)
        if profile.website:
            metas.append(profile.website)
        jd = format_join_date(profile.joined)
        if jd:
            metas.append(f"{jd} 加入")
        if metas:
            draw.text(
                (px(24), y), "  ·  ".join(metas)[:95], font=get_font(px(13), False, self.font_path), fill=theme["muted"]
            )
            y += px(26)
        draw.text(
            (px(24), y),
            f"{format_count(profile.following or 0)} 正在关注    {format_count(profile.followers or 0)} 粉丝",
            font=get_font(px(14), True, self.font_path),
            fill=theme["text"],
        )
        y += px(34)
        items_out = min(post_count, len(recent))
        if items_out > 0:
            draw.line([(px(24), y), (CANVAS_W - px(24), y)], fill=theme["border"], width=max(1, px(1)))
            y += px(12)
            draw.text(
                (px(24), y),
                f"最近推文（{items_out} 条）",
                font=get_font(px(14), True, self.font_path),
                fill=theme["muted"],
            )
            y += px(30)
            for td in recent[:items_out]:
                y = self._draw_item(
                    canvas,
                    draw,
                    px(24),
                    y,
                    CANVAS_W - px(24),
                    td,
                    theme,
                    text_mode=text_mode,
                    with_quote=False,
                    include_stats=False,
                    inline_media=False,
                ) + px(16)
        final_h = min(ch, y + px(16))
        canvas = canvas.crop((0, 0, CANVAS_W, final_h))
        return [self._save(canvas, out_dir, f"profile_{profile.handle.lower()}", theme["bg"])]

    def _save(self, canvas: Image.Image, out_dir: Path, stem: str, bg_hex: str = "#ffffff") -> Path:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        import hashlib
        import time

        h = hashlib.blake2s(f"{stem}|{time.time_ns()}".encode(), digest_size=4).hexdigest()
        safe_stem = "".join(c if (c.isalnum() or c in "_-") else "_" for c in stem)[:50]
        path = out_dir / f"{safe_stem}_{h}.png"
        # RGBA -> RGB 保留浅/深底色不透明
        bg = Image.new("RGBA", canvas.size, bg_hex)
        bg.alpha_composite(canvas)
        bg.convert("RGB").save(path, format="PNG", optimize=False)
        return path


__all__ = ["PillowCards", "resolve_theme", "THEMES"]
