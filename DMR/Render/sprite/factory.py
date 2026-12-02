"""Pillow sprite construction and unified measurement for raster renderers."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from ..core.font import (
    DEFAULT_EMOJI_FONT,
    FontChain,
    _EMOJI_STRIP,
    _bitmap_strikes,
    is_emoji_codepoint,
    resolve_emoji_font,
    resolve_font,
    resolve_layout_engine,
)
from .panel import draw_round

log = logging.getLogger("dmr.render.sprite")

SCALE = 0.75
OUTLINE = 1
OUT = OUTLINE
SHORTCODE_RE = re.compile(r"\[([^\[\]\r\n]{1,200})\]")
SCROLL_SPRITE_SIDE_MARGIN = 4
_STRIP = _EMOJI_STRIP


def is_emoji(char: str) -> bool:
    """Return whether a code point is handled by the emoji sprite path."""
    return is_emoji_codepoint(ord(char))


def has_special(body: str, pack: dict[str, str]) -> bool:
    """Return whether a message needs a color emoji or image sprite."""
    clean = re.sub(r"\{[^}]*\}", "", body)
    if any(is_emoji(char) for char in clean):
        return True
    return bool(
        pack
        and any(
            match.group(1).lower() in pack for match in SHORTCODE_RE.finditer(clean)
        )
    )


def tokenize(text: str, pack: dict[str, str]) -> list[tuple[str, str]]:
    """Split text into ordinary text, emoji, and image tokens."""
    tokens: list[tuple[str, str]] = []
    parts = SHORTCODE_RE.split(text)
    for index, part in enumerate(parts):
        if index % 2 == 1:
            if pack and part.lower() in pack:
                tokens.append(("png", pack[part.lower()]))
                continue
            part = f"[{part}]"
        current = ""
        current_is_emoji: bool | None = None
        for char in part:
            char_is_emoji = is_emoji(char)
            if current and char_is_emoji != current_is_emoji:
                tokens.append(("emoji" if current_is_emoji else "text", current))
                current = ""
            current += char
            current_is_emoji = char_is_emoji
        if current:
            tokens.append(("emoji" if current_is_emoji else "text", current))
    return tokens


def parse_pill(name: str | None) -> dict[str, Any] | None:
    """Parse an ASS pill marker into its drawing parameters."""
    if not name or not name.startswith("pill"):
        return None
    parts = name.split("#")
    color = parts[1] if len(parts) > 1 and len(parts[1]) == 6 else "FFC0CB"
    try:
        padding = int(parts[2]) if len(parts) > 2 else 6
    except ValueError:
        padding = 6
    try:
        border = int(parts[3]) if len(parts) > 3 else 3
    except ValueError:
        border = 3
    return {
        "color": [int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)],
        "pad": padding,
        "border": max(1, border),
    }


def load_pack(pack_dirs: str | None) -> dict[str, str]:
    """Load image files from comma-separated emoji pack directories."""
    pack: dict[str, str] = {}
    if not pack_dirs:
        return pack
    for directory in str(pack_dirs).split(","):
        directory = directory.strip()
        if not directory or not os.path.isdir(directory):
            continue
        for filename in os.listdir(directory):
            name, extension = os.path.splitext(filename)
            if extension.lower() in (".png", ".webp", ".gif"):
                pack[name.lower()] = os.path.abspath(os.path.join(directory, filename))
    return pack


class SpriteFactory:
    """Build and cache RGBA/YUV sprites and provide pixel-exact measurement."""

    def __init__(
        self,
        text_font: str,
        emoji_font: str,
        pack: dict[str, str],
        font_size: float,
        fallback_fonts=None,
        layout_engine: str | None = None,
    ):
        self.font_size = float(font_size)
        correction = max(1, int(round(font_size * SCALE)))
        self.layout_engine = resolve_layout_engine(layout_engine)
        self.font_chain = FontChain(
            text_font,
            correction,
            fallback_fonts=fallback_fonts,
            layout_engine=self.layout_engine,
        )
        self.text_font = self.font_chain.primary_font
        self.emoji_font, self.emoji_scale = self._load_emoji_font(
            emoji_font, correction, text_font, self.layout_engine
        )
        self.emoji_ascent, self.emoji_descent = self.emoji_font.getmetrics()
        self.ascent, self.descent = self.text_font.getmetrics()
        self.png_height = max(1, int(round(correction * 1.25)))
        self.png_center = -int(round(self.ascent * 0.38))
        self.pack = pack
        self.png_cache: dict[str, Image.Image] = {}
        self.png_width_cache: dict[str, int] = {}
        self.line_measure_cache: dict[tuple[Any, ...], tuple[int, int, int]] = {}
        self.cache: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        self.image_cache: dict[tuple[Any, ...], Image.Image] = {}
        self._last_image: Image.Image | None = None

    @staticmethod
    def _load_emoji_font(
        path: str, correction: int, text_font: str, layout_engine: str = "BASIC"
    ):
        layout = getattr(ImageFont, "Layout", None)
        engine = getattr(layout, layout_engine, None) if layout else None
        options = {"layout_engine": engine} if engine is not None else {}
        try:
            return ImageFont.truetype(path, correction, **options), 1.0
        except OSError:
            pass
        strikes = sorted(_bitmap_strikes(path))
        larger = [size for size in strikes if size >= correction]
        preferred = larger[:1] + strikes[::-1]
        for size in (*preferred, 109, 128, 136, 160, 192, 96, 64, 32):
            try:
                font = ImageFont.truetype(path, size, **options)
                return font, correction / font.size if getattr(font, "size", 0) else 1.0
            except OSError:
                continue
        log.warning("emoji 字体 '%s' 无法加载，改用系统默认 emoji 字体。", path)
        for fallback in (DEFAULT_EMOJI_FONT, text_font):
            try:
                return ImageFont.truetype(fallback, correction, **options), 1.0
            except OSError:
                continue
        return ImageFont.load_default(), 1.0

    def _load_png(self, path: str) -> Image.Image:
        if path not in self.png_cache:
            image = Image.open(path).convert("RGBA")
            width = max(1, int(round(image.width * self.png_height / image.height)))
            self.png_cache[path] = image.resize(
                (width, self.png_height), Image.Resampling.LANCZOS
            )
            self.png_width_cache[path] = width
        return self.png_cache[path]

    def _png_width(self, path: str) -> int:
        cached = self.png_width_cache.get(path)
        if cached is not None:
            return cached
        try:
            with Image.open(path) as image:
                width = max(1, int(round(image.width * self.png_height / image.height)))
        except Exception:
            width = self.png_height
        self.png_width_cache[path] = width
        return width

    def _emoticon_width(self, meta: dict) -> int:
        try:
            width = float(meta.get("width"))
            height = float(meta.get("height"))
            if width > 0 and height > 0:
                return max(1, int(round(width * self.png_height / height)))
        except (TypeError, ValueError):
            pass
        return self.png_height

    def has_special(self, text: str, emoticon: dict | None = None) -> bool:
        if emoticon:
            return True
        return has_special(text or "", self.pack)

    def resolve_images(self, text: str, emoticon: dict | None = None) -> dict:
        """Return exact shortcode assets used by the raster renderer."""
        result = {}
        exact_name = None
        if emoticon:
            exact_name = str(emoticon.get("name") or "").strip()
            if exact_name.startswith("[") and exact_name.endswith("]"):
                exact_name = exact_name[1:-1]
            if exact_name:
                asset = {
                    key: emoticon[key]
                    for key in (
                        "emoticon_unique",
                        "name",
                        "url",
                        "width",
                        "height",
                        "is_dynamic",
                    )
                    if emoticon.get(key) is not None
                }
                asset["size"] = [self._emoticon_width(emoticon), self.png_height]
                result[f"[{exact_name}]"] = asset
            return result

        for match in SHORTCODE_RE.finditer(text or ""):
            name = match.group(1)
            path = self.pack.get(name.lower())
            if not path:
                continue
            result.setdefault(
                f"[{name}]",
                {
                    "path": path,
                    "size": [self._png_width(path), self.png_height],
                },
            )
        return result

    def measure_line(
        self,
        text: str,
        emoticon: dict | None = None,
    ) -> tuple[int, int, int]:
        """Measure (content_width, content_ascent, content_descent) without drawing."""
        text = text or ""
        emoticon_key = None
        emoticon_name = None
        emoticon_width = None
        if emoticon:
            emoticon_key = (
                emoticon.get("emoticon_unique"),
                emoticon.get("name"),
                emoticon.get("width"),
                emoticon.get("height"),
            )
            emoticon_name = str(emoticon.get("name") or "").strip()
            if emoticon_name.startswith("[") and emoticon_name.endswith("]"):
                emoticon_name = emoticon_name[1:-1]
            emoticon_name = emoticon_name.lower()
            emoticon_width = self._emoticon_width(emoticon)
        cache_key = (text, emoticon_key)
        cached = self.line_measure_cache.get(cache_key)
        if cached is not None:
            return cached

        content_width = 0
        has_png = False
        has_emoji = False
        parts = SHORTCODE_RE.split(text)
        for index, part in enumerate(parts):
            if index % 2 == 1:
                shortcode = part.lower()
                if (
                    emoticon_width is not None
                    and emoticon_name
                    and shortcode == emoticon_name
                ):
                    has_png = True
                    content_width += emoticon_width
                    continue
                if emoticon is None:
                    image_path = self.pack.get(shortcode)
                    if image_path:
                        has_png = True
                        content_width += self._png_width(image_path)
                        continue
                part = f"[{part}]"

            current = ""
            current_is_emoji: bool | None = None
            for char in part:
                char_is_emoji = is_emoji(char)
                if current and char_is_emoji != current_is_emoji:
                    if current_is_emoji:
                        payload = (
                            current.translate(_STRIP)
                            if self.layout_engine == "BASIC"
                            else current
                        )
                        if payload:
                            has_emoji = True
                            content_width += max(
                                1, int(self.emoji_font.getlength(payload) * self.emoji_scale)
                            )
                    else:
                        for font, run in self.font_chain.split_runs(current):
                            content_width += max(0, int(font.getlength(run)))
                    current = ""
                current += char
                current_is_emoji = char_is_emoji
            if current:
                if current_is_emoji:
                    payload = (
                        current.translate(_STRIP)
                        if self.layout_engine == "BASIC"
                        else current
                    )
                    if payload:
                        has_emoji = True
                        content_width += max(
                            1, int(self.emoji_font.getlength(payload) * self.emoji_scale)
                        )
                else:
                    for font, run in self.font_chain.split_runs(current):
                        content_width += max(0, int(font.getlength(run)))

        png_top = self.png_center - self.png_height // 2
        png_bottom = self.png_center + self.png_height - self.png_height // 2
        emoji_ascent = (
            int(round(self.emoji_ascent * self.emoji_scale)) if has_emoji else 0
        )
        emoji_descent = (
            int(round(self.emoji_descent * self.emoji_scale)) if has_emoji else 0
        )
        content_ascent = max(self.ascent, -png_top if has_png else 0, emoji_ascent)
        content_descent = max(self.descent, png_bottom if has_png else 0, emoji_descent)
        result = (max(0, int(content_width)), int(content_ascent), int(content_descent))
        if len(self.line_measure_cache) >= 8192:
            self.line_measure_cache.clear()
        self.line_measure_cache[cache_key] = result
        return result

    def text_layout(self, text: str, pack: dict[str, str]):
        """One font/token layout shared by measurement and pixel drawing."""
        tokens = tokenize(text, pack)
        has_png = any(kind == "png" for kind, _ in tokens)
        has_emoji = any(kind == "emoji" for kind, _ in tokens)
        prepared_tokens = []
        content_width = 0
        for kind, payload in tokens:
            if kind == "png":
                prepared = self._load_png(payload)
                token_width = prepared.width
            elif kind == "emoji":
                if self.layout_engine == "BASIC":
                    payload = payload.translate(_STRIP)
                    if not payload:
                        continue
                prepared = None
                token_width = max(
                    1, int(self.emoji_font.getlength(payload) * self.emoji_scale)
                )
            else:
                for font, run in self.font_chain.split_runs(payload):
                    prepared = None
                    token_width = max(0, int(font.getlength(run)))
                    prepared_tokens.append((kind, run, prepared, token_width, font))
                    content_width += token_width
                continue
            prepared_tokens.append((kind, payload, prepared, token_width, None))
            content_width += token_width

        png_top = self.png_center - self.png_height // 2
        png_bottom = self.png_center + self.png_height - self.png_height // 2
        emoji_ascent = (
            int(round(self.emoji_ascent * self.emoji_scale)) if has_emoji else 0
        )
        emoji_descent = (
            int(round(self.emoji_descent * self.emoji_scale)) if has_emoji else 0
        )
        content_ascent = max(self.ascent, -png_top if has_png else 0, emoji_ascent)
        content_descent = max(self.descent, png_bottom if has_png else 0, emoji_descent)
        return prepared_tokens, content_width, content_ascent, content_descent

    def measure(
        self, text: str, outline: float = OUTLINE, event_pack=None
    ) -> tuple[int, int]:
        pack = self.pack if event_pack is None else event_pack
        _, width, ascent, descent = self.text_layout(text, pack)
        border = max(0, round(outline))
        return max(1, width + 2 * border), ascent + descent + 2 * border

    def get_sprite(
        self,
        text: str,
        rgb: tuple[int, int, int] | list[int],
        pill: dict[str, Any] | None = None,
        event_pack: dict[str, str] | None = None,
        outline: float = OUTLINE,
        outline_rgb: tuple[int, int, int] = (0, 0, 0),
        scroll_vertical_gap: float | None = None,
    ) -> tuple[Any, ...]:
        """Return the cached sprite tuple consumed by NV12 compositors."""
        outline = max(0, int(round(outline)))
        outline_rgb = tuple(int(value) for value in outline_rgb)
        pill_key = (
            tuple(pill["color"] + [pill["pad"], pill["border"]]) if pill else None
        )
        active_pack = self.pack if event_pack is None else event_pack
        event_key = None if event_pack is None else tuple(sorted(event_pack.items()))
        key = (
            text,
            tuple(rgb),
            pill_key,
            event_key,
            outline,
            outline_rgb,
            scroll_vertical_gap,
        )
        if key in self.cache:
            self._last_image = self.image_cache[key]
            return self.cache[key]

        prepared_tokens, content_width, content_ascent, content_descent = (
            self.text_layout(text, active_pack)
        )
        if pill:
            padding = pill["pad"]
            pill_height = content_ascent + content_descent + 2 * padding
            pad_x = pill_height / 2.0
            top_extent = int(round(content_ascent + padding))
            bottom_extent = int(round(content_descent + padding))
            content_x = int(round(pad_x))
            total_width = max(
                int(round(content_width + 2 * pad_x)), int(round(pill_height))
            )
            anchor_x_offset = 0
        else:
            vertical_margin = (
                min(
                    max(0, int(round(self.font_size * 0.2))),
                    max(0, int(float(scroll_vertical_gap or 0) // 2)),
                )
                if scroll_vertical_gap is not None
                else 0
            )
            side_margin = (
                SCROLL_SPRITE_SIDE_MARGIN
                if scroll_vertical_gap is not None
                else 0
            )
            top_extent = content_ascent + outline + vertical_margin
            bottom_extent = content_descent + outline + vertical_margin
            content_x = outline + side_margin
            total_width = content_width + 2 * (outline + side_margin)
            anchor_x_offset = outline + side_margin

        baseline = top_extent
        sprite = Image.new(
            "RGBA",
            (max(int(total_width), 1), int(top_extent + bottom_extent)),
            (0, 0, 0, 0),
        )
        draw = ImageDraw.Draw(sprite)
        x = content_x
        png_top = self.png_center - self.png_height // 2
        for kind, payload, prepared, token_width, text_font in prepared_tokens:
            if kind == "png":
                sprite.alpha_composite(prepared, (int(x), baseline + png_top))
            elif kind == "emoji":
                if self.emoji_scale == 1.0:
                    draw.text(
                        (x, baseline),
                        payload,
                        font=self.emoji_font,
                        embedded_color=True,
                        anchor="ls",
                    )
                else:
                    emoji_width = max(1, int(self.emoji_font.getlength(payload)))
                    temporary = Image.new(
                        "RGBA",
                        (emoji_width, self.emoji_ascent + self.emoji_descent),
                        (0, 0, 0, 0),
                    )
                    ImageDraw.Draw(temporary).text(
                        (0, self.emoji_ascent),
                        payload,
                        font=self.emoji_font,
                        embedded_color=True,
                        anchor="ls",
                    )
                    temporary = temporary.resize(
                        (
                            token_width,
                            max(
                                1,
                                int(
                                    (self.emoji_ascent + self.emoji_descent)
                                    * self.emoji_scale
                                ),
                            ),
                        ),
                        Image.Resampling.LANCZOS,
                    )
                    sprite.alpha_composite(
                        temporary,
                        (
                            int(x),
                            baseline - int(round(self.emoji_ascent * self.emoji_scale)),
                        ),
                    )
            else:
                draw.text(
                    (x, baseline),
                    payload,
                    font=text_font or self.text_font,
                    fill=tuple(rgb) + (255,),
                    stroke_width=outline,
                    stroke_fill=outline_rgb + (255,),
                    anchor="ls",
                )
            x += token_width

        text_bottom_offset = baseline + self.descent
        if pill:
            border = pill["border"]
            color = tuple(pill["color"]) + (255,)
            border_image = draw_round(
                sprite.size, sprite.height / 2, "stadium", outline=color, border=border
            )
            sprite.alpha_composite(border_image)

        values = np.asarray(sprite).astype(np.float32)
        red, green, blue = values[:, :, 0], values[:, :, 1], values[:, :, 2]
        alpha = values[:, :, 3] / 255.0
        y = 16 + 0.1826 * red + 0.6142 * green + 0.0620 * blue
        u = 128 - 0.1006 * red - 0.3386 * green + 0.4392 * blue
        v = 128 + 0.4392 * red - 0.3989 * green - 0.0403 * blue
        anchor_y_offset = baseline - self.ascent
        result = (
            y,
            u,
            v,
            alpha,
            sprite.width,
            sprite.height,
            text_bottom_offset,
            content_x,
            anchor_x_offset,
            anchor_y_offset,
        )
        self.cache[key] = result
        self.image_cache[key] = sprite.copy()
        self._last_image = sprite
        return result

    def get_sprite_image(
        self,
        text: str,
        rgb: tuple[int, int, int] | list[int],
        event_pack: dict[str, str] | None = None,
        outline: float = OUTLINE,
        outline_rgb: tuple[int, int, int] = (0, 0, 0),
        fit_width: int | None = None,
        scroll_vertical_gap: float | None = None,
    ) -> Image.Image:
        """Return the same Pillow image used to build the cached YUV sprite."""
        self.get_sprite(
            text,
            rgb,
            event_pack=event_pack,
            outline=outline,
            outline_rgb=outline_rgb,
            scroll_vertical_gap=scroll_vertical_gap,
        )
        image = self._last_image.copy()
        if fit_width is not None and image.width > fit_width:
            target = (
                max(1, fit_width),
                max(1, round(image.height * fit_width / image.width)),
            )
            image = image.resize(target, Image.Resampling.LANCZOS)
        return image


class PillowText:
    """Measure/wrap with exactly the font, tokens and outline used to draw."""

    def __init__(
        self,
        font: str,
        size: float,
        outline: float = 0,
        pack=None,
        emoji_font=None,
        fallback_fonts=None,
        layout_engine=None,
    ):
        self.factory = SpriteFactory(
            resolve_font(font, True),
            resolve_emoji_font(emoji_font),
            pack or {},
            size,
            fallback_fonts=fallback_fonts,
            layout_engine=layout_engine,
        )
        self.outline = outline

    def measure(self, text: str) -> int:
        return self.factory.measure(text, self.outline)[0] if text else 0

    def height(self, text: str, width: int | None = None) -> int:
        w, h = self.factory.measure(text, self.outline)
        return max(1, round(h * min(1, width / w))) if width is not None else h

    def units(self, text: str):
        for kind, value in tokenize(text, self.factory.pack):
            if kind == "png":
                name = next(
                    name for name, path in self.factory.pack.items() if path == value
                )
                yield "[" + name + "]"
            elif kind == "emoji":
                cluster = ""
                for char in value:
                    if (
                        cluster
                        and ord(char) not in _STRIP
                        and not cluster.endswith("\u200d")
                    ):
                        yield cluster
                        cluster = ""
                    cluster += char
                if cluster:
                    yield cluster
            else:
                yield from value

    def wrap(self, text: str, budget_px: int) -> list[str]:
        """Wrap words/kinsoku clusters; indivisible overwide groups fit on draw."""
        if budget_px <= 0:
            raise ValueError("panel text width must be positive")
        opening = set("（([{【《〈「『〔〖〘〚")
        closing = set("。，、！？；：」』）》】〕〉〗〙〛）)]},.!?;:")

        def ascii_word(unit):
            return len(unit) == 1 and unit.isascii() and (unit.isalnum() or unit == "_")

        def atoms(paragraph):
            units = list(self.units(paragraph))
            tokens = []
            word = ""
            for index, unit in enumerate(units):
                following = units[index + 1] if index + 1 < len(units) else ""
                connector = unit in (".", "'", "’", "-", "/") or (
                    unit == "," and word[-1:].isdigit()
                )
                if ascii_word(unit) or (word and connector and ascii_word(following)):
                    word += unit
                    continue
                if word:
                    tokens.append(word)
                    word = ""
                tokens.append(unit)
            if word:
                tokens.append(word)
            for token in tokens:
                if token and ascii_word(token[0]) and self.measure(token) > budget_px:
                    fragment = ""
                    for char in token:
                        if fragment and self.measure(fragment + char) > budget_px:
                            yield fragment
                            fragment = ""
                        fragment += char
                    if fragment:
                        yield fragment
                else:
                    yield token

        lines = []
        for paragraph in str(text).split("\n"):
            paragraph_start = len(lines)
            groups = []
            prefix = ""
            for atom in atoms(paragraph):
                if atom in opening or (prefix and atom.isspace()):
                    prefix += atom
                elif atom in closing:
                    if prefix:
                        groups.append(prefix + atom)
                        prefix = ""
                    else:
                        spaces = ""
                        while groups and groups[-1].isspace():
                            spaces = groups.pop() + spaces
                        if groups:
                            groups[-1] += spaces + atom
                        else:
                            groups.append(spaces + atom)
                else:
                    groups.append(prefix + atom)
                    prefix = ""
            if prefix:
                if groups:
                    groups[-1] += prefix
                else:
                    groups.append(prefix)
            current = ""
            for group in groups:
                if group.isspace() and not current:
                    continue
                if current and self.measure(current + group) > budget_px:
                    lines.append(current.rstrip())
                    current = ""
                if group.isspace() and not current:
                    continue
                current += group
            if current or len(lines) == paragraph_start:
                lines.append(current.rstrip())
        return lines

    def truncate(self, text: str, budget_px: int, ellipsis="...") -> str:
        if self.measure(text) <= budget_px:
            return text
        if self.measure(ellipsis) > budget_px:
            return ""
        result = ""
        for unit in self.units(text):
            if self.measure(result + unit + ellipsis) > budget_px:
                break
            result += unit
        return result + ellipsis
