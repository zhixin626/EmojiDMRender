"""CPU render engine: unified RenderPlan + atlas NV12 compositor."""

from __future__ import annotations

import json
import logging
import math
import os
import pathlib
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from typing import Any

import numpy as np

from DMR.utils import ToolsList, safe_filename
from DMR.utils.ffprobe import FFprobe, source_frame_rate
from ..core.base import BaseRender, RenderStopped
from ..core.encoding import resolve_encoding
from ..core.log import collect_issues, format_hms, format_size
from ..core.resolution import resolve_output_fps, resolve_render_canvas
from ..layout.models import RenderEvent
from ..sprite.atlas import (
    EventScanner,
    build_atlas,
    detect_platform,
    empty_atlas,
    log_render_start,
)

logger = logging.getLogger(__name__)


def _check_stop(stop_event: threading.Event | None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise RenderStopped("CPU render stopped by user")


def _read_exact(stream, view: memoryview) -> int:
    """Read up to len(view) bytes from a binary pipe, handling partial reads."""
    total = 0
    size = len(view)
    while total < size:
        n = stream.readinto(view[total:])
        if not n:
            break
        total += n
    return total


def _blend_nv12_cpu(
    y_plane: np.ndarray,
    uv_plane: np.ndarray,
    width: int,
    height: int,
    visible: list[tuple[RenderEvent, int, int, int]],
    atlas_y: np.ndarray,
    atlas_u: np.ndarray,
    atlas_v: np.ndarray,
    atlas_a: np.ndarray,
) -> None:
    """Composite visible atlas sprites onto a mutable NV12 frame in-place."""
    for event, x, y, event_alpha in visible:
        if event_alpha <= 0 or event.width <= 0 or event.height <= 0:
            continue
        dx0 = max(0, x)
        dy0 = max(0, y)
        dx1 = min(width, x + event.width)
        dy1 = min(height, y + event.height)
        if dx1 <= dx0 or dy1 <= dy0:
            continue

        sx0 = dx0 - x
        sy0 = dy0 - y
        sx1 = sx0 + (dx1 - dx0)
        sy1 = sy0 + (dy1 - dy0)

        off = event.offset
        end = off + event.width * event.height
        sa_2d = atlas_a[off:end].reshape(event.height, event.width)[sy0:sy1, sx0:sx1]
        if event_alpha < 255:
            a_u16 = (sa_2d.astype(np.uint16) * event_alpha + 127) // 255
        else:
            a_u16 = sa_2d.astype(np.uint16)
        if not np.any(a_u16):
            continue

        sy_2d = atlas_y[off:end].reshape(event.height, event.width)[sy0:sy1, sx0:sx1]
        su_2d = atlas_u[off:end].reshape(event.height, event.width)[sy0:sy1, sx0:sx1]
        sv_2d = atlas_v[off:end].reshape(event.height, event.width)[sy0:sy1, sx0:sx1]

        dst_y = y_plane[dy0:dy1, dx0:dx1]
        dst_y[...] = (
            dst_y.astype(np.uint16) * (255 - a_u16) + sy_2d.astype(np.uint16) * a_u16 + 127
        ) // 255

        ux0 = dx0 >> 1
        uy0 = dy0 >> 1
        ux1 = (dx1 + 1) >> 1
        uy1 = (dy1 + 1) >> 1
        uw = ux1 - ux0
        uh = uy1 - uy0
        top = dy0 & 1
        bottom = dy1 & 1
        left = dx0 & 1
        right = dx1 & 1
        if top or bottom or left or right:
            h_clip, w_clip = dy1 - dy0, dx1 - dx0
            a_grid = np.zeros((uh * 2, uw * 2), dtype=np.uint16)
            u_grid = np.zeros((uh * 2, uw * 2), dtype=np.uint16)
            v_grid = np.zeros((uh * 2, uw * 2), dtype=np.uint16)
            a_grid[top : top + h_clip, left : left + w_clip] = a_u16
            u_grid[top : top + h_clip, left : left + w_clip] = su_2d
            v_grid[top : top + h_clip, left : left + w_clip] = sv_2d
        else:
            a_grid = a_u16
            u_grid = su_2d.astype(np.uint16)
            v_grid = sv_2d.astype(np.uint16)

        a4 = a_grid.reshape(uh, 2, uw, 2)
        u4 = u_grid.reshape(uh, 2, uw, 2)
        v4 = v_grid.reshape(uh, 2, uw, 2)
        a_sum = a4.sum(axis=(1, 3))
        nz = a_sum > 0
        if not np.any(nz):
            continue

        u_sum = (u4 * a4).sum(axis=(1, 3))
        v_sum = (v4 * a4).sum(axis=(1, 3))
        alpha_uv = (a_sum[nz] + 2) // 4
        u_val = u_sum[nz] // a_sum[nz]
        v_val = v_sum[nz] // a_sum[nz]

        dst_uv = uv_plane[uy0:uy1, ux0:ux1]
        dst_u = dst_uv[:, :, 0]
        dst_v = dst_uv[:, :, 1]
        inv_a = 255 - alpha_uv
        dst_u[nz] = (dst_u[nz].astype(np.uint16) * inv_a + u_val * alpha_uv + 127) // 255
        dst_v[nz] = (dst_v[nz].astype(np.uint16) * inv_a + v_val * alpha_uv + 127) // 255


def _probe_av_difference(path: pathlib.Path) -> float | None:
    try:
        info = FFprobe.run_ffprobe(str(path))
    except Exception:
        return None
    streams = info.get("streams") or []
    durations = {}
    for stream in streams:
        codec_type = stream.get("codec_type")
        if codec_type in ("video", "audio") and codec_type not in durations:
            val = stream.get("duration")
            if val is not None:
                try:
                    durations[codec_type] = float(val)
                except (TypeError, ValueError):
                    pass
    if "video" in durations and "audio" in durations:
        return abs(durations["video"] - durations["audio"])
    return None


class CpuRender(BaseRender):
    """CPU danmaku renderer sharing RenderPlan + atlas sprites with GpuRender."""

    def __init__(self, **kwargs):
        self.options = dict(kwargs)
        self.stop_event = threading.Event()
        self.logger = logging.getLogger(__name__)
        self._dec_proc = None
        self._enc_proc = None

    def _terminate_procs(self) -> None:
        for proc in (self._dec_proc, self._enc_proc):
            if proc is None:
                continue
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._dec_proc = None
        self._enc_proc = None

    def render_one(self, video, output: str, progress_cb=None, **kwargs):
        merged = {**self.options, **kwargs}
        try:
            started = datetime.now()
            with collect_issues() as issues:
                result = self._render(video, output, progress_cb=progress_cb, **merged)
            video_seconds = result["frames"] / result["frame_rate"]
            wall_s = float(result.get("wall_s") or 0.0)
            details = [
                format_size(os.path.getsize(result["output"])),
                f"视频 {format_hms(video_seconds)}",
                f"用时 {format_hms(wall_s)}（{video_seconds / max(wall_s, 1e-9):.1f} 倍速）",
            ]
            if result.get("av_difference") is not None:
                details.append(f"音画差 {result['av_difference']:.2f} 秒")
            lines = [f"渲染完成（CPU）：{result['output']}", "  " + "，".join(details)]
            if issues:
                lines.append(
                    "  过程中："
                    + "、".join(
                        f"{kind} {count} {'个' if kind == '缺字' else '次'}"
                        for kind, count in issues.items()
                    )
                    + "（详见上方）"
                )
            self.logger.info("\n".join(lines))
            output_info = self.output_info(
                video,
                result["output"],
                (result["width"], result["height"]),
                started,
                duration=video_seconds,
            )
            return True, output_info
        except RenderStopped as error:
            error.__traceback__ = None
            return False, error
        except Exception as error:
            self.logger.warning("CPU render failed: %s", error)
            error.__traceback__ = None
            return False, error

    def _render(self, video: Any, output: str, progress_cb=None, **kwargs) -> dict[str, Any]:
        _check_stop(self.stop_event)
        source = pathlib.Path(getattr(video, "path", video))
        if not source.is_file():
            raise RuntimeError(f"不存在视频文件 {source}，跳过渲染.")

        valid_output = safe_filename(output)
        if valid_output != output:
            self.logger.warning(
                "输出文件名 %s 不合法或已存在，已更改为 %s.", output, valid_output
            )
            output = valid_output
        destination = pathlib.Path(output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if progress_cb:
            progress_cb(0.0)

        plan_source = render_plan = kwargs.get("render_plan")
        if render_plan and not isinstance(render_plan, dict):
            render_plan = json.loads(pathlib.Path(render_plan).read_text(encoding="utf-8"))

        source_fps = source_frame_rate(str(source))
        frame_rate = float(
            kwargs.get("fps") or resolve_output_fps(source_fps, kwargs.get("min_fps"))
        )
        source_duration = float(getattr(video, "duration", 0) or 0)
        if source_duration <= 0:
            source_duration = FFprobe.get_timeline_duration(str(source))

        max_frames = kwargs.get("max_frames")
        max_seconds = kwargs.get("max_seconds")
        if max_seconds:
            limit = max(1, int(round(float(max_seconds) * frame_rate)))
            max_frames = min(max_frames or limit, limit)
            if isinstance(render_plan, dict):
                render_plan = {
                    **render_plan,
                    "events": [
                        event
                        for event in render_plan.get("events", [])
                        if not event.get("path")
                        or float(event["path"][0][0]) < float(max_seconds)
                    ],
                }
        truncated = max_frames is not None

        source_res = FFprobe.get_resolution(str(source)) or getattr(video, "resolution", None)
        canvas = kwargs.get("canvas_resolution") or resolve_render_canvas(
            source_res,
            rescale_to_1080p=bool(kwargs.get("rescale_to_1080p", False)),
            rescale_orientation=kwargs.get("rescale_orientation", "auto"),
        )
        width, height = int(canvas[0]) // 2 * 2, int(canvas[1]) // 2 * 2
        if width <= 0 or height <= 0:
            width, height = 1920, 1080
        kwargs["canvas_resolution"] = (width, height)

        log_render_start(
            self.logger,
            video,
            source,
            render_plan,
            frame_rate,
            source_duration,
            kwargs,
            label="CPU",
        )

        atlas = kwargs.get("atlas")
        if atlas is None and kwargs.get("without_danmaku"):
            atlas = empty_atlas()
        if atlas is None:
            if not render_plan:
                raise ValueError("cpu_render requires a RenderPlan")
            platform = kwargs.get("platform") or detect_platform(
                getattr(video, "dm_file_id", None) or plan_source
            )
            pack = (
                pathlib.Path(kwargs["emoji_pack"])
                if kwargs.get("emoji_pack")
                else pathlib.Path("emoji_pack") / platform
            )
            atlas = build_atlas(
                render_plan,
                platform=platform,
                emoticon_dir=pack / "emoticon",
                stop_check=lambda: _check_stop(self.stop_event),
                pack_dir=str(pack),
                emoji_font=kwargs.get("emoji_font"),
                fallback_fonts=kwargs.get("fallback_fonts"),
                layout_engine=kwargs.get("layout_engine"),
                source=getattr(video, "dm_file_id", None),
            )
        _check_stop(self.stop_event)

        events = [RenderEvent.from_mapping(item) for item in atlas["events"]]
        scanner = EventScanner(events)
        atlas_y = np.ascontiguousarray(atlas["y"], dtype=np.uint8)
        atlas_u = np.ascontiguousarray(atlas["u"], dtype=np.uint8)
        atlas_v = np.ascontiguousarray(atlas["v"], dtype=np.uint8)
        atlas_a = np.ascontiguousarray(atlas["a"], dtype=np.uint8)

        ffmpeg_bin = kwargs.get("ffmpeg") or ToolsList.get("ffmpeg")
        enc = resolve_encoding(
            video_codec=kwargs.get("video_codec", "h265"),
            video_bitrate=kwargs.get("video_bitrate", "6M"),
            use_gpu_encode=kwargs.get("use_gpu_encode", True),
            audio_mode=kwargs.get("audio_mode", "aac"),
            audio_bitrate=kwargs.get("audio_bitrate", "320K"),
            allow_copy=False,
        )
        hwaccel_args = enc.hwaccel_args
        vencoder = enc.vencoder
        vencoder_args = enc.vencoder_args
        aencoder = enc.aencoder
        aencoder_args = enc.aencoder_args

        filters = [f"fps={frame_rate:.6g}"]
        if source_res is None or tuple(source_res[:2]) != (width, height):
            filters.extend(
                [
                    (
                        f"scale={width}:{height}:"
                        "force_original_aspect_ratio=decrease:"
                        "force_divisible_by=2"
                    ),
                    f"pad={width}:{height}:-1:-1:color=black",
                    "setsar=1",
                ]
            )

        dec_cmd = [
            ffmpeg_bin,
            "-v",
            "error",
            "-y",
            "-nostdin",
            *hwaccel_args,
            "-fflags",
            "+discardcorrupt+genpts",
            "-analyzeduration",
            "2147483647",
            "-probesize",
            "2147483647",
            "-i",
            str(source),
            "-vf",
            ",".join(filters),
            "-an",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "nv12",
            "pipe:1",
        ]

        expected = (
            int(round(source_duration * frame_rate)) if source_duration > 0 else None
        )
        if max_frames is not None:
            expected = min(expected, max_frames) if expected is not None else max_frames

        wall_start = time.perf_counter()
        frame_bytes = width * height * 3 // 2
        frame_buf = bytearray(frame_bytes)
        frame_view = memoryview(frame_buf)
        frame_arr = np.frombuffer(frame_buf, dtype=np.uint8)
        y_plane = frame_arr[: width * height].reshape(height, width)
        uv_plane = frame_arr[width * height :].reshape(height // 2, width // 2, 2)

        frames_written = 0
        last_pct = -1

        with tempfile.TemporaryDirectory(
            prefix=".cpu_render_", dir=str(destination.parent)
        ) as work_dir:
            partial = pathlib.Path(work_dir) / f"partial{destination.suffix or '.mp4'}"
            enc_cmd = [
                ffmpeg_bin,
                "-v",
                "error",
                "-y",
                "-nostdin",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "nv12",
                "-s",
                f"{width}x{height}",
                "-r",
                f"{frame_rate:.6g}",
                "-i",
                "pipe:0",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0?",
                "-c:v",
                vencoder,
                *vencoder_args,
                "-c:a",
                aencoder,
                *aencoder_args,
                "-video_track_timescale",
                "90000",
            ]
            if aencoder == "aac" and "-ar" not in aencoder_args:
                enc_cmd.extend(["-ar", "48000"])
            if truncated:
                enc_cmd.extend(["-t", f"{max_frames / frame_rate:.6f}"])
            enc_cmd.append(str(partial))

            with (
                tempfile.TemporaryFile() as dec_err,
                tempfile.TemporaryFile() as enc_err,
            ):
                self._dec_proc = subprocess.Popen(
                    dec_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=dec_err,
                    bufsize=frame_bytes * 4,
                )
                self._enc_proc = subprocess.Popen(
                    enc_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=enc_err,
                    bufsize=frame_bytes * 4,
                )
                try:
                    while True:
                        _check_stop(self.stop_event)
                        if max_frames is not None and frames_written >= max_frames:
                            break
                        got = _read_exact(self._dec_proc.stdout, frame_view)
                        if got == 0:
                            break
                        if got < frame_bytes:
                            raise RuntimeError(
                                f"解码器输出截断帧: {got}/{frame_bytes} 字节"
                            )
                        timestamp = frames_written / frame_rate
                        visible = scanner.visible(timestamp)
                        if visible:
                            _blend_nv12_cpu(
                                y_plane,
                                uv_plane,
                                width,
                                height,
                                visible,
                                atlas_y,
                                atlas_u,
                                atlas_v,
                                atlas_a,
                            )
                        self._enc_proc.stdin.write(frame_view)
                        frames_written += 1
                        if progress_cb and expected and frames_written % 30 == 0:
                            pct = min(99, int(frames_written * 100 / expected))
                            if pct != last_pct:
                                last_pct = pct
                                progress_cb(pct)

                    self._enc_proc.stdin.close()
                    if self._dec_proc.stdout:
                        self._dec_proc.stdout.close()
                    if truncated and self._dec_proc.poll() is None:
                        self._dec_proc.terminate()
                    dec_rc = self._dec_proc.wait()
                    enc_rc = self._enc_proc.wait()
                    _check_stop(self.stop_event)

                    if not truncated and dec_rc != 0:
                        dec_err.seek(0)
                        raise RuntimeError(
                            f"FFmpeg 解码失败 (code {dec_rc}): "
                            + dec_err.read().decode("utf-8", errors="replace")
                        )
                    if enc_rc != 0:
                        enc_err.seek(0)
                        raise RuntimeError(
                            f"FFmpeg 编码失败 (code {enc_rc}): "
                            + enc_err.read().decode("utf-8", errors="replace")
                        )
                except BaseException:
                    self._terminate_procs()
                    raise
                finally:
                    self._dec_proc = None
                    self._enc_proc = None

            av_difference = None if truncated else _probe_av_difference(partial)
            _check_stop(self.stop_event)
            partial.replace(destination)

        wall_s = time.perf_counter() - wall_start
        if progress_cb:
            progress_cb(100.0)
        return {
            "frames": frames_written,
            "wall_s": wall_s,
            "video": str(source),
            "output": str(destination),
            "width": width,
            "height": height,
            "frame_rate": frame_rate,
            "intentional_trim": truncated,
            "av_difference": av_difference,
            "atlas_bytes": atlas["atlas_bytes"],
        }

    def stop(self):
        self.stop_event.set()
        self._terminate_procs()
