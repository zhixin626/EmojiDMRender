"""平台无关的封面准备逻辑。

``cover.mode`` 支持以下模式：

* ``extract_frame``：从视频抽取一帧；
* ``render_template``：渲染纯模板封面；
* ``render_on_image``：优先使用 ``image`` 作为底图，未配置或文件不存在时从视频抽帧，
  再叠加渲染模板文字。

``mode`` 为空时直接使用 ``cover.image``；动态生成失败时若配置了有效 ``cover.image``
也会回退到该图片。上传及生成文件的清理由各 uploader 负责。
"""
import logging
import re
from datetime import datetime
from pathlib import Path

from .extract_frame import extract_best_frame
from .render_with_pillow import render_template_cover
from DMR.utils import replace_keywords

logger = logging.getLogger(__name__)

_DYNAMIC_MODES = {
    'extract_frame',
    'render_template',
    'render_on_image',
}


def _configured_image(cover, context):
    path = cover.get('image')
    if not path:
        return None
    return replace_keywords(str(path), context or {})


def prepare_cover(video_path, cover, stime=None, account='', context=None):
    """准备上传封面，返回 ``(路径, 是否为本次动态生成)``。

    ``cover`` 必须是包含 ``mode`` / ``image`` 等字段的字典。
    """
    if cover is None:
        cover = {}
    if not isinstance(cover, dict):
        raise TypeError('cover 必须是字典，请使用 cover.mode / cover.image 配置')

    mode = cover.get('mode')
    configured_image = _configured_image(cover, context)
    fallback_path = configured_image if (configured_image and Path(configured_image).is_file()) else None
    if mode in (None, ''):
        return configured_image, False
    if mode not in _DYNAMIC_MODES:
        choices = ', '.join(sorted(_DYNAMIC_MODES))
        raise ValueError(f'不支持的 cover.mode: {mode!r}，可选值为 {choices} 或空')

    out_dir = str(Path(video_path).parent)

    def _extract():
        try:
            return extract_best_frame(
                video_path,
                output_dir=out_dir,
                sample_count=cover.get('sample_count', 10),
                ratio=cover.get('ratio', '16/9'),
            )
        except Exception as e:
            logger.warning(f'封面帧提取失败: {e}')
            return None

    if mode == 'extract_frame':
        generated_path = _extract()
        return (generated_path, True) if generated_path else (fallback_path, False)

    # render_on_image 优先使用用户提供的 image；仅未提供或路径无效时才自动抽帧。
    # 所有权单独记录，绝不误删用户传入的原图。
    image_path = None
    generated_frame = False
    image_opacity = 0.2
    if mode == 'render_on_image':
        if fallback_path:
            image_path = fallback_path
        else:
            if configured_image:
                logger.warning(f'指定的 cover.image 不存在，改为从视频抽帧: {configured_image}')
            image_path = _extract()
            generated_frame = bool(image_path)
        try:
            image_opacity = float(cover.get('image_opacity', image_opacity))
        except (TypeError, ValueError):
            raise ValueError('cover.image_opacity 必须是 0 到 1 之间的数字')
        if not 0 <= image_opacity <= 1:
            raise ValueError('cover.image_opacity 必须在 0 到 1 之间')

    now = datetime.now()
    effective_stime = stime if stime is not None else (context or {}).get('stime')
    template_context = {**(context or {}), 'now': now, 'stime': effective_stime}
    time_template = cover.get('time_template')
    if time_template is None:
        time_template = (
            '{stime.month}月{stime.day}日'
            if hasattr(effective_stime, 'month') and hasattr(effective_stime, 'day')
            else '{NOW.MONTH}月{NOW.DAY}日'
        )
    year_value = cover.get('year')
    if year_value is None:
        year_value = effective_stime.year if hasattr(effective_stime, 'year') else now.year
    safe_account = re.sub(r'[\\/:*?"<>|]', '_', str(account))
    output_filename = f'cover_{safe_account}_{now.strftime("%Y%m%d_%H%M%S_%f")}.png'
    try:
        generated_path = render_template_cover(
            cover.get('name', '未知主播'),
            replace_keywords(
                str(time_template),
                template_context,
            ),
            cover.get('name_color', '#111111'),
            replace_keywords(str(year_value), template_context),
            output_dir=out_dir,
            image_path=image_path,
            image_opacity=image_opacity,
            output_filename=output_filename,
            edge=cover.get('edge', 0),
            font_path=cover.get('font'),
            year_font_path=cover.get('year_font'),
        )
        return generated_path, True
    except Exception as e:
        logger.warning(f'封面渲染失败: {e}')
        return fallback_path, False
    finally:
        # 自动抽出的帧只作为封面背景输入；用户传入的 image 不归程序所有。
        if generated_frame and image_path:
            try:
                Path(image_path).unlink()
            except OSError:
                pass
