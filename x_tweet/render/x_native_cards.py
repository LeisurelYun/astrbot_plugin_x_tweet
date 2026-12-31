# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""原生 X Web 界面 1:1 像素级布局（纯 Pillow 自绘，无 Playwright）。

本轮按用户逐条反馈修正：
  1. 底部互动图标全部为空心线稿（手绘超采样轮廓线），收藏（书签）旁显示真实收藏数（bookmarks）；
  2. 详情元信息中的浏览数字（如「2.1万」）加粗黑体强调；
  3. 正文彩色 emoji 用系统彩色字体（seguiemj.ttf embedded_color=True）混排绘制；
  4. 个人主页「私信」「关注」两个胶囊按钮左右铺满整行；Banner 背景图正常铺满绘制；
  5. 「已置顶」仅在当前推文被判定为真实置顶（data.is_pinned=True）时绘制，无置顶账号不画；
  6. 个人主页推文、楼中楼每层回复、搜索结果推文均在 handle 后显示「· 日期/时间」；
  7. 翻译来源标签：发帖人下方显示「翻译自 某某语言」，Grok 翻译配 grok_icon.png 图标；
     本地/云端大模型翻译配自绘模型 Logo 与模型名；
  8. 搜索顶栏胶囊动态显示当前搜索关键词；「热门」下方选中条按原图为黑色并贴齐左边缘。
