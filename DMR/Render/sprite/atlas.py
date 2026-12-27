"""Build cached YUV+Alpha sprite atlases from a RenderPlan."""

from __future__ import annotations

import bisect
import json
import logging
import math
import os
import pathlib
import time
from typing import Any

import numpy as np
from DMR.EmojiPack.common import EmoticonStore

from ..core.encoding import resolve_encoding
from ..core.font import (
    _DRAW_CONTEXT,
    resolve_emoji_font,
    resolve_font,
    resolve_layout_engine,
)
from ..core.log import format_hms
from ..layout.models import RenderEvent, event_track
from .factory import SpriteFactory, load_pack
from .panel import draw_panel, parse_color, rgba_to_yuv

log = logging.getLogger("dmr.render.atlas")


def materialize_emoticons(visual: dict[str, Any], store: Any) -> None:
    """Resolve URL-only platform emoticons into the shared local cache."""
    assets = list((visual.get("images") or {}).values())
    for node in visual.get("nodes", []):
        assets.extend((node.get("images") or {}).values())
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("path") or not asset.get("url"):
            continue
        path = store.resolve(asset)
        if path:
            asset["path"] = path


def detect_platform(source_path):
    """Prefer structured metadata; retain ASS/legacy URL detection as fallback."""
    try:
        path = pathlib.Path(source_path)
        with path.open(encoding="utf-8-sig") as stream:
            metadata = {}
            try:
                if path.suffix.lower() == ".json":
                    metadata = json.load(stream)
                elif path.suffix.lower() == ".jsonl":
                    metadata = json.loads(next(line for line in stream if line.strip()))
            except (ValueError, StopIteration) as error:
                log.debug("平台头不可解析，使用旧格式匹配 (%s): %s", path, error)
            if (
                isinstance(metadata, dict)
                and isinstance(metadata.get("platform"), str)
                and metadata["platform"].strip()
            ):
                return metadata["platform"].strip().lower()
            stream.seek(0)
            head = stream.read(2000)
        if '"platform":"bilibili"' in head or '"platform": "bilibili"' in head:
            return "bilibili"
        if '"platform":"douyin"' in head or '"platform": "douyin"' in head:
            return "douyin"
        if '"platform":"douyu"' in head or '"platform": "douyu"' in head:
            return "douyu"
        if "bilibili.com" in head:
            return "bilibili"
        if "douyin.com" in head:
            return "douyin"
        if "douyu.com" in head:
            return "douyu"
    except (OSError, ValueError, TypeError, StopIteration) as error:
        log.debug("读取平台信息失败 (%s): %s", source_path, error)
    return ""


