"""One timeline for the audio and video of a GPU render.

Live recordings jump their timestamps (pusher reconnects, CDN switches, slow
downloads) or drop video frames while audio stays continuous. ``render_audio``
decodes ahead and publishes audio timestamp resets and decoded PTS progress to
``SharedTimeline``:

- if both audio and video jump by > MAX_TIMESTAMP_GAP together, both tracks
  apply the same reset shift so they continue together in sync;
- if only the video jumps forward while audio remains continuous, it is a
  single-track video frame drop, so ``gpu_render.schedule_frames`` holds the
  last frame instead of cutting the timeline;
- smaller backward jumps (<= MAX_TIMESTAMP_GAP) drop repeated frames/samples,
  and smaller forward gaps hold the last video frame / pad audio silence.

Differences under ``tolerance`` (half an output video frame, the precision of
the video timeline) are timestamp jitter and keep the audio contiguous.
"""

from __future__ import annotations

import heapq
import logging
import pathlib
import threading
from fractions import Fraction
from typing import Iterator

import av
import numpy as np

from ..core.base import RenderInputError, RenderStopped

logger = logging.getLogger(__name__)

# A timestamp jump larger than this is a stream reset, not missing media;
# holding the last frame that long would freeze the video.
MAX_TIMESTAMP_GAP = 10.0
AUDIO_SAMPLE_FORMAT = "fltp"
FALLBACK_FRAME_SIZE = 1024


def _check_stop(stop_event):
    if stop_event is not None and stop_event.is_set():
        raise RenderStopped("GPU render stopped by user")


class SharedTimeline:
    """Timeline state shared between audio decoding and video scheduling.

    Audio runs ahead, publishing real timestamp resets and per-epoch source PTS
    watermarks; video queries whether an apparent gap matches an audio reset
    and publishes its final duration when encoding finishes.
    """

    def __init__(self):
        self._audio_resets: list[tuple[float, float, float]] = []
        self._segment_max_raw: list[float] = [float("-inf")]
        self._audio_decoded = False
        self._audio_error: BaseException | None = None
        self._end: float | None = None
        self._closed = False
        self._changed = threading.Condition()

    def advance_audio(self, raw_pts: float) -> None:
        with self._changed:
            if raw_pts > self._segment_max_raw[-1]:
                self._segment_max_raw[-1] = raw_pts
                self._changed.notify_all()

    def add_audio_reset(
        self, before_raw: float, after_raw: float, shift: float
    ) -> None:
        with self._changed:
            self._audio_resets.append((before_raw, after_raw, shift))
            self._segment_max_raw.append(after_raw)
            self._changed.notify_all()

    def finish_audio(self) -> None:
        with self._changed:
            self._audio_decoded = True
            self._changed.notify_all()

    def fail_audio(self, error: BaseException) -> None:
        with self._changed:
            self._audio_error = error
            self._audio_decoded = True
            self._changed.notify_all()

    def check_audio_error(self) -> None:
        if self._audio_error is not None:
            raise self._audio_error

    def close(self, end: float | None = None) -> None:
        """Video finished (end = its length) or failed (end = None)."""
        with self._changed:
            self._end = end
            self._closed = True
            self._changed.notify_all()

    def _wait(self, ready, stop_event, *, check_closed: bool = True):
        with self._changed:
            while not ready() and not (check_closed and self._closed):
                _check_stop(stop_event)
                self._changed.wait(0.2)

    def match_audio_reset(
        self,
        reset_index: int,
        prev_raw: float,
        next_raw: float,
        stop_event=None,
    ) -> float | None:
        """Return the audio shift if audio also reset around [prev_raw, next_raw]."""
        forward = next_raw > prev_raw
        with self._changed:
            while not (
                self._audio_error is not None
                or len(self._audio_resets) > reset_index
                or self._audio_decoded
                or (forward and self._segment_max_raw[reset_index] >= next_raw + 1.0)
            ):
                _check_stop(stop_event)
                self._changed.wait(0.2)
            if self._audio_error is not None:
                raise self._audio_error
            if len(self._audio_resets) > reset_index:
                a_before, a_after, a_shift = self._audio_resets[reset_index]
                if (
                    abs(a_before - prev_raw) <= MAX_TIMESTAMP_GAP
                    and abs(a_after - next_raw) <= MAX_TIMESTAMP_GAP
                ):
                    return a_shift
            return None

    def end(self, stop_event=None) -> float:
        self._wait(lambda: False, stop_event, check_closed=True)
        if self._end is None:
            raise RenderStopped("video render ended without a result")
        return self._end


