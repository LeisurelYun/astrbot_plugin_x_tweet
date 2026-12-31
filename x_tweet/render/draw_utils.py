# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""Pillow 绘图原语：坐标缩放、支持彩色 emoji 混排的文本折行与分段测量。"""

from __future__ import annotations

import os
import re
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFile, ImageFont

from .fonts import get_font

ImageFile.LOAD_TRUNCATED_IMAGES = True
Image.MAX_IMAGE_PIXELS = 200_000_000

SCALE = 2

_EMOJI_FONT_CANDIDATES = (
    "C:/Windows/Fonts/seguiemj.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    os.path.expanduser("~/.fonts/NotoColorEmoji.ttf"),
    os.path.expanduser("~/.local/share/fonts/NotoColorEmoji.ttf"),
)
_emoji_cache: dict[int, ImageFont.ImageFont | None] = {}
_text_emoji_font_cache: dict[tuple[int, str], ImageFont.ImageFont] = {}


def get_emoji_font(size_px: int) -> ImageFont.ImageFont | None:
    sz = max(8, int(size_px))
    if sz in _emoji_cache:
        return _emoji_cache[sz]
    for p in _EMOJI_FONT_CANDIDATES:
        if p and os.path.exists(p):
            try:
                f = ImageFont.truetype(p, sz)
                _emoji_cache[sz] = f
                return f
            except OSError:
                continue
    _emoji_cache[sz] = None
    return None


def is_emoji_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x1F1E6 <= cp <= 0x1F1FF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or cp in (0x2764, 0x2763, 0xFE0F, 0x200D, 0x20E3, 0x2B50, 0x2B55, 0x2705, 0x274C, 0x2728)
    )


def is_emoji_token(tok: str) -> bool:
    """判断一个 token（英文单词或单个/一组 emoji 簇）是否主要由 emoji 构成。"""
    core = [c for c in tok if c not in ("\ufe0f", "\u200d") and ord(c) >= 32]
    if not core:
        return False
    return sum(1 for c in core if is_emoji_char(c)) >= max(1, len(core) // 2)


def clean_card_text(text: object) -> str:
    """保留 emoji（交给彩色 emoji 字体绘制），只过滤不可见零宽符与私有区字符（防豆腐块）。"""
    if text is None:
        return ""
    s = str(text).replace("\u200b", "").replace("\ufeff", "")
    out: list[str] = []
    for ch in s:
        o = ord(ch)
        if ch in ("\n", "\t"):
            out.append(ch)
        elif o >= 32 and not (0xE000 <= o <= 0xF8FF):
            out.append(ch)
    return "".join(out).strip()


def measure(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> float:
    """混排宽度测量：普通文本用 font，emoji 段用 emoji 字体宽度（按视觉宽度近似）。"""
    if not text:
        return 0.0
    ef = get_emoji_font(int(getattr(font, "size", 24)))
    if ef is None or not any(is_emoji_char(c) for c in text):
        return draw.textlength(text, font=font)
    # 将 emoji 簇合并测量：把相邻 is_emoji_char 的连续字符作为一组
    total = 0.0
    cur = ""
    cur_e = False
    for ch in text:
        e = is_emoji_char(ch)
        if not cur:
            cur, cur_e = ch, e
        elif e == cur_e or (e and ch in ("\ufe0f", "\u200d")):
            cur += ch
        else:
            total += _run_w(draw, cur, font, ef, cur_e)
            cur, cur_e = ch, e
    if cur:
        total += _run_w(draw, cur, font, ef, cur_e)
    return total


def _run_w(draw: ImageDraw.ImageDraw, s: str, font, ef, is_e: bool) -> float:
    if not is_e or ef is None:
        return draw.textlength(s, font=font)
    sz = float(getattr(ef, "size", 24))
    # 统计不含 ZWJ 序列修饰符的独立 emoji 字符数（简化按主要码点数）
    base_cnt = sum(1 for c in s if is_emoji_char(c) and ord(c) not in (0xFE0F, 0x200D))
    return max(sz * 0.92, base_cnt * sz * 1.05)


def wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width_px: int,
    *,
    max_lines: int | None = None,
    max_chars: int = 4000,
) -> list[str]:
    clean = clean_card_text(text)[:max_chars]
    if not clean:
        return []
    lines: list[str] = []
    for para in clean.split("\n"):
        para = para.strip()
        if not para:
            lines.append("")
            continue
        cur = ""
        # token 切分：保留连续 emoji+修饰符为单个 token（保证 ZWJ 组合不被拆散）
        tokens = re.findall(
            r"[A-Za-z0-9_]+(?:[.:/#@_-][A-Za-z0-9_]+)*\s*|\s+|(?:[\U0001f000-\U0001faff\U00002600-\U000027bf][\U0000fe0f\U0000200d\U0001f3fb-\U0001f3ff]*)|.",
            para,
        )
        for tok in tokens:
            cand = cur + tok
            if measure(draw, cand, font) <= max_width_px:
                cur = cand
            else:
                if cur.strip():
                    lines.append(cur.rstrip())
                if measure(draw, tok.strip(), font) > max_width_px:
                    piece = ""
                    for ch in tok.strip():
                        if measure(draw, piece + ch, font) <= max_width_px:
                            piece += ch
                        else:
                            if piece:
                                lines.append(piece)
                            piece = ch
                    cur = piece
                else:
                    cur = tok.lstrip()
            if max_lines is not None and len(lines) > max_lines + 6:
                break
        if cur.strip() or not para.strip():
            lines.append(cur.rstrip())
    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1].rstrip()
        while last and measure(draw, last + "…", font) > max_width_px:
            last = last[:-1]
        lines[-1] = (last + "…") if last else "…"
    return lines


