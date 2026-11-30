"""Crisp full-bleed provider icons and color-coded progress bars for the system tray."""
from __future__ import annotations

import math
import sys

from PIL import Image, ImageDraw

COLORS = {
    "bg": "#111827",
    "border": "#475569",
    "card": "#1e293b",
    "track": "#475569",
    "track_border": "#cbd5e1",
    "muted": "#94a3b8",
    "green": "#22c55e",
    "yellow": "#f59e0b",
    "red": "#ef4444",
    "white": "#f8fafc",
    "blue": "#60a5fa",
}

PROVIDER_ACCENTS = {
    "codex": "#10a37f",
    "claude": "#d97757",
    "antigravity": "#4285f4",
}


# Thresholds match menubar/main.swift: <=10% left red, <=30% yellow, >30% green.
def capacity_color(remaining_percent: float) -> str:
    """Return green, yellow, or red hex color for a remaining-capacity percentage."""
    if remaining_percent > 30:
        return COLORS["green"]
    if remaining_percent > 10:
        return COLORS["yellow"]
    return COLORS["red"]


def remaining(window) -> float | None:
    """Return remaining percentage [0, 100] from a limit window dict, or None."""
    if not isinstance(window, dict):
        return None
    try:
        used = float(window.get("used_percent"))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(used):
        return None
    return max(0.0, min(100.0, 100.0 - used))


def primary_window_remaining(windows: dict) -> tuple[str | None, float | None]:
    """Return (window_label, remaining_percent), preferring 5-hour then weekly."""
    if not isinstance(windows, dict):
        return None, None
    for key, label in (("five_hour", "5-hour"), ("weekly", "Weekly")):
        value = remaining(windows.get(key))
        if value is not None:
            return label, value
    return None, None


def draw_provider_badge(provider: str, size: int = 28) -> Image.Image:
    """Render a bold, anti-aliased provider icon badge at the requested square size."""
    scale = 4
    hi = size * scale
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    bg = PROVIDER_ACCENTS.get(provider, "#475569")
    radius = round(hi * 0.24)
    draw.rounded_rectangle((0, 0, hi - 1, hi - 1), radius=radius, fill=bg)

    cx = hi / 2
    cy = hi / 2
    if provider == "codex":
        _draw_codex_glyph(draw, cx, cy, hi * 0.33, COLORS["white"], max(2, round(hi * 0.10)))
    elif provider == "claude":
        _draw_claude_starburst(draw, cx, cy, hi * 0.36, COLORS["white"])
    elif provider == "antigravity":
        _draw_four_point_star(draw, cx, cy, hi * 0.38, hi * 0.15, COLORS["white"])
    else:
        r = hi * 0.26
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=COLORS["white"], width=max(2, round(hi * 0.10)))

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _draw_codex_glyph(draw: ImageDraw.ImageDraw, cx: float, cy: float, radius: float, color: str, width: int) -> None:
    """Draw a bold OpenAI/Codex-inspired interlocking six-petal knot."""
    loop_r = radius * 0.56
    offset = radius * 0.44
    for idx in range(6):
        angle = math.radians(idx * 60 - 90)
        lx = cx + offset * math.cos(angle)
        ly = cy + offset * math.sin(angle)
        draw.ellipse((lx - loop_r, ly - loop_r, lx + loop_r, ly + loop_r), outline=color, width=width)


def _draw_claude_starburst(draw: ImageDraw.ImageDraw, cx: float, cy: float, radius: float, color: str) -> None:
    """Draw a bold Claude-inspired radial starburst mark."""
    rays = 10
    inner_r = radius * 0.26
    for idx in range(rays):
        angle = math.radians(idx * (360 / rays) - 90)
        tip_r = radius if idx % 2 == 0 else radius * 0.84
        spread = 0.24 if idx % 2 == 0 else 0.19
        pts = [
            (cx + inner_r * math.cos(angle - spread), cy + inner_r * math.sin(angle - spread)),
            (cx + tip_r * math.cos(angle), cy + tip_r * math.sin(angle)),
            (cx + inner_r * math.cos(angle + spread), cy + inner_r * math.sin(angle + spread)),
        ]
        draw.polygon(pts, fill=color)
    core = radius * 0.32
    draw.ellipse((cx - core, cy - core, cx + core, cy + core), fill=color)


def _draw_four_point_star(
    draw: ImageDraw.ImageDraw, cx: float, cy: float, outer: float, inner: float, color: str
) -> None:
    """Draw a bold four-point sparkle star for Antigravity/Gemini."""
    pts = []
    for idx in range(8):
        angle = math.radians(idx * 45 - 90)
        r = outer if idx % 2 == 0 else inner
        pts.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    draw.polygon(pts, fill=color)


