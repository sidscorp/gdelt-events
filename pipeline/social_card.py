"""Link-card images for Bluesky posts. Optional: returns None whenever it cannot
draw the whole headline faithfully, and the caller keeps the static card."""

from __future__ import annotations

import io
import logging
import os
import unicodedata
from pathlib import Path

LOG = logging.getLogger("gdelt.social")

WIDTH, HEIGHT = 1200, 630
MARGIN = 72
TEXT_WIDTH = 760
HEADLINE_TOP, HEADLINE_BOTTOM = 170, 520
# Bluesky rejects blobs much beyond this.
MAX_BYTES = 950_000
NAVY, TEAL = (9, 22, 48), (8, 58, 68)
CYAN, CREAM = (102, 217, 208), (247, 240, 221)

_WINDOWS = Path(os.environ.get("WINDIR") or r"C:\Windows") / "Fonts"
_MAC = Path("/System/Library/Fonts/Supplemental")
_DEJAVU = Path("/usr/share/fonts/truetype/dejavu")
SERIF_FONTS = (_WINDOWS / "georgia.ttf", _MAC / "Georgia.ttf", _DEJAVU / "DejaVuSerif.ttf")
SANS_FONTS = (_WINDOWS / "arialbd.ttf", _MAC / "Arial Bold.ttf", _DEJAVU / "DejaVuSans-Bold.ttf")


def _renderable(text, font) -> bool:
    """No missing glyphs, and no script that needs shaping to read correctly."""
    missing = bytes(font.getmask("\U000ffffd"))
    for char in set(text):
        if char.isspace():
            continue
        if unicodedata.bidirectional(char) in ("R", "AL") or unicodedata.category(char)[0] in "CM":
            return False
        if bytes(font.getmask(char)) == missing:
            return False
    return True


def _wrap(text, font, width):
    lines = [""]
    for word in text.split():
        if font.getlength(word) > width:
            return None
        joined = f"{lines[-1]} {word}".strip()
        if font.getlength(joined) <= width:
            lines[-1] = joined
        else:
            lines.append(word)
    return lines


def render_card(section: str, headline: str) -> bytes | None:
    """A 1200x630 PNG, or None."""
    try:
        from PIL import Image, ImageDraw, ImageFont

        serif = next((p for p in SERIF_FONTS if p.exists()), None)
        sans = next((p for p in SANS_FONTS if p.exists()), None)
        section = " ".join(unicodedata.normalize("NFC", section or "").split()).upper()
        headline = " ".join(unicodedata.normalize("NFC", headline or "").split())
        if not (serif and sans and headline):
            return None
        label = ImageFont.truetype(str(sans), 24)
        if not (_renderable(section, label)
                and _renderable(headline, ImageFont.truetype(str(serif), 48))):
            return None
        if label.getlength(section) > TEXT_WIDTH:
            return None
        for size in range(76, 39, -4):
            font = ImageFont.truetype(str(serif), size)
            lines = _wrap(headline, font, TEXT_WIDTH)
            leading = round(size * 1.18)
            if lines and len(lines) * leading <= HEADLINE_BOTTOM - HEADLINE_TOP:
                break
        else:
            return None

        image = Image.composite(
            Image.new("RGB", (WIDTH, HEIGHT), TEAL), Image.new("RGB", (WIDTH, HEIGHT), NAVY),
            Image.linear_gradient("L").rotate(90).resize((WIDTH, HEIGHT)),
        )
        # Drawn at double size and scaled down so the hairlines stay smooth.
        radar = Image.new("RGBA", (WIDTH * 2, HEIGHT * 2))
        draw = ImageDraw.Draw(radar)
        cx, cy = 1030 * 2, 300 * 2
        for radius, alpha in ((60, 190), (130, 140), (210, 100), (300, 70), (400, 45), (510, 28)):
            r = radius * 2
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(*CYAN, alpha), width=3)
        draw.pieslice((cx - 420, cy - 420, cx + 420, cy + 420), 298, 338, fill=(*CYAN, 24))
        draw.line((cx - 600, cy, cx + 340, cy), fill=(*CYAN, 30), width=2)
        draw.line((cx, cy - 600, cx, cy + 660), fill=(*CYAN, 30), width=2)
        for x, y, size_, alpha in ((1091, 205, 8, 255), (948, 330, 4, 190), (1110, 418, 5, 170),
                                   (1003, 118, 3, 150), (893, 462, 3, 110), (1170, 290, 4, 200)):
            draw.ellipse(((x - size_) * 2, (y - size_) * 2, (x + size_) * 2, (y + size_) * 2),
                         fill=(*CYAN, alpha))
        draw.ellipse((2144, 372, 2220, 448), outline=(*CYAN, 120), width=3)
        radar = radar.resize((WIDTH, HEIGHT), Image.LANCZOS)
        image.paste(radar, (0, 0), radar)

        draw = ImageDraw.Draw(image)
        draw.text((MARGIN, 82), section, font=label, fill=CYAN, anchor="ls")
        draw.line((MARGIN, 108, MARGIN + 64, 108), fill=CYAN, width=3)
        top = HEADLINE_TOP + (HEADLINE_BOTTOM - HEADLINE_TOP - len(lines) * leading) // 2
        for number, line in enumerate(lines):
            draw.text((MARGIN, top + number * leading), line, font=font, fill=CREAM)
        draw.text((MARGIN, HEIGHT - 58), "GDELT MONITOR", font=ImageFont.truetype(str(sans), 20),
                  fill=(163, 186, 196), anchor="ls")

        out = io.BytesIO()
        image.save(out, "PNG", optimize=True)
        data = out.getvalue()
        return data if len(data) <= MAX_BYTES else None
    except Exception as exc:  # a card is decoration; never block a post
        LOG.warning("social card render skipped: %s", exc)
        return None