class AudioWriter:
    """Encodes planar samples placed at absolute output sample positions."""

    def __init__(self, stream, container, layout: str, tolerance: int):
        self.stream = stream
        self.container = container
        self.layout = layout
        self.rate = stream.codec_context.sample_rate
        self.tolerance = tolerance
        self.written = 0
        self.encoded = 0
        self.pending: list[np.ndarray] = []
        self.pending_samples = 0
        context = stream.codec_context
        context.open()
        self.frame_size = context.frame_size or FALLBACK_FRAME_SIZE
        encoder_format = context.format.name
        self.convert = (
            None
            if encoder_format == AUDIO_SAMPLE_FORMAT
            else av.AudioResampler(
                format=encoder_format, layout=layout, rate=self.rate
            )
        )

    def place(self, samples: np.ndarray, start: int) -> None:
        gap = start - self.written
        if abs(gap) <= self.tolerance:
            gap = 0
        if gap > 0:
            self.silence(gap)
        elif gap < 0:
            samples = samples[:, -gap:]
        self._append(samples)

    def silence(self, count: int) -> None:
        channels = len(self.stream.codec_context.layout.channels)
        while count > 0:
            chunk = min(count, self.rate)
            self._append(np.zeros((channels, chunk), dtype=np.float32))
            count -= chunk

    def pad_to(self, total: int) -> None:
        if total > self.written:
            self.silence(total - self.written)

    def _append(self, samples: np.ndarray) -> None:
        if not samples.shape[1]:
            return
        self.pending.append(samples)
        self.pending_samples += samples.shape[1]
        self.written += samples.shape[1]
        while self.pending_samples >= self.frame_size:
            buffered = np.concatenate(self.pending, axis=1)
            self._encode(buffered[:, : self.frame_size])
            rest = buffered[:, self.frame_size :]
            self.pending = [rest] if rest.shape[1] else []
            self.pending_samples = rest.shape[1]

    def _encode(self, samples: np.ndarray) -> None:
    
        frame = av.AudioFrame.from_ndarray(
            np.ascontiguousarray(samples, dtype=np.float32),
            format=AUDIO_SAMPLE_FORMAT,
            layout=self.layout,
        )
        frame.sample_rate = self.rate
        frame.pts = self.encoded
        frame.time_base = Fraction(1, self.rate)
        self.encoded += samples.shape[1]
        for converted in self.convert.resample(frame) if self.convert else [frame]:
            for packet in self.stream.encode(converted):
                self.container.mux(packet)

    def flush(self) -> None:
        if self.pending_samples:
            self._encode(np.concatenate(self.pending, axis=1))
            self.pending, self.pending_samples = [], 0
        for packet in self.stream.encode(None):
            self.container.mux(packet)


