"""Panel and rounded-shape rasterization helpers."""

from __future__ import annotations

from typing import Any

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

SUPERSAMPLE = 4


def parse_color(value: str, default: str = "FFFFFF") -> tuple[int, int, int]:
    """Parse a CSS-style RGB color."""
    text = str(value or default).lstrip("#")
    if len(text) != 6:
        text = default
    return tuple(int(text[index : index + 2], 16) for index in (0, 2, 4))


def round_mask(size, radius, shape, supersample=SUPERSAMPLE):
    """Standard circular corners, shared by panels and VIP pills."""
    if shape not in ("round_top", "round_bottom", "stadium", "round"):
        raise ValueError(f"unsupported round shape: {shape}")
    width, height = size
    if shape == "stadium":
        radius = min(width, height) / 2
    else:
        radius = min(
            float(radius), width / 2, height if shape != "round" else height / 2
        )
    scale = supersample
    mask = Image.new("L", (width * scale, height * scale), 0)
    draw = ImageDraw.Draw(mask)
    r = max(0, radius * scale)
    w, h = mask.size
    if r == 0:
        draw.rectangle((0, 0, w - 1, h - 1), fill=255)
        return mask
    if shape == "round_top":
        draw.rounded_rectangle((0, 0, w - 1, h + 2 * r - 1), radius=r, fill=255)
    elif shape == "round_bottom":
        draw.rounded_rectangle((0, -2 * r, w - 1, h - 1), radius=r, fill=255)
    else:
        draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=r, fill=255)
    return mask


def draw_round(size, radius, shape, fill=(0, 0, 0, 0), outline=(0, 0, 0, 0), border=0):
    """Draw shape and border at 4x, then downsample with LANCZOS."""
    scale = SUPERSAMPLE
    mask = round_mask(size, radius, shape, scale)
    image = Image.new("RGBA", mask.size, fill)
    image.putalpha(ImageChops.multiply(mask, Image.new("L", mask.size, fill[3])))
    if border > 0:
        padded = Image.new("L", (mask.width + 2 * scale, mask.height + 2 * scale), 0)
        padded.paste(mask, (scale, scale))
        inner = padded.filter(
            ImageFilter.MinFilter(2 * max(1, round(border * scale)) + 1)
        )
        inner = inner.crop((scale, scale, scale + mask.width, scale + mask.height))
        edge = ImageChops.subtract(mask, inner)
        layer = Image.new("RGBA", image.size, outline)
        layer.putalpha(
            ImageChops.multiply(edge, Image.new("L", image.size, outline[3]))
        )
        image.alpha_composite(layer)
    return image.resize(size, Image.Resampling.LANCZOS)


def draw_panel(
    visual: dict[str, Any],
    width: int,
    height: int,
    pack=None,
    emoji_font=None,
    fallback_fonts=None,
    layout_engine=None,
) -> Image.Image:
    """Draw a panel from configured nodes; outlines form one outer contour."""
    from .factory import PillowText

    scale = SUPERSAMPLE
    image = Image.new("RGBA", (width * scale, height * scale))
    panel_mask = Image.new("L", image.size, 0)
    border = 0
    outline = (0, 0, 0, 0)
    nodes = sorted(visual["nodes"], key=lambda node: node["layer"])
    for node in nodes:
        if node["type"] != "rect":
            continue
        x, y, w, h = (int(node[key]) for key in ("x", "y", "width", "height"))
        mask = round_mask((w, h), node["radius"], node["shape"], scale)
        fill = parse_color(node["color"]) + (round(255 * node["opacity"]),)
        layer = Image.new("RGBA", mask.size, fill)
        layer.putalpha(ImageChops.multiply(mask, Image.new("L", mask.size, fill[3])))
        image.alpha_composite(layer, (x * scale, y * scale))
        combined = Image.new("L", image.size, 0)
        combined.paste(mask, (x * scale, y * scale))
        panel_mask = ImageChops.lighter(panel_mask, combined)
        border = max(border, node["outline"])
        outline = parse_color(node["outline_color"]) + (
            round(255 * node["outline_opacity"]),
        )
    if border:
        padding = max(1, round(border * scale))
        expanded = Image.new(
            "L", (image.width + 2 * padding, image.height + 2 * padding), 0
        )
        expanded.paste(panel_mask, (padding, padding))
        inner = expanded.filter(ImageFilter.MinFilter(2 * padding + 1))
        inner = inner.crop(
            (padding, padding, padding + image.width, padding + image.height)
        )
        edge = ImageChops.subtract(panel_mask, inner)
        layer = Image.new("RGBA", image.size, outline)
        layer.putalpha(
            ImageChops.multiply(edge, Image.new("L", image.size, outline[3]))
        )
        image.alpha_composite(layer)
    image = image.resize((width, height), Image.Resampling.LANCZOS)
    for node in nodes:
        if node["type"] != "text":
            continue
        images = dict(pack or {})
        for token, asset in (node.get("images") or {}).items():
            name = token.strip("[]").lower()
            if asset.get("path"):
                images[name] = asset["path"]
            else:
                images.pop(name, None)
        text = PillowText(
            node["font"],
            node["size"],
            node["outline"],
            images,
            emoji_font or visual.get("emoji_font"),
            fallback_fonts=fallback_fonts or visual.get("fallback_fonts"),
            layout_engine=layout_engine or visual.get("layout_engine"),
        )
        factory = text.factory
        for index, line in enumerate(str(node["text"]).split("\n") or [""]):
            sprite = factory.get_sprite_image(
                line,
                parse_color(node["color"]),
                event_pack=images or None,
                outline=node["outline"],
                outline_rgb=parse_color(node["outline_color"]),
                fit_width=node.get("width"),
            )
            sprite.putalpha(
                sprite.getchannel("A").point(
                    lambda value: round(value * node["opacity"])
                )
            )
            x = int(node["x"]) - (sprite.width if node["anchor"] == "top_right" else 0)
            image.alpha_composite(
                sprite,
                (x, int(node["y"] + index * node.get("line_height", node["size"]))),
            )
    return image


def rgba_to_yuv(
    image: Image.Image,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Convert RGBA pixels to BT.709 NV12-compatible planes."""
    values = np.asarray(image, dtype=np.float32)
    red = values[:, :, 0]
    green = values[:, :, 1]
    blue = values[:, :, 2]
    alpha = values[:, :, 3]
    y = np.clip(16 + 0.1826 * red + 0.6142 * green + 0.0620 * blue, 0, 255)
    u = np.clip(128 - 0.1006 * red - 0.3386 * green + 0.4392 * blue, 0, 255)
    v = np.clip(128 + 0.4392 * red - 0.3989 * green - 0.0403 * blue, 0, 255)
    return tuple(np.rint(plane).astype(np.uint8).reshape(-1) for plane in (y, u, v)) + (
        np.rint(alpha).astype(np.uint8).reshape(-1),
    )