def round_rect_mask(w: int, h: int, radius: int) -> Image.Image:
    m = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(m)
    d.rounded_rectangle([0, 0, max(0, w - 1), max(0, h - 1)], radius=radius, fill=255)
    return m


def circle_mask(size: int) -> Image.Image:
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).ellipse([0, 0, size - 1, size - 1], fill=255)
    return m


def load_image_safe(path_or_bytes: Path | str | bytes | None) -> Image.Image | None:
    if not path_or_bytes:
        return None
    try:
        if isinstance(path_or_bytes, bytes):
            im = Image.open(BytesIO(path_or_bytes))
        else:
            im = Image.open(str(path_or_bytes))
        im.load()
        return im.convert("RGBA")
    except Exception:
        return None


def fit_cover(im: Image.Image, target_w: int, target_h: int, radius: int = 0) -> Image.Image:
    """居中裁切填满目标尺寸。"""
    w, h = im.size
    scale = max(target_w / max(1, w), target_h / max(1, h))
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    resized = im.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - target_w) // 2
    top = (nh - target_h) // 2
    cropped = resized.crop((left, top, left + target_w, top + target_h))
    out = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    if radius > 0:
        out.paste(cropped, (0, 0), round_rect_mask(target_w, target_h, radius))
    else:
        out.paste(cropped, (0, 0), circle_mask(target_w))
    return out


def draw_avatar(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    avatar_img: Image.Image | None,
    x: int,
    y: int,
    size: int,
    theme: dict,
    placeholder_name: str = "",
) -> None:
    if avatar_img is not None and avatar_img.width > 0:
        av = fit_cover(avatar_img, size, size, 0)
        canvas.paste(av, (x, y), av)
        return
    # 占位：柔和底色圆 + 首字母
    bg = theme.get("chip", "#eff3f4")
    fg = theme.get("muted", "#536471")
    draw.ellipse([x, y, x + size - 1, y + size - 1], fill=bg)
    ch = (placeholder_name.strip()[:1] or "X").upper()
    f = get_font(int(size * 0.42), True)
    tw = measure(draw, ch, f)
    draw.text((x + size / 2 - tw / 2, y + size / 2), ch, font=f, fill=fg, anchor="lm")


def draw_badge(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, vtype: str = "individual") -> None:
    color = {"business": "#e2b719", "government": "#829aab"}.get(vtype, "#1d9bf0")
    # 八角星章：外圆 + 两个小方框叠出徽章感，中间白色对勾
    cx, cy = x + size / 2, y + size / 2
    r = size / 2
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
    draw.regular_polygon((cx, cy, int(r)), 6, rotation=30, fill=color)
    w = max(2, int(size * 0.13))
    pts = [
        (cx - size * 0.20, cy + size * 0.01),
        (cx - size * 0.05, cy + size * 0.17),
        (cx + size * 0.23, cy - size * 0.16),
    ]
    draw.line(pts, fill="#ffffff", width=w, joint="curve")


def draw_x_logo(draw: ImageDraw.ImageDraw, cx: int, cy: int, size: int, color: str) -> None:
    """用两条粗线画 X 标志，绝不依赖字体特殊字符。"""
    r = size * 0.44
    w = max(2, int(size * 0.13))
    draw.line([(cx - r, cy - r), (cx + r, cy + r)], fill=color, width=w)
    draw.line([(cx - r, cy + r), (cx + r, cy - r)], fill=color, width=w)