def render_audio(
    source: pathlib.Path,
    output: pathlib.Path,
    origin: float,
    codec: str,
    bit_rate: int | None,
    options: dict[str, str],
    timeline: SharedTimeline,
    tolerance: float,
    stop_event=None,
    limit: float | None = None,
) -> float:
    """Decode the source audio, place it on the shared timeline and encode
    it to ``output``, padded with silence to the video length. Returns where
    the source audio ended on the timeline (seconds), before padding."""

    try:
        source_container = av.open(str(source))
    except av.FFmpegError as error:
        raise RenderInputError(f"failed to open audio source: {error}") from error

    with source_container as container:
        if not container.streams.audio:
            raise RenderInputError(f"missing audio stream: {source}")
        source_stream = container.streams.audio[0]
        rate = source_stream.codec_context.sample_rate
        layout = source_stream.codec_context.layout.name
        resampler = av.AudioResampler(
            format=AUDIO_SAMPLE_FORMAT, layout=layout, rate=rate
        )
        with av.open(str(output), "w") as target:
            stream = target.add_stream(codec, rate=rate)
            stream.codec_context.layout = layout
            if bit_rate:
                stream.codec_context.bit_rate = bit_rate
            if options:
                stream.codec_context.options = dict(options)
            writer = AudioWriter(stream, target, layout, round(tolerance * rate))
            shift = 0.0
            last_raw: float | None = None
            last_reported_raw = float("-inf")
            demux_aborted = False
            try:
                for frame in container.decode(source_stream):
                    _check_stop(stop_event)
                    expected = writer.written / rate
                    raw_pts = (
                        None
                        if frame.pts is None
                        else float(frame.pts * frame.time_base) - origin
                    )
                    relative = expected if raw_pts is None else raw_pts + shift
                    if (
                        raw_pts is not None
                        and abs(expected - relative) > MAX_TIMESTAMP_GAP
                    ):
                        before_raw = (
                            last_raw if last_raw is not None else expected - shift
                        )
                        shift = shift + expected - relative
                        relative = raw_pts + shift
                        timeline.add_audio_reset(before_raw, raw_pts, shift)
                        last_reported_raw = raw_pts
                    elif raw_pts is not None and raw_pts - last_reported_raw >= 0.5:
                        timeline.advance_audio(raw_pts)
                        last_reported_raw = raw_pts
                    if raw_pts is not None:
                        last_raw = raw_pts
                    # A preview (max_frames) needs no audio past its end; mux drops
                    # it anyway. Full renders keep going: where the source audio
                    # ends is what detects video lost at the end of the file.
                    if limit is not None and relative >= limit:
                        break
                    converted = [f.to_ndarray() for f in resampler.resample(frame)]
                    if converted:
                        writer.place(
                            np.concatenate(converted, axis=1), round(relative * rate)
                        )
            except IndexError as error:
                demux_aborted = True
                logger.warning(
                    "音频解封装提前结束（%s），将保留已解码音频: %s", source, error
                )
            except av.FFmpegError as error:
                raise RenderInputError(f"audio decode failed: {error}") from error
            for tail in resampler.resample(None):
                writer.place(tail.to_ndarray(), writer.written)
            content_end = writer.written / rate
            if last_raw is not None:
                timeline.advance_audio(last_raw)
            timeline.finish_audio()
            video_end = timeline.end(stop_event)
            if demux_aborted and video_end - content_end > MAX_TIMESTAMP_GAP:
                raise RenderInputError(
                    f"audio demux aborted early at {content_end:.1f}s (video {video_end:.1f}s)"
                )
            writer.pad_to(round(video_end * rate))
            writer.flush()
    return content_end


class AudioJob:
    """Runs render_audio beside the video encoder; join() returns its result
    or re-raises its error."""

    def __init__(self, **kwargs):
        self.error: BaseException | None = None
        self.content_end = 0.0
        self.thread = threading.Thread(target=self._run, kwargs=kwargs, daemon=True)
        self.thread.start()

    def _run(self, **kwargs):
        try:
            self.content_end = render_audio(**kwargs)
        except BaseException as error:
            self.error = error
            timeline = kwargs.get("timeline")
            if timeline is not None:
                timeline.fail_audio(error)

    def wait(self) -> None:
        self.thread.join()

    def join(self) -> float:
        self.wait()
        if self.error is not None:
            raise self.error
        return self.content_end


def mux_streams(
    bitstream: pathlib.Path,
    packet_times: list[int],
    bframes: int,
    frame_rate: float,
    audio: pathlib.Path,
    output: pathlib.Path,
    end: float,
    stop_event=None,
) -> None:
    """Write the encoded video (NVENC presentation indices, as in
    stamp_video) and the timeline audio into ``output`` in one pass. Audio
    packets starting at or after ``end`` (the video length) are dropped."""

    video_base = Fraction(1, 1) / Fraction(str(frame_rate))
    with av.open(str(bitstream)) as video_in, av.open(str(audio)) as audio_in, av.open(
        str(output), "w"
    ) as target:
        video_out = target.add_stream_from_template(
            video_in.streams.video[0], opaque=True
        )
        video_out.time_base = video_base
        audio_source = audio_in.streams.audio[0]
        audio_out = target.add_stream_from_template(audio_source, opaque=True)

        def video_packets() -> Iterator[tuple[float, int, object]]:
            count = 0
            for packet in video_in.demux(video=0):
                if not packet.size:
                    continue
                if count >= len(packet_times):
                    raise ValueError("more video packets than encoder timestamps")
                packet.pts = packet_times[count]
                packet.dts = count - bframes
                packet.duration = 1
                packet.time_base = video_base
                packet.stream = video_out
                yield float(packet.dts * video_base), 0, packet
                count += 1
            if count != len(packet_times):
                raise ValueError("video packet/timestamp count differs")

        def audio_packets() -> Iterator[tuple[float, int, object]]:
            for packet in audio_in.demux(audio_source):
                if not packet.size or packet.pts is None:
                    continue
                start = float(packet.pts * packet.time_base)
                if start >= end:
                    break
                packet.stream = audio_out
                yield float(packet.dts * packet.time_base), 1, packet

        for _, _, packet in heapq.merge(
            video_packets(), audio_packets(), key=lambda item: item[:2]
        ):
            _check_stop(stop_event)
            target.mux(packet)
