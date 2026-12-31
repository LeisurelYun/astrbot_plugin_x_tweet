# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""跨平台字体解析（显式配置 → 已知路径 → 系统目录扫描），带缓存。"""

from __future__ import annotations

from pathlib import Path

from PIL import ImageFont

_REGULAR_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyh.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
_BOLD_CANDIDATES = [
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/msyhbd.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def _safe_home_subdirs() -> tuple[str, str]:
    try:
        h = Path.home()
        return str(h / ".fonts"), str(h / "Library/Fonts")
    except RuntimeError:
        return "/nonexistent", "/nonexistent"


_H1, _H2 = _safe_home_subdirs()
_SCAN_DIRS = (
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    "C:/Windows/Fonts",
    _H1,
    _H2,
)
_resolved_paths: dict[bool, str] = {}
_font_cache: dict[tuple[int, bool, str], ImageFont.ImageFont] = {}


def _scan_for_cjk(bold: bool) -> str | None:
    for d in _SCAN_DIRS:
        root = Path(d)
        if not root.exists():
            continue
        try:
            files = [p for p in root.rglob("*") if p.suffix.lower() in (".ttf", ".ttc", ".otf")]
        except OSError:
            continue
        scored: list[tuple[int, str]] = []
        for p in files:
            name = p.name.lower()
            is_bold_name = ("bold" in name or "bd" in name) and "semibold" not in name
            score = 0
            if "noto" in name and "cjk" in name:
                score = 100 if (bold and is_bold_name) or (not bold and "regular" in name) else 70
            elif "sourcehan" in name:
                score = 80
            elif "msyh" in name:
                score = 90 if (bold == is_bold_name) else 40
            elif "wqy" in name or "droid" in name:
                score = 50
            if score > 0:
                scored.append((score, str(p)))
        if scored:
            scored.sort(key=lambda x: -x[0])
            return scored[0][1]
    return None


def _resolve_path(bold: bool, custom: str = "") -> str | None:
    if custom and not bold:
        p = Path(custom)
        if p.exists() and p.is_file():
            return str(p)
    if custom and bold:
        # 自定义字体若同目录有 Bold 则优先用，否则共用自定义
        p = Path(custom)
        cand = p.with_name(p.stem + "bd" + p.suffix)
        if cand.exists():
            return str(cand)
        if p.exists():
            return str(p)
    if bold in _resolved_paths:
        return _resolved_paths[bold]
    for cand in _BOLD_CANDIDATES if bold else _REGULAR_CANDIDATES:
        if Path(cand).exists():
            _resolved_paths[bold] = cand
            return cand
    found = _scan_for_cjk(bold)
    _resolved_paths[bold] = found or ""
    return found


def get_font(size_px: int, bold: bool = False, custom: str = "") -> ImageFont.ImageFont:
    key = (int(size_px), bool(bold), custom or "")
    if key in _font_cache:
        return _font_cache[key]
    path_str = _resolve_path(bold, custom)
    font: ImageFont.ImageFont
    if path_str:
        try:
            font = ImageFont.truetype(path_str, int(size_px))
        except OSError:
            font = ImageFont.load_default(size=int(size_px))
    else:
        font = ImageFont.load_default(size=int(size_px))
    _font_cache[key] = font
    return font


__all__ = ["get_font"]
