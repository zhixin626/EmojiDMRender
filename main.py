import argparse
import os
import shutil
import sys
import time
os.chdir(os.path.dirname(os.path.abspath(__file__)))

VERSION = '1.0.0'

from DMR import DanmakuRender
from DMR.Config import Config
from DMR.utils.instance_lock import acquire_instance_lock, release_instance_lock
from DMR.utils.log_manager import configure_logging


def _init_default_configs(config_path: str, example_dir: str = 'configs_example', default_config: str = 'configs/global.yml') -> None:
    """首次使用默认配置路径启动时，从 configs_example/ 自动初始化 configs/。"""
    if os.path.normcase(os.path.abspath(config_path)) != os.path.normcase(os.path.abspath(default_config)):
        return
    if os.path.exists(config_path) or not os.path.isdir(example_dir):
        return

    target_dir = os.path.dirname(os.path.abspath(config_path))
    os.makedirs(target_dir, exist_ok=True)
    for name in sorted(os.listdir(example_dir)):
        src = os.path.join(example_dir, name)
        dst = os.path.join(target_dir, name)
        if os.path.isfile(src) and not os.path.exists(dst):
            shutil.copy2(src, dst)
    try:
        display_dir = os.path.relpath(target_dir)
    except ValueError:
        display_dir = target_dir
    print(f'[EmojiDanmakuRender] 首次运行，已自动从 {example_dir}/ 初始化配置目录 {display_dir}/，请按需编辑其中的配置。')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='configs/global.yml')
    parser.add_argument('--debug', action='store_true')
    parser.add_argument('--version', action='store_true')
    parser.add_argument('--skip_update', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.version:
        print(f'EmojiDanmakuRender {VERSION}.')
        print('https://github.com/zhixin626/EmojiDanmakuRender')
        sys.exit(0)

    _init_default_configs(args.config)

    locked, detail = acquire_instance_lock(args.config)
    if not locked:
        print(f'[EmojiDanmakuRender] 检测到{detail}，已阻止重复启动。')
        sys.exit(1)

    config = Config(args.config)

    logger = configure_logging(
        args.config,
        config.global_config.get("logging_args") or {},
    )

    logger.debug(f'VERSION: {VERSION}')

    dmr = DanmakuRender(config, logger=logger, debug=args.debug)
    dmr.start()

    try:
        while 1:
            time.sleep(60)
    except KeyboardInterrupt:
        dmr.stop()
        release_instance_lock()
        sys.exit(0)