"""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw

from ..models import ProfileData, TweetData
from .draw_utils import clean_card_text, draw_mixed_text, load_image_safe, measure, wrap_text
from .fonts import get_font
from .svg_icon import paste_icon

BASE_W = 600
SCALE = 2
CANVAS_W = BASE_W * SCALE

_GROK_ICON_PATH = Path(__file__).resolve().parent.parent.parent / "assets" / "grok_icon.png"
_grok_icon_cache: Image.Image | None = None

PALETTE: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#ffffff",
        "text": "#000000",
        "name_text": "#000000",
        "muted": "#536471",
        "border": "#d9d9d9",
        "subtle_border": "#eff3f4",
        "search_bg": "#f5f5f5",
        "placeholder": "#e8edf0",
        "link": "#1d9bf0",
        "blue": "#1d9bf0",
        "pill_bg": "#000000",
        "pill_fg": "#ffffff",
        "btn_outline": "#cfd9de",
        "tab_bar": "#000000",
        "icon_stroke": "#536471",
        "banner_fallback": "#cfd9de",
        "guide_line": "#9aa5b1",
    },
    "dark": {
        "bg": "#000000",
        "text": "#e7e9ea",
        "name_text": "#e7e9ea",
        "muted": "#71767b",
        "border": "#2f3336",
        "subtle_border": "#2f3336",
        "search_bg": "#16181c",
        "placeholder": "#1d1f23",
        "link": "#1d9bf0",
        "blue": "#1d9bf0",
        "pill_bg": "#eff3f4",
        "pill_fg": "#0f1419",
        "btn_outline": "#2f3336",
        "tab_bar": "#e7e9ea",
        "icon_stroke": "#71767b",
        "banner_fallback": "#1d1f23",
        "guide_line": "#4b5563",
    },
}

LANG_ZH_NAMES: dict[str, str] = {
    "en": "英语",
    "en-us": "英语",
    "en-gb": "英语",
    "ja": "日语",
    "zh": "中文",
    "zh-cn": "简体中文",
    "zh-tw": "繁体中文",
    "ko": "韩语",
    "ru": "俄语",
    "es": "西班牙语",
    "fr": "法语",
    "de": "德语",
    "pt": "葡萄牙语",
    "it": "意大利语",
    "ar": "阿拉伯语",
    "hi": "印地语",
    "vi": "越南语",
    "th": "泰语",
    "id": "印尼语",
    "tr": "土耳其语",
    "pl": "波兰语",
    "uk": "乌克兰语",
    "nl": "荷兰语",
    "und": "",
    "zxx": "",
}


def S(v: float) -> int:
    return int(round(v * SCALE))


def get_palette(theme: str | dict = "light") -> dict[str, str]:
    if isinstance(theme, dict):
        return theme
    return PALETTE.get(str(theme or "light").lower(), PALETTE["light"])


def fmt_int_comma(v: Optional[int]) -> str:
    if v is None:
        return "0"
    try:
        return f"{int(v):,}"
    except Exception:
        return str(v)


def fmt_compact(v: Optional[int]) -> str:
    if v is None:
        return "0"
    try:
        n = int(v)
    except Exception:
        return str(v)
    if n >= 100000000:
        return f"{n / 100000000:.1f}".rstrip("0").rstrip(".") + "亿"
    if n >= 10000:
        return f"{n / 10000:.1f}".rstrip("0").rstrip(".") + "万"
    return str(n)


def fmt_timeline_date(ts: Optional[int]) -> str:
    """X 时间线 handle 后的短日期：如 12分钟 / 3小时 / 12月26日。"""
    if not ts:
        return ""
    try:
        dt = datetime.fromtimestamp(int(ts))
        now = datetime.now()
        diff = (now - dt).total_seconds()
        if 0 <= diff < 3600:
            return f"{max(1, int(diff // 60))}分钟"
        if 0 <= diff < 86400:
            return f"{max(1, int(diff // 3600))}小时"
        if dt.year != now.year:
            return f"{dt.year}年{dt.month}月{dt.day}日"
        return f"{dt.month}月{dt.day}日"
    except Exception:
        return ""


def _grok_icon() -> Image.Image | None:
    global _grok_icon_cache
    if _grok_icon_cache is not None:
        return _grok_icon_cache
    try:
        if _GROK_ICON_PATH.exists():
            _grok_icon_cache = Image.open(_GROK_ICON_PATH).convert("RGBA")
            return _grok_icon_cache
    except Exception:
        pass
    return None


class NativeXCanvas:
    """逻辑像素坐标画布（内部 2x 超采样），文字按可见墨迹上缘精确定位，支持彩色 emoji。"""

    def __init__(self, pal: dict[str, str], font_path: str = "", init_h: float = 4000):
        self.pal = pal
        self.font_path = font_path or ""
        self.image = Image.new("RGBA", (CANVAS_W, S(init_h)), pal["bg"])
        self.draw = ImageDraw.Draw(self.image)

    def font(self, size: float, bold: bool = False):
        return get_font(S(size), bold, self.font_path)

    def text_top(self, x: float, y_ink: float, text: str, size: float, color: str, bold: bool = False) -> float:
        """绘制混排文本（自动切换彩色 emoji 字体），返回占用逻辑宽度。"""
        t = clean_card_text(text)
        if not t:
            return 0.0
        f = self.font(size, bold)
        x_end = draw_mixed_text(self.draw, S(x), S(y_ink), t, f, color)
        return (x_end - S(x)) / SCALE

    def text_width(self, text: str, size: float, bold: bool = False) -> float:
        t = clean_card_text(text)
        if not t:
            return 0.0
        return measure(self.draw, t, self.font(size, bold)) / SCALE

    def text_center(self, cx: float, y_ink: float, text: str, size: float, color: str, bold: bool = False) -> None:
        t = clean_card_text(text)
        if not t:
            return
        w = self.text_width(t, size, bold)
        self.text_top(cx - w / 2, y_ink, t, size, color, bold)

    def wrap_lines(
        self, text: str, size: float, max_w: float, bold: bool = False, max_lines: int | None = None
    ) -> list[str]:
        clean = clean_card_text(text)
        if not clean:
            return []
        return wrap_text(self.draw, clean, self.font(size, bold), S(max_w), max_lines=max_lines)

    def paragraph(
        self,
        x: float,
        y_ink: float,
        text: str,
        size: float,
        color: str,
        max_w: float,
        bold: bool = False,
        pitch: float = 25.0,
        max_lines: int | None = None,
    ) -> float:
        lines = self.wrap_lines(text, size, max_w, bold=bold, max_lines=max_lines)
        if not lines:
            return y_ink - pitch
        for i, ln in enumerate(lines):
            if ln:
                self.text_top(x, y_ink + i * pitch, ln, size, color, bold)
        return y_ink + (len(lines) - 1) * pitch + size * 1.08

    def line_h(
        self, y: float, color: str | None = None, thickness: float = 1.0, x0: float = 0, x1: float = BASE_W
    ) -> None:
        self.draw.rectangle([S(x0), S(y), S(x1), S(y + thickness) - 1], fill=color or self.pal["border"])

    def icon(self, name: str, x: float, y: float, size: float, color: str) -> None:
        paste_icon(self.image, name, S(x), S(y), S(size), color)

    # -------- X 官方原版空心图标（直接使用官方 SVG 路径） --------

    def draw_official_action_icon(self, kind: str, x: float, y: float, size: float, color: str) -> None:
        mapping = {
            "reply": "OUTLINE_REPLY",
            "retweet": "X_ICON_RETWEET",
            "like": "OUTLINE_LIKE",
            "bookmark": "OUTLINE_BOOKMARK",
            "share": "X_ICON_SHARE",
        }
        paste_icon(self.image, mapping.get(kind, "OUTLINE_REPLY"), S(x), S(y), S(size), color)

    def draw_model_logo(self, x: float, y: float, size: float) -> None:
        """为大模型翻译画一个自绘 Logo（蓝紫渐变感四芒星 + 外环芯片方块）。"""
        cx, cy, r = x + size / 2, y + size / 2, size * 0.44
        pts = []
        for i in range(8):
            a = math.pi / 4 * i - math.pi / 2
            rr = r if i % 2 == 0 else r * 0.36
            pts.append((S(cx + rr * math.cos(a)), S(cy + rr * math.sin(a))))
        self.draw.polygon(pts, fill="#6d28d9")
        self.draw.rounded_rectangle(
            [S(x + size * 0.05), S(y + size * 0.05), S(x + size * 0.95), S(y + size * 0.95)],
            radius=S(size * 0.25),
            outline="#8b5cf6",
            width=max(2, S(1.0)),
        )

    def grok_badge(self, x: float, y: float, size: float) -> None:
        """绘制从 grok_entry_hero.png 提取的 Grok 官方图标（透明镂空）。"""
        gim = _grok_icon()
        if gim is not None:
            ic = gim.resize((S(size), S(size)), Image.Resampling.LANCZOS)
            # 浅色主题下若希望更贴合 X 原生风格可保持原图黑圆徽章
            self.image.alpha_composite(ic, (S(x), S(y)))
        else:
            self.icon("x_logo", x, y, size, self.pal["text"])

    def translation_source_label(self, x: float, y: float, data: TweetData) -> float:
        """绘制翻译来源行（左 Grok 图标 + 「翻译自 某某语言」，或大模型自绘 Logo + 模型名），返回下一行 y。"""
        if not data.translation_text:
            return y
        src_code = (data.translation_source_lang or data.lang or "").strip().lower()
        lang_name = LANG_ZH_NAMES.get(src_code, lang_name_fallback(src_code))
        prov = (data.translation_provider or "").strip()
        is_grok = (
            (not prov) or prov.startswith("fxtwitter") or "grok" in prov.lower() or prov in ("mirror", "syndication")
        )
        if is_grok:
            self.grok_badge(x, y - 2, 18)
            label = f"翻译自 {lang_name}" if lang_name else "Grok 翻译"
            self.text_top(x + 24, y, label, 13, self.pal["muted"])
        else:
            model_short = prov.split("/")[-1] if prov else "本地大模型"
            if len(model_short) > 28:
                model_short = model_short[:26] + "…"
            self.draw_model_logo(x, y - 1, 17)
            label = f"翻译自 {lang_name} · {model_short}" if lang_name else f"由 {model_short} 翻译"
            self.text_top(x + 23, y, label, 13, self.pal["muted"])
        return y + 25

    def verified_badge(self, x: float, y: float, size: float, vtype: str = "individual") -> None:
        col = {"business": "#e2b719", "government": "#829aab"}.get(vtype, "#1d9bf0")
        paste_icon(self.image, "verified_badge", S(x), S(y), S(size), col)
        paste_icon(self.image, "verified_check", S(x), S(y), S(size), "#ffffff")

    def avatar(
        self, local_path: Path | str | None, name_hint: str, x: float, y: float, d: float, ring: float = 0
    ) -> None:
        size, rpx = S(d), S(ring)
        if rpx > 0:
            self.draw.ellipse(
                [S(x) - rpx, S(y) - rpx, S(x) + size + rpx - 1, S(y) + size + rpx - 1], fill=self.pal["bg"]
            )
        im = load_image_safe(local_path) if local_path else None
        if im is not None and im.width > 2:
            av = im.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, size - 1, size - 1], fill=255)
            self.image.paste(av, (S(x), S(y)), mask)
        else:
            self.draw.ellipse([S(x), S(y), S(x) + size - 1, S(y) + size - 1], fill=self.pal["placeholder"])
            self.text_center(
                x + d / 2,
                y + d * 0.32,
                (clean_card_text(name_hint)[:1] or "X").upper(),
                d * 0.36,
                self.pal["muted"],
                bold=True,
            )

    def image_cell(
        self,
        local_path: Path | str | None,
        x: float,
        y: float,
        w: float,
        h: float,
        radius: float = 14,
        video_thumb: bool = False,
    ) -> None:
        tw, th, r = S(w), S(h), S(radius)
        im = load_image_safe(local_path) if local_path else None
        cell = Image.new("RGBA", (tw, th), self.pal["placeholder"])
        if im is not None and im.width > 2 and im.height > 2:
            sc = max(tw / im.width, th / im.height)
            nw, nh = max(1, round(im.width * sc)), max(1, round(im.height * sc))
            rs = im.convert("RGBA").resize((nw, nh), Image.Resampling.LANCZOS)
            lc, tc = (nw - tw) // 2, (nh - th) // 2
            cell = rs.crop((lc, tc, lc + tw, tc + th))
        mask = Image.new("L", (tw, th), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, tw - 1, th - 1], radius=r, fill=255)
        self.image.paste(cell, (S(x), S(y)), mask)
        self.draw.rounded_rectangle(
            [S(x), S(y), S(x) + tw - 1, S(y) + th - 1], radius=r, outline=self.pal["border"], width=max(1, S(0.7))
        )
        if video_thumb:
            cx, cy, pr = S(x + w / 2), S(y + h / 2), S(24)
            self.draw.ellipse([cx - pr, cy - pr, cx + pr, cy + pr], fill=(0, 0, 0, 175))
            self.draw.polygon(
                [(cx - pr * 0.32, cy - pr * 0.5), (cx - pr * 0.32, cy + pr * 0.5), (cx + pr * 0.52, cy)], fill="#ffffff"
            )

    def media_grid(
        self, items: list[Path], x0: float, y: float, x1: float, video_flags: list[bool] | None = None
    ) -> float:
        n = min(4, len(items))
        if n == 0:
            return y
        w, gap = x1 - x0, 4.0
        flags = video_flags or []

        def _vf(i: int) -> bool:
            return flags[i] if i < len(flags) else False

        if n == 1:
            asp = 384.0 / 578.0
            im0 = load_image_safe(items[0]) if items[0] else None
            if im0 is not None and im0.width > 0 and im0.height > 0:
                asp = im0.height / im0.width
            asp = max(0.62, min(1.0, asp))
            h = w * asp
            self.image_cell(items[0], x0, y, w, h, video_thumb=_vf(0))
            return y + h
        if n == 2:
            cw, h = (w - gap) / 2, w * 0.62
            self.image_cell(items[0], x0, y, cw, h, video_thumb=_vf(0))
            self.image_cell(items[1], x0 + cw + gap, y, cw, h, video_thumb=_vf(1))
            return y + h
        if n == 3:
            cw, h = (w - gap) / 2, w * 0.65
            self.image_cell(items[0], x0, y, cw, h, video_thumb=_vf(0))
            rh = (h - gap) / 2
            self.image_cell(items[1], x0 + cw + gap, y, cw, rh, video_thumb=_vf(1))
            self.image_cell(items[2], x0 + cw + gap, y + rh + gap, cw, rh, video_thumb=_vf(2))
            return y + h
        cw, ch = (w - gap) / 2, (w - gap) / 2 * 0.78
        for i, p in enumerate(items[:4]):
            col, row = i % 2, i // 2
            self.image_cell(p, x0 + col * (cw + gap), y + row * (ch + gap), cw, ch, video_thumb=_vf(i))
        return y + ch * 2 + gap

    def action_bar_outline(
        self,
        data: TweetData,
        y: float,
        x_positions: tuple[float, float, float, float, float] | None = None,
        preset: str = "detail",
    ) -> float:
        """绘制 5 枚空心互动图标（含书签 + 真实收藏数），返回图标底边 y。"""
        mut = self.pal["icon_stroke"]
        if preset == "detail":
            xs = x_positions or (18, 176, 337, 495, 559)
        else:
            xs = x_positions or (62, 205, 348, 496, 564)
        sz = 20.0
        items = [
            ("reply", data.replies, xs[0]),
            ("retweet", data.retweets, xs[1]),
            ("like", data.likes, xs[2]),
            ("bookmark", data.bookmarks, xs[3]),
            ("share", None, xs[4]),
        ]
        for kind, cnt, ix in items:
            self.draw_official_action_icon(kind, ix, y, sz, mut)
            # 书签如果接口没给数则退而用浏览量占位（保证第 4 列不空），有 bookmarks 时显示真实收藏数
            disp = cnt
            if kind == "bookmark" and disp is None and preset != "detail":
                pass  # feed 模式下书签无数据则不挤占数字位置，让用户看干净线稿
            if kind == "bookmark" and disp is None and preset == "detail":
                # 详情页第 4 个图标旁展示收藏数；若源确实未返回收藏数则不伪造数字
                disp = None
            if disp is not None and kind != "share":
                self.text_top(ix + sz + 6, y + 2.5, fmt_compact(disp), 14, mut)
        return y + 20

    def save(self, out_path: Path) -> Path:
        bg_hex = self.pal["bg"].lstrip("#")
        bg_rgb = tuple(int(bg_hex[i : i + 2], 16) for i in (0, 2, 4))
        rgb = self.image.convert("RGB")
        w, h = self.image.size
        px_ = rgb.load()
        last_y = S(60)
        for yy in range(0, h, 2):
            for xx in range(0, w, 12):
                c = px_[xx, yy]
                if sum(abs(c[k] - bg_rgb[k]) for k in range(3)) > 24:
                    last_y = yy
                    break
        final_h = max(S(80), min(h, last_y + S(14)))
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        rgb.crop((0, 0, w, final_h)).save(out_path, format="PNG", optimize=False)
        return out_path


def lang_name_fallback(code: str) -> str:
    return code.upper() if code and len(code) <= 5 else code


def _pick_texts(data: TweetData, mode: str) -> tuple[str, str]:
    orig = (data.text or "").strip()
    trans = (data.translation_text or "").strip()
    if mode == "original":
        return orig, ""
    if mode == "translation":
        return (trans or orig), ""
    return orig, (trans if trans and trans != orig else "")


def _fmt_ts(ts: Optional[int]) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.fromtimestamp(int(ts))
        return f"{dt.hour}:{dt.minute:02d} · {dt.year}年{dt.month}月{dt.day}日"
    except Exception:
        return ""


def _local_media_for(
    data: TweetData, media_map: dict[str, list[Path]] | None, inline: bool
) -> tuple[list[Path], list[bool]]:
    if not inline or not media_map:
        return [], []
    paths = list(media_map.get(data.tweet_id, []) or [])
    flags = [p.suffix.lower() in (".mp4", ".mov", ".webm") for p in paths]
    return paths[:4], flags[:4]


def draw_name_handle_date(
    c: NativeXCanvas,
    data: TweetData,
    x0: float,
    y: float,
    max_right: float,
    name_size: float = 14.5,
    show_date: bool = True,
) -> None:
    """绘制 名字 + 认证徽章 + @handle + 「· 日期」单行，自动避免超出右边界。"""
    pal = c.pal
    name = (data.author_name or data.author_screen_name or "未知作者")[:22]
    w_name = c.text_top(x0, y, name, name_size, pal["name_text"], bold=True)
    nx = x0 + w_name + 5
    if data.author_verified and nx + 16 < max_right:
        c.verified_badge(nx, y, 14, data.author_verified_type)
        nx += 19
    handle_s = f"@{data.author_screen_name}" if data.author_screen_name else ""
    dt_s = (" · " + fmt_timeline_date(data.created_timestamp)) if (show_date and data.created_timestamp) else ""
    tail_s = handle_s + dt_s
    while tail_s and nx + c.text_width(tail_s, 13, False) > max_right and len(handle_s) > 4:
        handle_s = handle_s[:-1]
        tail_s = handle_s + "…" + dt_s
    if tail_s and nx + 12 < max_right:
        c.text_top(nx + 2, y + 2, tail_s, 13, pal["muted"])


# ---------------- 1. post 详情页 ----------------


def draw_post_detail(
    c: NativeXCanvas,
    data: TweetData,
    *,
    text_mode: str = "both",
    media_paths: list[Path] | None = None,
    inline_media: bool = True,
    avatar_paths: dict[str, Path] | None = None,
    video_flags: list[bool] | None = None,
) -> float:
    """1:1 还原 post截图.png（空心图标+收藏数、粗体浏览数字、彩色 emoji、翻译来源标签）。"""
    pal = c.pal
    c.icon("back_arrow", 10, 15, 22, pal["text"])
    c.text_center(BASE_W / 2, 19, "发帖", 16, pal["text"], bold=True)
    av_p = avatar_paths.get(data.author_avatar) if avatar_paths else None
    c.avatar(av_p, data.author_name or data.author_screen_name, 14, 64, 40)
    name = data.author_name or data.author_screen_name or "未知作者"
    c.text_top(62, 69, name[:28], 15, pal["name_text"], bold=True)
    nx = 62 + c.text_width(name[:28], 15, True) + 4
    if data.author_verified:
        c.verified_badge(nx, 68, 15, data.author_verified_type)
    if data.author_screen_name:
        c.text_top(62, 87, f"@{data.author_screen_name}", 13, pal["muted"])
    c.icon("x_logo", BASE_W - 34, 66, 21, pal["text"])

    main_txt, trans_txt = _pick_texts(data, text_mode)
    # 发帖人下方的「翻译自 某某语言」（用户指定位置：发帖人下面，正文上方）
    y_body_top = 120
    if data.translation_text:
        y_body_top = c.translation_source_label(14, 116, data)
        if main_txt:
            # 如果有原文+译文，原文在上、译文在下
            pass
        y_body_top = max(y_body_top + 3, 146)

    y_after = y_body_top
    if main_txt:
        y_after = c.paragraph(14, y_body_top, main_txt, 17, pal["text"], BASE_W - 28, pitch=25, max_lines=24) + 15
    else:
        y_after = y_body_top + 10
    if trans_txt and trans_txt != main_txt:
        y_after = c.paragraph(14, y_after, trans_txt, 16, pal["text"], BASE_W - 28, pitch=24, max_lines=24) + 20

    mp = media_paths or []
    if inline_media and mp and not data.skip_reason:
        media_y = max(y_after, 177) if not data.translation_text else y_after + 10
        y_mb = c.media_grid(mp, 14, media_y, BASE_W - 14, video_flags=video_flags)
    else:
        y_mb = max(y_after + 12, 190)

    # 元信息：HH:MM · YYYY年M月D日 · 【2.1万】(粗体黑)次浏览
    ts_s = _fmt_ts(data.created_timestamp)
    mx = 16
    if ts_s:
        mx += c.text_top(mx, y_mb + 16, ts_s, 14, pal["muted"])
        mx += c.text_top(mx, y_mb + 16, "  ·  ", 14, pal["muted"])
    if data.views is not None:
        v_num = fmt_compact(data.views)
        mx += c.text_top(mx, y_mb + 16, v_num, 14, pal["text"], bold=True)
        c.text_top(mx, y_mb + 16, " 次浏览", 14, pal["muted"])
    y_bar = y_mb + 53
    return c.action_bar_outline(data, y_bar, preset="detail")


# ---------------- 2. 楼中楼时间线（每层回复 handle 后带时间） ----------------


def draw_thread_timeline(
    c: NativeXCanvas,
    ladder: list[tuple[str, TweetData]],
    *,
    text_mode: str = "both",
    media_map: dict[str, list[Path]] | None = None,
    inline_media: bool = True,
    avatar_paths: dict[str, Path] | None = None,
    max_height_px: int = 12000,
) -> float:
    pal = c.pal
    c.icon("back_arrow", 10, 15, 22, pal["text"])
    c.text_center(BASE_W / 2, 19, "发帖", 16, pal["text"], bold=True)

    y = 66
    av_positions: list[tuple[float, float]] = []
    for idx, (_tag, d) in enumerate(ladder):
        is_top = idx == 0
        av_top = y
        av_positions.append((av_top, av_top + 40))
        av_p = avatar_paths.get(d.author_avatar) if avatar_paths else None
        c.avatar(av_p, d.author_name or d.author_screen_name, 14, av_top, 40)

        rx = 62
        draw_name_handle_date(
            c, d, rx, av_top + 7, BASE_W - 48 if is_top else BASE_W - 16, name_size=14.5, show_date=True
        )
        if is_top:
            c.icon("x_logo", BASE_W - 32, av_top + 6, 20, pal["text"])

        y_body_top = av_top + 30
        if d.skip_reason:
            c.text_top(rx, y_body_top, "该楼层已按过滤规则跳过", 14, pal["muted"])
            y_after = y_body_top + 26
        else:
            main_txt, trans_txt = _pick_texts(d, text_mode)
            if d.translation_text:
                y_body_top = c.translation_source_label(rx, y_body_top - 3, d) + 2
            if main_txt:
                y_body_end = c.paragraph(
                    rx, y_body_top, main_txt, 15.5, pal["text"], BASE_W - rx - 18, pitch=22, max_lines=20
                )
                y_after = y_body_end + 8
            else:
                y_after = y_body_top + 4
            if trans_txt and trans_txt != main_txt:
                y_trans_end = c.paragraph(
                    rx, y_after, trans_txt, 15, pal["text"], BASE_W - rx - 18, pitch=21, max_lines=20
                )
                y_after = y_trans_end + 8

            if d.quote_text or d.quote_id or d.quote_url:
                qy0 = y_after + 10
                qtxt = d.quote_text or (d.quote_url or "")
                q_lines = c.wrap_lines(qtxt, 14, BASE_W - rx - 36, max_lines=8)
                qh = 34 + len(q_lines) * 21 + 16
                x0q, x1q = rx - 1, BASE_W - 14
                c.draw.rounded_rectangle(
                    [S(x0q), S(qy0), S(x1q), S(qy0 + qh)], radius=S(15), outline=pal["border"], width=max(1, S(0.8))
                )
                c.text_top(x0q + 14, qy0 + 12, "引用推文", 12.5, pal["muted"], bold=True)
                c.paragraph(x0q + 14, qy0 + 34, qtxt, 14, pal["text"], x1q - x0q - 28, pitch=21, max_lines=8)
                y_after = qy0 + qh + 8

            mp, mflags = _local_media_for(d, media_map, inline_media)
            if mp and not d.skip_reason:
                y_mb = c.media_grid(
                    mp,
                    rx - 1,
                    max(y_after + 6, 141 if (is_top and not d.translation_text) else y_after + 4),
                    BASE_W - 14,
                    video_flags=mflags,
                )
                y_after = y_mb + 18

        y_bar = y_after + 10
        c.action_bar_outline(d, y_bar, x_positions=(62, 205, 348, 496, 564), preset="feed")
        # 楼与楼之间只留呼吸留白，不画任何横向分割线（避免与左侧竖线交叉成多余横线/十字线）
        y_next = y_bar + 34
        y = y_next

    # 时间线引导线：只画在相邻两层头像之间的空隙里（不穿过头像、不延伸到最后一楼头像下方产生悬空尾巴）
    guide_color = pal.get("guide_line", pal["border"])
    guide_w = S(2.5)
    # 注意：在线条绘制时再次覆盖头像（先画线、后贴头像），使引导线严丝合缝地从头像底部连到下一枚头像顶部
    for i in range(len(av_positions) - 1):
        y0_l, y1_l = av_positions[i][1] - 3, av_positions[i + 1][0] + 3
        if y1_l > y0_l:
            c.draw.line([(S(34), S(y0_l)), (S(34), S(y1_l))], fill=guide_color, width=guide_w)
    # 重新贴一遍头像盖住引导线端头（保证端头完全收在圆头像底下，没有任何突出毛刺）
    for idx, (_tag, d) in enumerate(ladder):
        if idx < len(av_positions):
            av_p = avatar_paths.get(d.author_avatar) if avatar_paths else None
            c.avatar(av_p, d.author_name or d.author_screen_name, 14, av_positions[idx][0], 40)
    return y


# ---------------- 3. 搜索结果页 ----------------


def draw_search_page(
    c: NativeXCanvas,
    results: list[tuple[TweetData, str]],
    *,
    keyword: str = "",
    text_mode: str = "both",
    media_map: dict[str, list[Path]] | None = None,
    inline_media: bool = True,
    avatar_paths: dict[str, Path] | None = None,
) -> float:
    """1:1 还原 search 截图：黑色贴左边缘选中条（实测原图 y=105..107 为纯黑 x=3..121）、顶部搜索框动态显示 keyword、结果带日期。"""
    pal = c.pal
    c.icon("back_arrow", 10, 21, 22, pal["text"])
    x0, y0, x1, y1 = 54, 14, 548, 53
    c.draw.rounded_rectangle([S(x0), S(y0), S(x1), S(y1)], radius=S(20), fill=pal["search_bg"])
    c.icon("search", x0 + 16, y0 + 11, 18, pal["muted"])
    kw_disp = (keyword or "搜索").strip()
    max_kw_w = (x1 - x0) - 64
    while kw_disp and c.text_width(kw_disp, 15) > max_kw_w:
        kw_disp = kw_disp[:-2]
    c.text_top(x0 + 42, y0 + 12, kw_disp, 15, pal["text"], bold=True)

    tabs = ["热门", "最新", "用户", "媒体", "列表"]
    for i, label in enumerate(tabs):
        cx = i * 120 + 60
        active = i == 0
        c.text_center(cx, 75, label, 14.5, pal["text"] if active else pal["muted"], bold=active)
    # 原图该选中条为纯黑且贴左边缘：x=0..120, y=104..108
    c.draw.rectangle([0, S(104), S(120), S(108)], fill=pal["tab_bar"])
    c.line_h(108, pal["border"])

    y = 120
    for idx, (d, _hit) in enumerate(results):
        av_top = y
        av_p = avatar_paths.get(d.author_avatar) if avatar_paths else None
        c.avatar(av_p, d.author_name or d.author_screen_name, 14, av_top, 40)
        draw_name_handle_date(
            c, d, 68, av_top + 5, BASE_W - 46 if idx == 0 else BASE_W - 16, name_size=14.5, show_date=True
        )
        if idx == 0:
            c.icon("x_logo", BASE_W - 32, av_top + 5, 20, pal["text"])
        main_txt, trans_txt = _pick_texts(d, text_mode)
        y_cursor = av_top + 30
        if d.translation_text:
            y_cursor = c.translation_source_label(68, y_cursor - 3, d) + 2
        if main_txt:
            y_cursor = (
                c.paragraph(68, y_cursor, main_txt, 15, pal["text"], BASE_W - 68 - 18, pitch=21, max_lines=14) + 12
            )
        if trans_txt and trans_txt != main_txt:
            y_cursor = (
                c.paragraph(68, y_cursor, trans_txt, 14.5, pal["text"], BASE_W - 68 - 18, pitch=20, max_lines=14) + 12
            )
        mp, mflags = _local_media_for(d, media_map, inline_media)
        if mp:
            y_cursor = c.media_grid(mp, 64, y_cursor, BASE_W - 20, video_flags=mflags) + 14
        c.action_bar_outline(d, y_cursor, x_positions=(64, 208, 352, 498, 564), preset="feed")
        y = y_cursor + 32
        c.line_h(y - 8, pal["subtle_border"])
        y += 10
    return y


# ---------------- 4. 个人主页（part1 + part2 无缝拼接） ----------------


def draw_profile_page(
    c: NativeXCanvas,
    profile: ProfileData,
    recent: list[TweetData],
    *,
    text_mode: str = "both",
    post_count: int = 3,
    banner_path: Path | None = None,
    avatar_path: Path | None = None,
    media_map: dict[str, list[Path]] | None = None,
    inline_media: bool = True,
    followed_by_text: str = "",
    avatar_paths: dict[str, Path] | None = None,
) -> float:
    pal = c.pal
    c.icon("back_arrow", 12, 14, 22, pal["text"])
    c.text_top(48, 16, (profile.name or profile.handle)[:26], 18, pal["name_text"], bold=True)
    st_s = (fmt_int_comma(profile.statuses) + " 帖子") if profile.statuses is not None else "帖子"
    c.text_top(48, 39, st_s, 12.5, pal["muted"])
    c.icon("search", BASE_W - 64, 18, 20, pal["text"])
    c.icon("dots", BASE_W - 32, 18, 20, pal["text"])

    # Banner 背景图：铺满全宽 y=50..222（高度 172），使用 cover 居中裁切
    by0, bh = 50, 190
    bim = load_image_safe(banner_path) if banner_path else None
    if bim is not None and bim.width > 2 and bim.height > 2:
        tw, th = CANVAS_W, S(bh)
        sc = max(tw / bim.width, th / bim.height)
        rs = bim.convert("RGBA").resize(
            (max(1, round(bim.width * sc)), max(1, round(bim.height * sc))), Image.Resampling.LANCZOS
        )
        lc, tc = (rs.width - tw) // 2, (rs.height - th) // 2
        c.image.paste(rs.crop((lc, tc, lc + tw, tc + th)), (0, S(by0)))
    else:
        # 下载失败时才用默认 Banner 色（浅蓝灰），不再用纯白让用户误以为没画
        c.draw.rectangle([0, S(by0), CANVAS_W - 1, S(by0 + bh)], fill=pal["banner_fallback"])

    av_x, av_y, av_d = 22, 204, 128
    c.avatar(avatar_path, profile.name or profile.handle, av_x, av_y, av_d, ring=4)

    y_name = av_y + av_d + 22
    name_s = clean_card_text(profile.name or profile.handle)
    c.text_top(18, y_name, name_s[:30], 20, pal["name_text"], bold=True)
    nx = 18 + c.text_width(name_s[:30], 20, True) + 6
    if profile.verified:
        c.verified_badge(nx, y_name + 1, 20, "individual")
    c.text_top(18, y_name + 25, f"@{profile.handle}", 14, pal["muted"])

    y = y_name + 54
    if profile.description:
        y = c.paragraph(18, y, profile.description, 14.5, pal["text"], BASE_W - 36, pitch=24, max_lines=8) + 12

    mx, my = 18, y

    def _mi(icon_name: str, txt: str, color: str) -> None:
        nonlocal mx
        if not txt or mx > BASE_W - 90:
            return
        if icon_name:
            c.icon(icon_name, mx, my - 1, 15, pal["muted"])
            mx += 20
        c.text_top(mx, my, txt[:24], 13.5, color)
        mx += c.text_width(txt[:24], 13.5) + 14

    if profile.location:
        _mi("location", profile.location, pal["muted"])
    if profile.website:
        _ws = str(profile.website)
        _mi("link", _ws.replace("https://", "").replace("http://", ""), pal["link"])
    joined = ""
    if profile.joined:
        try:
            yy, mm, _ = str(profile.joined)[:10].split("-")
            joined = f"{yy}年{int(mm)}月"
        except Exception:
            joined = str(profile.joined)[:12]
    if joined:
        _mi("calendar", f"加入于 {joined}", pal["muted"])
    y = my + 28

    following_s, followers_s = fmt_int_comma(profile.following or 0), fmt_int_comma(profile.followers or 0)
    c.text_top(18, y, following_s, 14.5, pal["name_text"], bold=True)
    fx = 18 + c.text_width(following_s, 14.5, True) + 5
    c.text_top(fx, y, "正在关注", 14, pal["muted"])
    fx2 = fx + 56
    c.text_top(fx2, y, followers_s, 14.5, pal["name_text"], bold=True)
    fx3 = fx2 + c.text_width(followers_s, 14.5, True) + 5
    c.text_top(fx3, y, "关注者", 14, pal["muted"])
    y += 28
    if followed_by_text:
        c.text_top(18, y, followed_by_text[:52], 13, pal["muted"])
        y += 24

    # ---- 私信 / 关注 两个胶囊按钮直接占满整行（左右边距 18，两按钮均分中间剩余宽度） ----
    y += 4
    btn_h, gap_b = 40, 12
    total_btn_w = BASE_W - 36
    btn_w = (total_btn_w - gap_b) / 2
    b1_x, b2_x = 18, 18 + btn_w + gap_b
    c.draw.rounded_rectangle(
        [S(b1_x), S(y), S(b1_x + btn_w), S(y + btn_h)],
        radius=S(20),
        fill=pal["bg"],
        outline=pal["btn_outline"],
        width=max(1, S(1)),
    )
    c.text_center(b1_x + btn_w / 2, y + 11.5, "私信", 14.5, pal["name_text"], bold=True)
    c.draw.rounded_rectangle([S(b2_x), S(y), S(b2_x + btn_w), S(y + btn_h)], radius=S(20), fill=pal["pill_bg"])
    c.text_center(b2_x + btn_w / 2, y + 11.5, "关注", 14.5, pal["pill_fg"], bold=True)
    y += btn_h + 8

    # ---- Tab 栏：帖子 回复 转帖 媒体 ----
    tabs = ["帖子", "回复", "转帖", "媒体"]
    tab_y = y
    for i, label in enumerate(tabs):
        cx = i * 150 + 75
        c.text_center(cx, tab_y + 16, label, 15, pal["name_text"] if i == 0 else pal["muted"], bold=(i == 0))
    c.draw.rounded_rectangle([S(75 - 25), S(tab_y + 41), S(75 + 25), S(tab_y + 45)], radius=S(2), fill=pal["blue"])
    c.line_h(tab_y + 46, pal["border"])
    y = tab_y + 58

    # ---- 推文列表：仅在真实置顶（data.is_pinned=True）时画「已置顶」，无置顶则不画该行 ----
    n = min(max(0, post_count), len(recent))
    for idx in range(n):
        d = recent[idx]
        if getattr(d, "is_pinned", False):
            c.icon("pin", 28, y - 2, 14, pal["muted"])
            c.text_top(48, y - 1, "已置顶", 12.5, pal["muted"])
            y += 24
        av_p = avatar_paths.get(d.author_avatar) if avatar_paths else None
        c.avatar(av_p, d.author_name or d.author_screen_name, 12, y, 40)
        draw_name_handle_date(c, d, 62, y + 4, BASE_W - 46, name_size=14.5, show_date=True)
        c.icon("x_logo", BASE_W - 32, y + 3, 18, pal["text"])
        main_txt, trans_txt = _pick_texts(d, text_mode)
        y_cur = y + 28
        if d.translation_text:
            y_cur = c.translation_source_label(62, y_cur - 2, d) + 1
        if main_txt:
            y_cur = c.paragraph(62, y_cur, main_txt, 15, pal["text"], BASE_W - 62 - 18, pitch=21.5, max_lines=14) + 10
        if trans_txt and trans_txt != main_txt:
            y_cur = (
                c.paragraph(62, y_cur, trans_txt, 14.5, pal["text"], BASE_W - 62 - 18, pitch=20.5, max_lines=14) + 10
            )
        mp, mflags = _local_media_for(d, media_map, inline_media)
        if mp:
            y_cur = c.media_grid(mp, 62, y_cur + 4, BASE_W - 16, video_flags=mflags) + 16
        c.action_bar_outline(d, y_cur, x_positions=(62, 207, 352, 498, 564), preset="feed")
        y = y_cur + 30
        c.line_h(y, pal["subtle_border"])
        y += 12
    return y


__all__ = [
    "BASE_W",
    "SCALE",
    "CANVAS_W",
    "PALETTE",
    "get_palette",
    "NativeXCanvas",
    "draw_post_detail",
    "draw_thread_timeline",
    "draw_search_page",
    "draw_profile_page",
    "fmt_compact",
    "fmt_int_comma",
    "fmt_timeline_date",
    "LANG_ZH_NAMES",
]
