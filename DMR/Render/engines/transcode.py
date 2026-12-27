import copy
import os
import platform
import sys
import subprocess
import logging
import tempfile

from os.path import exists
from ..core.base import BaseRender
from ..core.encoding import resolve_encoding
from ..core.ffmpeg import RawFFmpegRender
from ..core.resolution import resolve_render_canvas
from DMR.utils import *


class Transcoder(BaseRender):
    def __init__(self,
                 video_codec: str = 'h265',
                 video_bitrate: str = '6M',
                 use_gpu_encode: bool = True,
                 audio_mode: str = 'aac',
                 audio_bitrate: str = '320K',
                 rescale_to_1080p: bool = False,
                 rescale_orientation: str = 'auto',
                 ffmpeg: str = None,
                 debug=False,
                 **kwargs
                 ):
        enc = resolve_encoding(
            video_codec=video_codec,
            video_bitrate=video_bitrate,
            use_gpu_encode=use_gpu_encode,
            audio_mode=audio_mode,
            audio_bitrate=audio_bitrate,
            allow_copy=True,
        )
        self.hwaccel_args = enc.hwaccel_args
        self.vencoder = enc.vencoder
        self.vencoder_args = enc.vencoder_args
        self.aencoder = enc.aencoder
        self.aencoder_args = enc.aencoder_args
        self.rescale_to_1080p = bool(rescale_to_1080p)
        self.rescale_orientation = rescale_orientation
        self.ffmpeg = ffmpeg if ffmpeg else ToolsList.get('ffmpeg')
        self.debug = debug

        self.logger = logging.getLogger(__name__)
        self.raw_ffmpeg = RawFFmpegRender(debug=self.debug)

    def render_helper(self, video: str, output: str, duration=None, progress_cb=None, canvas_resolution=None):
        ffmpeg_args = [self.ffmpeg, '-y', *self.hwaccel_args, '-fflags', '+discardcorrupt', '-i', video]
        if self.vencoder == 'copy':
            if self.rescale_to_1080p:
                self.logger.debug('video_codec=copy 跳过画布缩放对齐。')
        else:
            if self.rescale_to_1080p:
                width, height = canvas_resolution or resolve_render_canvas(
                    FFprobe.get_resolution(video),
                    rescale_to_1080p=True,
                    rescale_orientation=self.rescale_orientation,
                )
                filters = [
                    f'scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos',
                    f'pad={width}:{height}:-1:-1:color=black',
                    'setsar=1',
                ]
                ffmpeg_args += ['-vf', ','.join(filters)]

        ffmpeg_args += [
            '-c:v', self.vencoder,
            *self.vencoder_args,
        ]
        if self.vencoder != 'copy':
            ffmpeg_args += [
                '-pix_fmt', 'yuv420p',
                '-video_track_timescale', '90000',
            ]
        ffmpeg_args += [
            '-c:a', self.aencoder,
            *self.aencoder_args,
        ]
        if self.aencoder == 'aac':
            if '-ar' not in self.aencoder_args:
                ffmpeg_args += ['-ar', '48000']
            if '-ac' not in self.aencoder_args:
                ffmpeg_args += ['-ac', '2']
        ffmpeg_args.append(output)

        self.logger.info(f'开始转码: {output}')
        return self.raw_ffmpeg.call_ffmpeg(ffmpeg_args, progress_cb=progress_cb, duration=duration)

    def render_one(self, video: VideoInfo, output: str, progress_cb=None, **kwargs):
        if not exists(video.path):
            raise RuntimeError(f'不存在视频文件 {video}，跳过渲染.')
        valid_output = safe_filename(output)
        if valid_output != output:
            self.logger.warn(f'输出文件名 {output} 不合法或已存在，已更改为 {valid_output}.')
            output = valid_output

        canvas_resolution = None
        if self.vencoder != 'copy':
            source_res = getattr(video, 'resolution', None) or FFprobe.get_resolution(video.path)
            canvas_resolution = kwargs.get('canvas_resolution') or resolve_render_canvas(
                source_res,
                rescale_to_1080p=self.rescale_to_1080p,
                rescale_orientation=self.rescale_orientation,
            )

        start_time = datetime.now()
        duration = float(getattr(video, 'duration', 0) or 0)
        if duration <= 0:
            duration = FFprobe.get_timeline_duration(video.path)
        status, info = self.render_helper(video.path, output,
                                          duration=duration,
                                          progress_cb=progress_cb,
                                          canvas_resolution=canvas_resolution)
        if status:
            output_info:VideoInfo = copy.deepcopy(video)
            output_info.dtype = 'transcoded_video'
            output_info.path = output
            output_info.file_id = uuid()
            output_info.size = os.path.getsize(output)
            output_info.ctime = start_time
            output_info.dm_file_id = None
            output_info.src_video_id = video.file_id
            if canvas_resolution is not None:
                output_info.resolution = tuple(int(v) for v in canvas_resolution)
            return status, output_info
        else:
            return status, info

    def stop(self):
        self.logger.debug('ffmpeg render stop.')
        self.raw_ffmpeg.stop()
