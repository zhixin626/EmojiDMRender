"""Shared 2D geometric specifications and vector primitives across all render backends."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

BEZIER_KAPPA = 0.5522847498
SUPPORTED_SHAPES = ("round_top", "round_bottom", "stadium", "round", "rect")


@dataclass(frozen=True)
class PillBox:
    """Computed bounding box and text anchor for a stadium pill badge."""

    width: int
    height: int
    text_x: float
    text_y: float
    radius: float


def pill_box(content_width: float, content_height: float, padding: float) -> PillBox:
    """Compute pill outer box, radius and inner text offset from content size."""
    pad = max(0.0, float(padding or 0.0))
    height = max(1.0, float(content_height) + 2.0 * pad)
    pad_x = height / 2.0
    width = max(int(round(float(content_width) + 2.0 * pad_x)), int(round(height)))
    return PillBox(
        width=width,
        height=int(round(height)),
        text_x=pad_x,
        text_y=pad,
        radius=pad_x,
    )


def pill_text_offset(height: float, padding: float) -> tuple[float, float]:
    """Return (text_x, text_y) inside a stadium pill of known outer height."""
    pad = max(0.0, float(padding or 0.0))
    return max(1.0, float(height)) / 2.0, pad


def corner_radii(
    width: float, height: float, radius: float, shape: str = "round"
) -> tuple[float, float, float, float]:
    """Return clamped (top_left, top_right, bottom_right, bottom_left) radii."""
    if shape not in SUPPORTED_SHAPES:
        raise ValueError(f"unsupported round shape: {shape}")
    w = max(0.0, float(width))
    h = max(0.0, float(height))
    if shape == "rect":
        return (0.0, 0.0, 0.0, 0.0)
    if shape == "stadium":
        r = min(w, h) / 2.0
        return (r, r, r, r)
    if shape == "round_top":
        r = min(max(0.0, float(radius)), w / 2.0, h)
        return (r, r, 0.0, 0.0)
    if shape == "round_bottom":
        r = min(max(0.0, float(radius)), w / 2.0, h)
        return (0.0, 0.0, r, r)
    r = min(max(0.0, float(radius)), w / 2.0, h / 2.0)
    return (r, r, r, r)


def rounded_rect_path(
    width: float,
    height: float,
    radius: float = 0.0,
    shape: str = "round",
) -> tuple[tuple, ...]:
    """Build closed 2D vector path commands ('m'/'l'/'b') for a shape."""
    w = max(0.0, float(width))
    h = max(0.0, float(height))
    tl, tr, br, bl = corner_radii(w, h, radius, shape)
    commands: list[tuple] = []

    def add_line(x: float, y: float) -> None:
        commands.append(("l", x, y))

    def add_cubic(x1: float, y1: float, x2: float, y2: float, x: float, y: float) -> None:
        commands.append(("b", x1, y1, x2, y2, x, y))

    commands.append(("m", tl, 0.0))
    if w - tr > tl:
        add_line(w - tr, 0.0)
    if tr > 0.0:
        k = BEZIER_KAPPA * tr
        add_cubic(w - tr + k, 0.0, w, tr - k, w, tr)
    if h - br > tr:
        add_line(w, h - br)
    if br > 0.0:
        k = BEZIER_KAPPA * br
        add_cubic(w, h - br + k, w - br + k, h, w - br, h)
    if w - bl > 0.0 and bl < w - br:
        add_line(bl, h)
    if bl > 0.0:
        k = BEZIER_KAPPA * bl
        add_cubic(bl - k, h, 0.0, h - bl + k, 0.0, h - bl)
    if h - tl > bl:
        add_line(0.0, tl)
    if tl > 0.0:
        k = BEZIER_KAPPA * tl
        add_cubic(0.0, tl - k, tl - k, 0.0, tl, 0.0)
    return tuple(commands)


def path_to_ass(commands: Iterable[tuple], precision: int = 2) -> str:
    """Serialize vector path commands into an ASS \\p1 drawing string."""
    def fmt(val: float) -> str:
        rounded = round(float(val), precision)
        if rounded == -0.0:
            rounded = 0.0
        return f"{rounded:g}"

    parts: list[str] = []
    for cmd in commands:
        op = cmd[0]
        if op == "m":
            parts.append(f"m {fmt(cmd[1])} {fmt(cmd[2])}")
        elif op == "l":
            parts.append(f"l {fmt(cmd[1])} {fmt(cmd[2])}")
        elif op == "b":
            parts.append(
                f"b {fmt(cmd[1])} {fmt(cmd[2])} "
                f"{fmt(cmd[3])} {fmt(cmd[4])} "
                f"{fmt(cmd[5])} {fmt(cmd[6])}"
            )
        else:
            raise ValueError(f"unsupported path command: {op}")
    return " ".join(parts)


def sample_path_points(
    commands: Iterable[tuple],
    scale: float = 1.0,
    steps: int = 16,
) -> list[tuple[float, float]]:
    """Sample vector path commands into scaled polygon vertices."""
    s = float(scale)
    n_steps = max(2, int(steps))
    points: list[tuple[float, float]] = []
    cx, cy = 0.0, 0.0
    for cmd in commands:
        op = cmd[0]
        if op == "m":
            cx, cy = cmd[1] * s, cmd[2] * s
            points.append((cx, cy))
        elif op == "l":
            nx, ny = cmd[1] * s, cmd[2] * s
            points.append((nx, ny))
            cx, cy = nx, ny
        elif op == "b":
            x1, y1 = cmd[1] * s, cmd[2] * s
            x2, y2 = cmd[3] * s, cmd[4] * s
            x3, y3 = cmd[5] * s, cmd[6] * s
            for step in range(1, n_steps + 1):
                t = step / n_steps
                u = 1.0 - t
                px = u**3 * cx + 3 * u**2 * t * x1 + 3 * u * t**2 * x2 + t**3 * x3
                py = u**3 * cy + 3 * u**2 * t * y1 + 3 * u * t**2 * y2 + t**3 * y3
                points.append((px, py))
            cx, cy = x3, y3
        else:
            raise ValueError(f"unsupported path command: {op}")
    return points