def build_atlas(
    plan_path,
    platform="bilibili",
    emoticon_dir=None,
    stop_check=None,
    pack_dir=None,
    emoji_font=None,
    source=None,
    progress_cb=None,
):
    """Build cached YUV+Alpha sprite planes from a RenderPlan."""
    plan = (
        plan_path
        if isinstance(plan_path, dict)
        else json.loads(pathlib.Path(plan_path).read_text(encoding="utf-8"))
    )
    emoticon_dir = emoticon_dir or pathlib.Path("emoji_pack") / platform / "emoticon"
    emoticon_store = EmoticonStore(str(emoticon_dir))
    emoji_name = resolve_emoji_font(emoji_font)
    platform_pack = load_pack(pack_dir or str(pathlib.Path("emoji_pack") / platform))
    factories: dict[tuple[Any, ...], SpriteFactory] = {}
    atlas: list[list[int]] = [[], [], [], []]
    metadata = []
    if source is None and not isinstance(plan_path, dict):
        source = plan_path
    source_name = os.path.basename(str(source)) if source else "未知文件"
    context_token = _DRAW_CONTEXT.set(None)
    events = plan.get("events", [])
    total_events = len(events)
    last_pct = -1
    last_report = 0.0
    if progress_cb and total_events > 0:
        try:
            progress_cb(0.0)
        except Exception:
            pass
    try:
        for idx, event in enumerate(events, 1):
            if stop_check:
                stop_check()
            path = event.get("path") or []
            _DRAW_CONTEXT.set(
                {"source": source_name, "start": float(path[0][0]) if path else 0.0}
            )
            visual = event.get("visual") or {}
            materialize_emoticons(visual, emoticon_store)
            bounds = event.get("bounds") or {}
            width = max(1, int(bounds.get("width", 1)))
            height = max(1, int(bounds.get("height", 1)))
            style = visual.get("style") or {}
            image_pack = {}
            for token, asset in (visual.get("images") or {}).items():
                key = str(token).strip("[]").lower()
                if asset.get("path"):
                    image_pack[key] = asset["path"]
            if visual.get("type") == "panel":
                image = draw_panel(
                    visual,
                    width,
                    height,
                    platform_pack,
                    emoji_font,
                )
                arrays = rgba_to_yuv(image)
            else:
                rgb = parse_color(style["color"])
                family = str(style["font"])
                bold = bool(style.get("bold", False))
                size = float(style["size"])
                font_name = resolve_font(family, bold)
                factory_key = (
                    font_name,
                    emoji_name,
                    size,
                )
                if factory_key not in factories:
                    factories[factory_key] = SpriteFactory(
                        font_name,
                        emoji_name,
                        platform_pack,
                        size,
                    )
                sprite = factories[factory_key].get_sprite(
                    visual.get("text", ""),
                    rgb,
                    pill=(
                        {
                            "color": list(
                                parse_color(visual["pill"].get("color", "#FFC0CB"))
                            ),
                            "pad": int(
                                visual["pill"].get("padding", visual["pill"].get("pad", 6))
                            ),
                            "border": int(visual["pill"].get("border", 1)),
                        }
                        if visual.get("pill")
                        else None
                    ),
                    event_pack=image_pack if visual.get("images") else None,
                    outline=style["outline"],
                    outline_rgb=parse_color(style["outline_color"]),
                    scroll_vertical_gap=float(visual.get("scroll_vertical_gap", 0)),
                )
                opacity = float(style["opacity"])
                arrays = (
                    sprite[0],
                    sprite[1],
                    sprite[2],
                    np.rint(sprite[3] * opacity * 255).astype(np.uint8),
                )
                width = int(sprite[4])
                height = int(sprite[5])
                arrays = tuple(
                    np.rint(array).astype(np.uint8).reshape(-1) for array in arrays
                )
            offset = len(atlas[0])
            for destination, source_arr in zip(atlas, arrays):
                destination.extend(source_arr.tolist())
            path = event.get("path") or []
            metadata.append(
                {
                    "id": event.get("id"),
                    "track": event_track(event),
                    "offset": offset,
                    "width": width,
                    "height": height,
                    "start": float(path[0][0]) if path else 0.0,
                    "end": float(path[-1][0]) if path else 0.0,
                    "path": path,
                    "motion": visual.get("motion") or {},
                }
            )
            if progress_cb and total_events > 0:
                pct = idx * 100.0 / total_events
                pct_int = int(pct)
                now = time.monotonic()
                if pct_int != last_pct and (now - last_report >= 0.25 or idx == total_events):
                    last_pct = pct_int
                    last_report = now
                    try:
                        progress_cb(pct)
                    except Exception:
                        pass
        if progress_cb and total_events > 0 and last_pct < 100:
            try:
                progress_cb(100.0)
            except Exception:
                pass
    finally:
        _DRAW_CONTEXT.reset(context_token)
    emoticon_store.save()
    return {
        "duration": plan["duration"],
        "events": metadata,
        **{
            key: np.asarray(values, dtype=np.uint8)
            for key, values in zip(("y", "u", "v", "a"), atlas)
        },
        "atlas_bytes": sum(len(values) for values in atlas),
    }


def empty_atlas():
    """Atlas of a plan without events: frames pass through untouched."""
    return {
        "duration": 0.0,
        "events": [],
        "atlas_bytes": 0,
        **{plane: np.zeros(0, dtype=np.uint8) for plane in ("y", "u", "v", "a")},
    }


def slide_alpha(motion: dict[str, Any], x: float) -> float:
    """Fade sliding panels by how far they are inside, like the ASS backend."""
    try:
        inside_x = float(motion["inside_x"])
        outside_x = float(motion["outside_x"])
    except (KeyError, TypeError, ValueError):
        return 1.0
    distance = inside_x - outside_x
    if math.isclose(distance, 0.0, abs_tol=1e-7):
        return 1.0
    return min(1.0, max(0.0, (float(x) - outside_x) / distance))


class EventScanner:
    """Maintain active events with a start-time scanline."""

    def __init__(self, events: list[RenderEvent]):
        self.events = events
        self.start_order = sorted(
            range(len(events)), key=lambda index: (events[index].start, index)
        )
        self.next_start = 0
        self.active: set[int] = set()
        self.active_order: list[tuple[int, int]] = []
        self.path_indices: dict[int, int] = {}
        self.last_timestamp = float("-inf")

    def _position(self, index: int, timestamp: float):
        event = self.events[index]
        path = event.path
        if not path:
            return None
        if timestamp <= path[0][0]:
            self.path_indices[index] = 0
            return int(round(path[0][1])), int(round(path[0][2]))
        segment = min(self.path_indices.get(index, 0), max(0, len(path) - 2))
        while segment + 1 < len(path) and timestamp > path[segment + 1][0]:
            segment += 1
        self.path_indices[index] = segment
        left = path[segment]
        if segment + 1 >= len(path):
            return int(round(left[1])), int(round(left[2]))
        right = path[segment + 1]
        span = max(1e-9, float(right[0]) - float(left[0]))
        ratio = (timestamp - float(left[0])) / span
        return int(round(left[1] + (right[1] - left[1]) * ratio)), int(
            round(left[2] + (right[2] - left[2]) * ratio)
        )

    def visible(self, timestamp: float) -> list[tuple[RenderEvent, int, int, int]]:
        """Advance the scanline, preserving source order within each layer."""
        if timestamp < self.last_timestamp:
            raise ValueError("RenderPlan timestamps must be monotonic")
        self.last_timestamp = timestamp
        while self.next_start < len(self.start_order):
            index = self.start_order[self.next_start]
            if self.events[index].start > timestamp:
                break
            self.active.add(index)
            bisect.insort(
                self.active_order,
                (self.events[index].z_order, index),
            )
            self.next_start += 1
        expired = {
            index for index in self.active if self.events[index].end <= timestamp
        }
        if expired:
            self.active.difference_update(expired)
            for index in expired:
                self.path_indices.pop(index, None)
            self.active_order = [
                item for item in self.active_order if item[1] not in expired
            ]
        visible = []
        for _, index in self.active_order:
            event = self.events[index]
            position = self._position(index, timestamp)
            if position is not None:
                alpha = slide_alpha(event.motion, position[0])
                visible.append(
                    (event, position[0], position[1], int(round(alpha * 255)))
                )
        return visible


