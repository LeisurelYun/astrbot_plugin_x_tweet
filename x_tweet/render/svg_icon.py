# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""轻量 SVG path 解析与超采样光栅化（纯 Pillow，不依赖 cairosvg / resvg / Playwright）。

支持官方 X 图标常用的 M/L/H/V/C/S/Q/A/Z 及相对指令；曲线展平为折线后用偶奇规则扫描线填充
（正确处理 X Logo 和心形内部的镂空孔洞）。
"""

from __future__ import annotations

import re
from functools import lru_cache

from PIL import Image, ImageDraw

_TOKEN_RE = re.compile(r"[MmLlHhVvCcSsQqAaZz]|[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?")


def _num_list(args: list[str], idx: int, count: int) -> tuple[list[float], int]:
    vals = [float(args[idx + k]) for k in range(count)]
    return vals, idx + count


def parse_svg_path(d: str) -> list[list[tuple[float, float]]]:
    """将 SVG d 字符串解析为若干条闭合/开放子路径（坐标列表）。"""
    tokens = _TOKEN_RE.findall(d or "")
    subpaths: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    i = 0
    cmd = "M"
    cx = cy = 0.0
    sx = sy = 0.0
    prev_cubic_ctrl: tuple[float, float] | None = None

    def _flush() -> None:
        nonlocal cur
        if len(cur) >= 2:
            subpaths.append(cur)
        cur = []

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok
            i += 1
        rel = cmd.islower()
        C = cmd.upper()
        if C == "M":
            vals, i = _num_list(tokens, i, 2)
            if rel:
                cx += vals[0]
                cy += vals[1]
            else:
                cx, cy = vals[0], vals[1]
            _flush()
            sx, sy = cx, cy
            cur.append((cx, cy))
            cmd = "l" if rel else "L"
            prev_cubic_ctrl = None
        elif C == "L":
            vals, i = _num_list(tokens, i, 2)
            cx = cx + vals[0] if rel else vals[0]
            cy = cy + vals[1] if rel else vals[1]
            cur.append((cx, cy))
            prev_cubic_ctrl = None
        elif C == "H":
            vals, i = _num_list(tokens, i, 1)
            cx = cx + vals[0] if rel else vals[0]
            cur.append((cx, cy))
            prev_cubic_ctrl = None
        elif C == "V":
            vals, i = _num_list(tokens, i, 1)
            cy = cy + vals[0] if rel else vals[0]
            cur.append((cx, cy))
            prev_cubic_ctrl = None
        elif C == "C":
            vals, i = _num_list(tokens, i, 6)
            x1, y1, x2, y2, x, y = vals
            if rel:
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            for step in range(1, 13):
                t = step / 12.0
                mt = 1.0 - t
                px = mt**3 * cx + 3 * mt**2 * t * x1 + 3 * mt * t**2 * x2 + t**3 * x
                py = mt**3 * cy + 3 * mt**2 * t * y1 + 3 * mt * t**2 * y2 + t**3 * y
                cur.append((px, py))
            cx, cy = x, y
            prev_cubic_ctrl = (x2, y2)
        elif C == "S":
            vals, i = _num_list(tokens, i, 4)
            x2, y2, x, y = vals
            if prev_cubic_ctrl is not None:
                x1, y1 = 2 * cx - prev_cubic_ctrl[0], 2 * cy - prev_cubic_ctrl[1]
            else:
                x1, y1 = cx, cy
            if rel:
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            for step in range(1, 13):
                t = step / 12.0
                mt = 1.0 - t
                px = mt**3 * cx + 3 * mt**2 * t * x1 + 3 * mt * t**2 * x2 + t**3 * x
                py = mt**3 * cy + 3 * mt**2 * t * y1 + 3 * mt * t**2 * y2 + t**3 * y
                cur.append((px, py))
            cx, cy = x, y
            prev_cubic_ctrl = (x2, y2)
        elif C == "Q":
            vals, i = _num_list(tokens, i, 4)
            x1, y1, x, y = vals
            if rel:
                x1 += cx
                y1 += cy
                x += cx
                y += cy
            for step in range(1, 9):
                t = step / 8.0
                mt = 1.0 - t
                px = mt**2 * cx + 2 * mt * t * x1 + t**2 * x
                py = mt**2 * cy + 2 * mt * t * y1 + t**2 * y
                cur.append((px, py))
            cx, cy = x, y
            prev_cubic_ctrl = None
        elif C == "A":
            vals, i = _num_list(tokens, i, 7)
            rx, ry, _rot, _large, _sweep, x, y = vals
            if rel:
                x += cx
                y += cy
            # Approximate elliptical arc by straight subdivided line to endpoint
            steps = 8
            for step in range(1, steps + 1):
                t = step / steps
                cur.append((cx + (x - cx) * t, cy + (y - cy) * t))
            cx, cy = x, y
            prev_cubic_ctrl = None
        elif C == "Z":
            if cur and (abs(cur[-1][0] - sx) > 1e-6 or abs(cur[-1][1] - sy) > 1e-6):
                cur.append((sx, sy))
            _flush()
            cx, cy = sx, sy
            prev_cubic_ctrl = None
        else:
            i += 1
    _flush()
    return subpaths


@lru_cache(maxsize=1024)
def render_svg_icon(d: str, size_px: int, color_hex: str, supersample: int = 4, mode: str = "fill") -> Image.Image:
    """将 24x24 viewBox 的 SVG path 渲染为指定像素大小的 RGBA 图标（支持孔洞）。"""
    size_px = max(1, int(size_px))
    ss = max(1, int(supersample))
    hi = size_px * ss
    # rasterize each subpath into own mask then combine with XOR (even-odd fill rule for holes)
    combined = Image.new("L", (hi, hi), 0)
    scale = hi / 24.0
    paths = parse_svg_path(d)
    from PIL import ImageChops

    if mode == "stroke":
        mask = Image.new("L", (hi, hi), 0)
        mdraw = ImageDraw.Draw(mask)
        stroke_w = max(2, int(hi / 24.0 * 1.75))
        for poly in paths:
            if len(poly) < 2:
                continue
            pts = [(x * scale, y * scale) for x, y in poly]
            mdraw.line(pts, fill=255, width=stroke_w, joint="curve")
        combined = mask
    else:
        for poly in paths:
            if len(poly) < 3:
                continue
            mask = Image.new("L", (hi, hi), 0)
            mdraw = ImageDraw.Draw(mask)
            pts = [(x * scale, y * scale) for x, y in poly]
            mdraw.polygon(pts, fill=255)
            combined = ImageChops.difference(combined, mask)
    out = Image.new("RGBA", (hi, hi), color_hex)
    out.putalpha(combined)
    if ss > 1:
        out = out.resize((size_px, size_px), Image.Resampling.LANCZOS)
    return out


def paste_icon(
    canvas: Image.Image, name: str, x: int, y: int, size_px: int, color_hex: str, mode: str = "fill"
) -> None:
    from .svg_icons import ICONS

    d = ICONS.get(name)
    if not d:
        return
    icon = render_svg_icon(d, int(round(size_px)), color_hex, mode=mode)
    canvas.alpha_composite(icon, (int(round(x)), int(round(y))))


__all__ = ["parse_svg_path", "render_svg_icon", "paste_icon"]
