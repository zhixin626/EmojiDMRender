"""Unified video/audio encoding option resolution for all render engines."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ResolvedEncoding:
    video_codec: str
    video_bitrate: str | None
    use_gpu_encode: bool
    hwaccel_args: list[str]
    vencoder: str
    vencoder_args: list[str]
    aencoder: str
    aencoder_args: list[str]
    audio_bitrate: str | None


def parse_bitrate(value: Any) -> int:
    """Parse bitrate strings such as ``6M``, ``320K``, or raw bps."""
    text = str(value).strip().upper()
    multiplier = 1
    if text.endswith("K"):
        multiplier = 1_000
        text = text[:-1]
    elif text.endswith("M"):
        multiplier = 1_000_000
        text = text[:-1]
    result = int(float(text) * multiplier)
    if result <= 0:
        raise ValueError(f"码率必须为正数，收到：{value!r}")
    return result


def resolve_encoding(
    video_codec: str = "h265",
    video_bitrate: Any = "6M",
    use_gpu_encode: Any = True,
    audio_mode: str = "aac",
    audio_bitrate: Any = "320K",
    *,
    allow_copy: bool = False,
    gpu_only: bool = False,
) -> ResolvedEncoding:
    """Map high-level user encoding settings into engine-specific parameters."""
    codec = str(video_codec or "h265").strip().lower()
    allowed_codecs = ("h264", "h265", "copy") if allow_copy else ("h264", "h265")
    if codec not in allowed_codecs:
        raise ValueError(
            f"不支持的 video_codec={video_codec!r}，仅支持：{' / '.join(allowed_codecs)}"
        )

    gpu_flag = bool(use_gpu_encode) if gpu_only is False else True
    vbit = (
        str(video_bitrate).strip()
        if codec != "copy" and video_bitrate not in (None, "", "none", "None")
        else None
    )
    if vbit is not None:
        parse_bitrate(vbit)

    if codec == "copy":
        hwaccel_args: list[str] = []
        vencoder = "copy"
        vencoder_args: list[str] = []
    elif gpu_only:
        hwaccel_args = []
        vencoder = "hevc_nvenc" if codec == "h265" else "h264_nvenc"
        vencoder_args = ["-b:v", vbit] if vbit else []
    elif gpu_flag:
        hwaccel_args = ["-hwaccel", "auto"]
        vencoder = "hevc_nvenc" if codec == "h265" else "h264_nvenc"
        vencoder_args = ["-b:v", vbit] if vbit else []
    else:
        hwaccel_args = []
        vencoder = "libx265" if codec == "h265" else "libx264"
        vencoder_args = ["-b:v", vbit] if vbit else []

    amode = str(audio_mode or "aac").strip().lower()
    if amode not in ("aac", "copy"):
        raise ValueError(
            f"不支持的 audio_mode={audio_mode!r}，仅支持：aac / copy"
        )
    if amode == "copy":
        aencoder = "copy"
        abit = None
        aencoder_args: list[str] = []
    else:
        aencoder = "aac"
        abit = (
            str(audio_bitrate).strip()
            if audio_bitrate not in (None, "", "none", "None")
            else None
        )
        if abit is not None:
            parse_bitrate(abit)
        aencoder_args = ["-b:a", abit] if abit else []

    return ResolvedEncoding(
        video_codec=codec,
        video_bitrate=vbit,
        use_gpu_encode=gpu_flag,
        hwaccel_args=hwaccel_args,
        vencoder=vencoder,
        vencoder_args=vencoder_args,
        aencoder=aencoder,
        aencoder_args=aencoder_args,
        audio_bitrate=abit,
    )