def _video_task_tag(video) -> str:
    taskname = getattr(video, "taskname", None) or getattr(
        getattr(video, "streamer", None), "name", None
    )
    return f"[{taskname}] " if taskname else ""


def log_render_start(
    target_logger, video, source, plan, frame_rate, duration, kwargs, label: str = ""
) -> None:
    """Log render parameters as a single concise INFO line (fonts/layout at DEBUG)."""
    prefix = f"（{label}）" if label else ""
    parts = [f"{_video_task_tag(video)}开始渲染{prefix}：{source.name}"]
    if kwargs.get("without_danmaku") or not plan:
        parts.append("不烧弹幕")
    else:
        events = plan.get("events", [])
        parts.append(f"弹幕 {len(events)} 条")
    if duration > 0:
        note = "（时间线修正）" if kwargs.get("timeline_corrected") else ""
        if kwargs.get("max_seconds") and float(kwargs["max_seconds"]) < duration:
            note += f"，前 {format_hms(float(kwargs['max_seconds']))}"
        parts.append(f"时长 {format_hms(duration)}{note}")
    canvas = kwargs.get("canvas_resolution") or getattr(video, "resolution", None)
    size = f"{canvas[0]}x{canvas[1]} " if canvas else ""
    enc = resolve_encoding(
        video_codec=kwargs.get("video_codec", "h265"),
        video_bitrate=kwargs.get("video_bitrate", "6M"),
        use_gpu_encode=kwargs.get("use_gpu_encode", True),
        audio_mode=kwargs.get("audio_mode", "aac"),
        audio_bitrate=kwargs.get("audio_bitrate", "320K"),
        gpu_only=(label != "CPU"),
    )
    parts.append(
        f"{size}{frame_rate:g}fps {enc.vencoder}"
        f"{' ' + enc.video_bitrate if enc.video_bitrate else ''} / {enc.aencoder}"
        f"{' ' + enc.audio_bitrate if enc.audio_bitrate else ''}"
    )
    target_logger.info(" | ".join(parts))

    if plan and not kwargs.get("without_danmaku") and target_logger.isEnabledFor(logging.DEBUG):
        fonts = []
        for event in plan.get("events", []):
            visual = event.get("visual") or {}
            names = [(visual.get("style") or {}).get("font")]
            names += [node.get("font") for node in visual.get("nodes") or []]
            for font in names:
                if font and font not in fonts:
                    fonts.append(font)
        layout = resolve_layout_engine()
        emoji = os.path.basename(resolve_emoji_font(kwargs.get("emoji_font")))
        target_logger.debug(
            "%s字体：%s；emoji %s；排版 %s%s",
            _video_task_tag(video),
            "、".join(fonts) or "默认",
            emoji,
            layout,
            "（BASIC）" if layout == "BASIC" else "",
        )


def log_render_finish(
    target_logger,
    video,
    output_path: str,
    result: dict,
    size_str: str,
    duration_str: str,
    wall_str: str,
    *,
    label: str = "",
    issues: dict | None = None,
) -> None:
    """Log render completion as a single concise INFO line; omit negligible A/V diff."""
    video_seconds = result["frames"] / result["frame_rate"]
    wall_s = float(result.get("wall_s") or 0.0)
    prefix = f"（{label}）" if label else ""
    parts = [
        f"{_video_task_tag(video)}渲染完成{prefix}：{output_path}",
        size_str,
        f"时长 {duration_str}",
        f"用时 {wall_str}（{video_seconds / max(wall_s, 1e-9):.1f}x）",
    ]
    av_diff = result.get("av_difference")
    if av_diff is not None and abs(float(av_diff)) >= 0.05:
        parts.append(f"音画差 {float(av_diff):.2f}s")
    if issues:
        parts.append(
            "过程异常："
            + "、".join(
                f"{kind} {count} {'个' if kind == '缺字' else '次'}"
                for kind, count in issues.items()
            )
        )
    target_logger.info(" | ".join(parts))
