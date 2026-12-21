"""Deterministic link-card image rendering.

This module is intentionally independent from X/Bluesky API code so the same
renderer can be reused for quote-post cards (Issue #21) and for fallback
thumbnails when a post has no usable media (Issue #22).

Only Pillow and the standard library are required.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

try:
    import grapheme
except ImportError:  # pragma: no cover - optional dependency
    grapheme = None


# 1.91:1 is the aspect ratio recommended for link-card thumbnails.
CARD_WIDTH = 1200
CARD_HEIGHT = 630

PADDING = 56
ICON_SIZE = 112

BACKGROUND = (18, 18, 20)
TEXT_PRIMARY = (245, 245, 247)
TEXT_SECONDARY = (176, 176, 184)
TEXT_MUTED = (138, 138, 148)
ACCENT = (29, 155, 240)  # Bluesky blue
BORDER = (52, 52, 58)

# System fonts are used instead of bundling a font file.  The order favours
# fonts with Japanese coverage.  Set X2B_CARD_FONT to override (useful on
# hosts/CI without CJK fonts).
FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)


@dataclass(frozen=True)
class CardContent:
    """Content of a rendered card.

    title:   author line (e.g. ``Name (@handle)``)
    body:    post text
    footer:  optional line (date, domain, quote source, ...)
    icon:    optional profile-icon image bytes
    """

    title: str
    body: str = ""
    footer: str = ""
    icon: bytes | None = None


def _font_paths():
    env = os.environ.get("X2B_CARD_FONT")
    if env:
        yield env
    yield from FONT_CANDIDATES


@lru_cache(maxsize=32)
def load_font(size: int) -> ImageFont.FreeTypeFont:
    """Load a font with Japanese coverage, falling back safely.

    The returned font is cached per size.  If no TrueType font is available,
    Pillow's built-in bitmap font is used so rendering never raises.
    """
    for raw in _font_paths():
        path = Path(raw)
        if not path.is_file():
            continue
        try:
            # index=0 selects the first face of a .ttc collection.
            return ImageFont.truetype(str(path), size=size, index=0)
        except OSError:
            continue

    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # older Pillow
        return ImageFont.load_default()


def clamp_text(value, max_chars: int = 4000) -> str:
    """Normalise arbitrary post data into safe, bounded text."""
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    # Drop control characters other than newline/tab so drawing never fails.
    text = "".join(
        ch
        for ch in text
        if ch in ("\n", "\t") or (ord(ch) >= 32 and ord(ch) != 127)
    )
    text = text.strip()
    if len(text) > max_chars:
        text = text[:max_chars]
    return text


def _clusters(text: str):
    if grapheme is not None:
        yield from grapheme.graphemes(text)
    else:
        yield from text


_TOKEN_RE = re.compile(r"[A-Za-z0-9_@#./:+\-]+|\s+|.", re.DOTALL)


def _tokens(text: str):
    """Split text into wrap-friendly tokens (words, spaces, single chars)."""
    for match in _TOKEN_RE.finditer(text):
        yield match.group(0)


def text_width(draw: ImageDraw.ImageDraw, text: str, font) -> float:
    return draw.textlength(text, font=font)


def ellipsize(
    draw: ImageDraw.ImageDraw,
    text: str,
    font,
    max_width: float,
) -> str:
    if text_width(draw, text, font) <= max_width:
        return text

    suffix = "…"
    clusters = list(_clusters(text))
    while clusters:
        clusters.pop()
        candidate = "".join(clusters).rstrip() + suffix
        if text_width(draw, candidate, font) <= max_width:
            return candidate
    return suffix


def wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font,
    max_width: float,
    max_lines: int,
) -> list[str]:
    """Greedily wrap text, preserving explicit newlines and CJK text."""
    if max_lines <= 0:
        return []

    lines: list[str] = []

    for paragraph in text.split("\n"):
        if len(lines) >= max_lines:
            break

        if not paragraph:
            lines.append("")
            continue

        current = ""
        for token in _tokens(paragraph):
            candidate = current + token
            if current and text_width(draw, candidate, font) > max_width:
                lines.append(current.rstrip())
                if len(lines) >= max_lines:
                    break
                current = token.lstrip()
            else:
                current = candidate

        if len(lines) >= max_lines:
            break
        if current:
            lines.append(current.rstrip())

    if not lines:
        return []

    # If content was dropped, mark the final line.
    rendered = "\n".join(lines)
    if rendered.strip() != text.strip() and lines:
        lines[-1] = ellipsize(draw, lines[-1], font, max_width)

    return lines[:max_lines]


def _square_icon(icon_bytes: bytes, size: int) -> Image.Image | None:
    try:
        icon = Image.open(BytesIO(icon_bytes))
        icon.load()
        icon = icon.convert("RGB")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None

    w, h = icon.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    icon = icon.crop((left, top, left + side, top + side))
    icon = icon.resize((size, size), Image.LANCZOS)

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    rounded = Image.new("RGB", (size, size), BACKGROUND)
    rounded.paste(icon, (0, 0), mask)
    return rounded


def render_card(content: CardContent) -> bytes:
    """Render a card and return JPEG bytes.

    The layout is deterministic for the same input.  Missing icon, empty
    body and font fallbacks are all handled without raising.
    """
    image = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT), BACKGROUND)
    draw = ImageDraw.Draw(image)

    # Accent bar and border keep the card legible on light/dark clients.
    draw.rectangle((0, 0, 10, CARD_HEIGHT), fill=ACCENT)
    draw.rounded_rectangle(
        (24, 24, CARD_WIDTH - 25, CARD_HEIGHT - 25),
        radius=24,
        outline=BORDER,
        width=2,
    )

    title_font = load_font(42)
    body_font = load_font(32)
    footer_font = load_font(24)

    x = PADDING
    y = PADDING

    icon = _square_icon(content.icon, ICON_SIZE) if content.icon else None
    if icon is not None:
        image.paste(icon, (x, y))
        x += ICON_SIZE + 28

    title = clamp_text(content.title, 300) or "X post"
    title_lines = wrap_text(
        draw,
        title,
        title_font,
        CARD_WIDTH - x - PADDING,
        max_lines=2,
    )
    for line in title_lines:
        draw.text((x, y), line, font=title_font, fill=TEXT_PRIMARY)
        y += 52

    # Separate header from body; if the header was empty keep some space.
    y = max(y + 28, PADDING + ICON_SIZE + 28)

    body = clamp_text(content.body, 4000)
    if body:
        body_lines = wrap_text(
            draw,
            body,
            body_font,
            CARD_WIDTH - 2 * PADDING,
            max_lines=7,
        )
        for line in body_lines:
            draw.text(
                (PADDING, y),
                line,
                font=body_font,
                fill=TEXT_SECONDARY,
            )
            y += 44

    footer = clamp_text(content.footer, 300)
    if footer:
        footer_line = ellipsize(
            draw,
            footer,
            footer_font,
            CARD_WIDTH - 2 * PADDING,
        )
        draw.text(
            (PADDING, CARD_HEIGHT - PADDING - 28),
            footer_line,
            font=footer_font,
            fill=TEXT_MUTED,
        )

    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=88, optimize=True)
    return buffer.getvalue()