def draw_bridge_glyph(draw: ImageDraw.ImageDraw, size: int = 64, offset_y: int = 0) -> None:
    """Draw the AgentBridge arch mark scaled to a square canvas."""
    s = size / 64.0
    points = [(10, 42), (20, 42), (29, 22), (32, 20), (35, 22), (44, 42), (54, 42)]
    draw.line(
        [(round(x * s), round((y + offset_y) * s)) for x, y in points],
        fill=COLORS["white"],
        width=max(3, round(7 * s)),
        joint="curve",
    )
    draw.line(
        (round(26 * s), round((42 + offset_y) * s), round(38 * s), round((42 + offset_y) * s)),
        fill=COLORS["blue"],
        width=max(3, round(7 * s)),
    )


def draw_progress_bar(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], value: float | None) -> None:
    """Draw a high-contrast color-coded remaining-capacity bar or unavailable dashes inside `box`."""
    x0, y0, x1, y1 = box
    height = max(2, y1 - y0 + 1)
    width = max(4, x1 - x0 + 1)
    radius = max(1, min(height // 2, 5))

    if value is None:
        dash_h = max(4, min(6, height - 4))
        dash_y0 = y0 + (height - dash_h) // 2
        dash_y1 = dash_y0 + dash_h - 1
        dash_w = max(5, (width - 8) // 3)
        gap = max(2, (width - 3 * dash_w) // 2)
        for idx in range(3):
            dx0 = x0 + idx * (dash_w + gap)
            draw.rounded_rectangle((dx0, dash_y0, min(x1, dx0 + dash_w - 1), dash_y1), radius=1, fill=COLORS["muted"])
        return

    outline = COLORS["red"] if value <= 0 else COLORS["track_border"]
    draw.rounded_rectangle(box, radius=radius, fill=COLORS["track"], outline=outline, width=1)
    if value <= 0:
        return

    fill_w = max(max(4, radius * 2), round(width * value / 100.0))
    fill_w = min(width, fill_w)
    color = capacity_color(value)
    draw.rounded_rectangle((x0, y0, x0 + fill_w - 1, y1), radius=min(radius, fill_w // 2), fill=color)


def draw_provider_dot(image: Image.Image, dest: tuple[int, int], size: int, provider: str) -> None:
    """Composite a crisp anti-aliased colored dot representing the AI provider."""
    scale = 4
    hi = size * scale
    dot = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    d = ImageDraw.Draw(dot)
    fill = PROVIDER_ACCENTS.get(provider, COLORS["muted"])
    d.ellipse((0, 0, hi - 1, hi - 1), fill=fill, outline=COLORS["white"], width=max(4, round(hi * 0.10)))
    image.alpha_composite(dot.resize((size, size), Image.Resampling.LANCZOS), dest=dest)


def render_tray_icon(
    data: dict,
    *,
    offline: bool = False,
    size: int = 64,
) -> Image.Image:
    """Render a full-bleed 64x64 tray icon with 1 colored dot + 2 horizontal bars per provider."""
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    if offline:
        draw.rounded_rectangle((2, 2, size - 3, size - 3), radius=14, fill=COLORS["bg"], outline=COLORS["border"], width=2)
        draw_bridge_glyph(draw, size=size, offset_y=-2)
        draw.line((14, size - 14, size - 14, 14), fill=COLORS["red"], width=6)
        return image

    config = data.get("config") or {}
    if config.get("display_mode") == "compact":
        draw.rounded_rectangle((2, 2, size - 3, size - 3), radius=14, fill=COLORS["bg"], outline=COLORS["border"], width=2)
        draw_bridge_glyph(draw, size=size, offset_y=0)
        return image

    selected = list(config.get("selected_clis") or ["antigravity"])[:2]
    rate_limits = data.get("rate_limits") or {}

    if len(selected) == 1:
        provider = selected[0]
        draw_provider_dot(image, (0, 21), 22, provider)
        windows = rate_limits.get(provider) or {}
        draw_progress_bar(draw, (25, 10, size - 1, 27), remaining(windows.get("five_hour")))
        draw_progress_bar(draw, (25, 36, size - 1, 53), remaining(windows.get("weekly")))
        return image

    # Two providers: each provider gets 1 colored dot on the left shared by its 5h (top) + weekly (bottom) bars.
    row_tops = (1, 35)
    for idx, provider in enumerate(selected):
        top = row_tops[idx]
        draw_provider_dot(image, (0, top + 5), 18, provider)
        windows = rate_limits.get(provider) or {}
        draw_progress_bar(draw, (21, top + 1, size - 1, top + 11), remaining(windows.get("five_hour")))
        draw_progress_bar(draw, (21, top + 16, size - 1, top + 26), remaining(windows.get("weekly")))

    return image