def draw_stat_icon(draw: ImageDraw.ImageDraw, kind: str, x: float, y: float, s: int, color: str) -> None:
    """原语绘制互动栏图标：reply / retweet / like / views。"""
    x, y = float(x), float(y)
    if kind == "reply":
        # 气泡轮廓 + 小尾巴
        draw.rounded_rectangle(
            [x, y + s * 0.06, x + s * 0.9, y + s * 0.82],
            radius=max(2, int(s * 0.24)),
            outline=color,
            width=max(2, int(s * 0.11)),
        )
        draw.polygon(
            [(x + s * 0.12, y + s * 0.72), (x + s * 0.12, y + s * 1.02), (x + s * 0.36, y + s * 0.80)], fill=color
        )
    elif kind == "retweet":
        w = max(2, int(s * 0.12))
        # 上右箭头与下左箭头
        draw.line(
            [(x + s * 0.08, y + s * 0.46), (x + s * 0.08, y + s * 0.14), (x + s * 0.72, y + s * 0.14)],
            fill=color,
            width=w,
        )
        draw.polygon([(x + s * 0.68, y), (x + s * 0.98, y + s * 0.15), (x + s * 0.68, y + s * 0.30)], fill=color)
        draw.line(
            [(x + s * 0.92, y + s * 0.50), (x + s * 0.92, y + s * 0.84), (x + s * 0.28, y + s * 0.84)],
            fill=color,
            width=w,
        )
        draw.polygon(
            [(x + s * 0.32, y + s * 0.68), (x + s * 0.02, y + s * 0.84), (x + s * 0.32, y + s * 1.0)], fill=color
        )
    elif kind == "like":
        # 心形：两个圆 + 下方多边形（填充）
        r = s * 0.25
        left_cx, right_cx = x + s * 0.26, x + s * 0.68
        cy = y + s * 0.36
        draw.ellipse([left_cx - r, cy - r, left_cx + r, cy + r], fill=color)
        draw.ellipse([right_cx - r, cy - r, right_cx + r, cy + r], fill=color)
        draw.polygon(
            [(x + s * 0.02, y + s * 0.36), (x + s * 0.92, y + s * 0.36), (x + s * 0.47, y + s * 0.92)], fill=color
        )
    elif kind == "views":
        # 四根柱子递增
        w = max(2, int(s * 0.14))
        hs = [0.35, 0.58, 0.80, 1.0]
        for i, hf in enumerate(hs):
            bx = x + s * 0.06 + i * (s * 0.24)
            draw.rectangle([bx, y + s - s * hf, bx + w, y + s], fill=color)


__all__ = [
    "SCALE",
    "px",
    "clean_card_text",
    "wrap_text",
    "measure",
    "load_image_safe",
    "fit_cover",
    "draw_avatar",
    "draw_badge",
    "draw_x_logo",
    "draw_stat_icon",
]


def px(v: float) -> int:
    return int(round(v * SCALE))


def draw_mixed_text(
    draw: ImageDraw.ImageDraw,
    x_px: int,
    y_ink_top_px: int,
    text: str,
    font: ImageFont.ImageFont,
    fill: str,
) -> float:
    """分段绘制文本（普通段用 text 字体，emoji 段用彩色 emoji 字体 embedded_color=True），返回末尾 x（px）。"""
    if not text:
        return float(x_px)
    size = int(getattr(font, "size", 24))
    ef = get_emoji_font(size)
    cx = float(x_px)
    # 先分组连续同类型段
    runs: list[tuple[bool, str]] = []
    for ch in text:
        e = is_emoji_char(ch)
        if runs and runs[-1][0] == e:
            runs[-1] = (e, runs[-1][1] + ch)
        else:
            runs.append((e, ch))
    for is_e, seg in runs:
        if not seg:
            continue
        if not is_e or ef is None:
            bb = draw.textbbox((0, 0), seg, font=font)
            draw.text((int(round(cx)) - bb[0], int(round(y_ink_top_px)) - bb[1]), seg, font=font, fill=fill)
            cx += draw.textlength(seg, font=font)
        else:
            # 彩色 emoji：embedded_color=True 直接画到目标 RGBA 图像上
            # 为避免 bbox 偏移，先用 emoji font 计算墨迹偏移
            bb = ef.getbbox(seg)
            # emoji 墨迹通常在基线偏下，使用 ink top 对齐：顶对齐于 y_ink_top_px - 1
            # Pillow 对 embedded_color 在普通 RGB 画布不支持 alpha 合成，需要画布带 RGBA 模式
            if draw._image.mode == "RGBA":
                tmp = Image.new("RGBA", draw._image.size, (0, 0, 0, 0))
                td = ImageDraw.Draw(tmp)
                try:
                    td.text(
                        (int(round(cx)) - bb[0], int(round(y_ink_top_px - 2)) - bb[1]),
                        seg,
                        font=ef,
                        embedded_color=True,
                    )
                except Exception:
                    td.text((int(round(cx)), int(round(y_ink_top_px))), seg, font=ef)
                draw._image.alpha_composite(tmp)
            else:
                draw.text((int(round(cx)), int(round(y_ink_top_px))), seg, font=ef, fill=fill)
            cx += _run_w(draw, seg, font, ef, True)
    return cx


__all__ = [
    "SCALE",
    "px",
    "clean_card_text",
    "wrap_text",
    "measure",
    "draw_mixed_text",
    "is_emoji_char",
    "get_emoji_font",
    "round_rect_mask",
    "circle_mask",
    "load_image_safe",
    "fit_cover",
]
