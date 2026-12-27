# -*- coding: utf-8 -*-
import hashlib
import json
import logging
import os
import re
import requests
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from math import ceil
from os.path import basename, splitext
from pathlib import Path
from requests.adapters import HTTPAdapter

from DMR.utils import replace_keywords
from DMR.Cover import prepare_cover
from DMR.Login.cookiemgr import load_cookie_dict, PLATFORM_PREFIXES

try:
    from tqdm import tqdm
except ImportError:
    tqdm = None

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# AcFun 核心上传逻辑
# ---------------------------------------------------------------------------

_CHUNK_RETRY_BACKOFFS = (3, 6, 12, 20, 30, 30, 30)
_AUX_RETRY_BACKOFFS = (5, 10, 20)


class _AcFunClient:
    def __init__(self):
        self.stoped = False
        self.show_progress = False
        self.last_cover_url = ''
        self._last_upload_config = {}
        self._worker_local = threading.local()
        self._worker_sessions_lock = threading.Lock()
        self._worker_sessions = set()
        self._username = ''
        self._password = ''
        self._cookie_file = ''
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'Origin': 'https://member.acfun.cn',
            'Referer': 'https://member.acfun.cn/video/upload',
            'X-Requested-With': 'XMLHttpRequest',
        })
        self.upload_session = self._create_upload_session()
        self.LOGIN_URL    = 'https://id.app.acfun.cn/rest/web/login/signin'
        self.TOKEN_URL    = 'https://member.acfun.cn/video/api/getKSCloudToken'
        self.FRAGMENT_URL = 'https://mediacloud.kuaishou.com/api/upload/fragment'
        self.COMPLETE_URL = 'https://mediacloud.kuaishou.com/api/upload/complete'
        self.FINISH_URL   = 'https://member.acfun.cn/video/api/uploadFinish'
        self.C_VIDEO_URL  = 'https://member.acfun.cn/video/api/createVideo'
        self.C_DOUGA_URL  = 'https://member.acfun.cn/video/api/createDouga'
        self.QINIU_URL    = 'https://member.acfun.cn/common/api/getQiniuToken'
        self.GET_URL_AFTER= 'https://member.acfun.cn/common/api/getUrlAfterUpload'

    @staticmethod
    def _create_upload_session(pool_size: int = 4) -> requests.Session:
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
        s.mount('https://', adapter)
        s.mount('http://', adapter)
        return s

    def _reset_upload_session(self):
        old = getattr(self, 'upload_session', None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self.upload_session = self._create_upload_session()

    def _get_worker_upload_session(self) -> requests.Session:
        s = getattr(self._worker_local, 'session', None)
        if s is None:
            s = self._create_upload_session(pool_size=2)
            self._worker_local.session = s
            with self._worker_sessions_lock:
                self._worker_sessions.add(s)
        return s

    def _reset_worker_upload_session(self):
        old = getattr(self._worker_local, 'session', None)
        if old is not None:
            with self._worker_sessions_lock:
                self._worker_sessions.discard(old)
            try:
                old.close()
            except Exception:
                pass
        s = self._create_upload_session(pool_size=2)
        self._worker_local.session = s
        with self._worker_sessions_lock:
            self._worker_sessions.add(s)

    def _close_worker_upload_sessions(self):
        with self._worker_sessions_lock:
            sessions = list(self._worker_sessions)
            self._worker_sessions.clear()
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass
        self._worker_local = threading.local()

    def close_upload_sessions(self):
        old = getattr(self, 'upload_session', None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self._close_worker_upload_sessions()

    def _sleep_interruptible(self, seconds: float):
        deadline = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < deadline:
            if self.stoped:
                raise InterruptedError('上传已停止')
            remaining = deadline - time.monotonic()
            time.sleep(min(1.0, max(0.0, remaining)))
        if self.stoped:
            raise InterruptedError('上传已停止')

    def login(self, username: str, password: str, cookie_file: str = ''):
        self._username = username
        self._password = password
        self._cookie_file = cookie_file

        if cookie_file and self._load_cookies(cookie_file) and self._validate_session():
            logger.info('AcFun 使用已保存的 cookie 登录')
            return

        self._do_login()

    def _load_cookies(self, cookie_file: str) -> bool:
        if not os.path.exists(cookie_file):
            return False
        try:
            cookies = load_cookie_dict(cookie_file)
            self.session.cookies.update(cookies)
            return True
        except Exception as e:
            logger.warning(f'加载 cookie 失败: {e}')
            return False

    def _save_cookies(self):
        if not self._cookie_file:
            return
        try:
            os.makedirs(os.path.dirname(self._cookie_file) or '.', exist_ok=True)
            with open(self._cookie_file, 'w', encoding='utf-8') as f:
                json.dump(dict(self.session.cookies), f, ensure_ascii=False, indent=2)
            logger.debug(f'cookie 已保存到 {self._cookie_file}')
        except Exception as e:
            logger.warning(f'保存 cookie 失败: {e}')

    def _validate_session(self) -> bool:
        try:
            r = self.session.post(
                url=self.TOKEN_URL,
                data={'fileName': 'test', 'size': 1, 'template': '1'},
                timeout=10,
            )
            return r.status_code == 200 and 'taskId' in r.json()
        except Exception:
            return False

    def _do_login(self):
        r = self.session.post(
            url=self.LOGIN_URL,
            data={'username': self._username, 'password': self._password, 'key': '', 'captcha': ''},
        )
        resp = r.json()
        if resp.get('result') == 0:
            logger.info('AcFun 登录成功')
            self._save_cookies()
        else:
            raise RuntimeError(f'AcFun 登录失败: {r.text}')

    def get_token(self, filename: str, filesize: int, max_retries: int = 3) -> tuple:
        last_err = None
        for attempt in range(max_retries):
            if self.stoped:
                raise InterruptedError('上传已停止')
            try:
                r = self.session.post(
                    url=self.TOKEN_URL,
                    data={'fileName': filename, 'size': filesize, 'template': '1'},
                    timeout=30,
                )
                resp = r.json()
                if 'taskId' not in resp:
                    raise RuntimeError(f'getKSCloudToken 失败: {r.text}')
                self._last_upload_config = resp.get('uploadConfig') or {}
                return resp['taskId'], resp['token'], resp['uploadConfig']['partSize']
            except requests.exceptions.RequestException as e:
                last_err = e
                if attempt >= max_retries - 1:
                    raise
                delay = _AUX_RETRY_BACKOFFS[min(attempt, len(_AUX_RETRY_BACKOFFS) - 1)]
                logger.warning(f'getKSCloudToken 网络错误，第 {attempt + 1} 次重试（等待 {delay}s）: {e}')
                self._sleep_interruptible(delay)
        raise last_err

    def _resolve_upload_threads(self, threads, fragment_count: int) -> int:
        if threads is not None:
            try:
                resolved = max(1, min(int(threads), 8))
            except (TypeError, ValueError):
                resolved = 4
        else:
            parallel = (self._last_upload_config or {}).get('parallel')
            try:
                parallel_int = int(parallel) if parallel is not None else 0
            except (TypeError, ValueError):
                parallel_int = 0
            if parallel_int > 0:
                resolved = max(1, min(parallel_int, 6))
            else:
                resolved = 4
        return min(resolved, max(1, fragment_count))

    def upload_chunk(self, block: bytes, fragment_id: int, upload_token: str,
                     pbar=None, max_retries: int = 8, use_worker_session: bool = False):
        if self.stoped:
            raise InterruptedError('上传已停止')
        for attempt in range(max_retries):
            if self.stoped:
                raise InterruptedError('上传已停止')
            try:
                sess = self._get_worker_upload_session() if use_worker_session else self.upload_session
                r = sess.post(
                    url=self.FRAGMENT_URL,
                    params={'fragment_id': fragment_id, 'upload_token': upload_token},
                    data=block,
                    timeout=(10, 30),
                )
                if r.json()['result'] == 1:
                    if pbar:
                        pbar.update(1)
                    return
                else:
                    logger.warning(f'分块 {fragment_id + 1} 上传失败，第 {attempt + 1} 次重试: {r.text}')
                    if attempt < max_retries - 1:
                        self._sleep_interruptible(3)
            except requests.exceptions.RequestException as e:
                if use_worker_session:
                    self._reset_worker_upload_session()
                else:
                    self._reset_upload_session()
                logger.warning(f'分块 {fragment_id + 1} 网络错误，第 {attempt + 1} 次重试: {e}')
                if attempt == max_retries - 1:
                    raise
                delay = _CHUNK_RETRY_BACKOFFS[min(attempt, len(_CHUNK_RETRY_BACKOFFS) - 1)]
                self._sleep_interruptible(delay)
        raise RuntimeError(f'分块 {fragment_id + 1} 上传失败，已重试 {max_retries} 次')

    def complete(self, fragment_count: int, upload_token: str, max_retries: int = 3):
        last_err = None
        for attempt in range(max_retries):
            if self.stoped:
                raise InterruptedError('上传已停止')
            try:
                r = self.upload_session.post(
                    url=self.COMPLETE_URL,
                    params={'fragment_count': fragment_count, 'upload_token': upload_token},
                    timeout=60,
                )
                if r.json().get('result') != 1:
                    raise RuntimeError(f'complete 失败: {r.text}')
                return
            except requests.exceptions.RequestException as e:
                last_err = e
                self._reset_upload_session()
                if attempt >= max_retries - 1:
                    raise
                delay = _AUX_RETRY_BACKOFFS[min(attempt, len(_AUX_RETRY_BACKOFFS) - 1)]
                logger.warning(f'complete 网络错误，第 {attempt + 1} 次重试（等待 {delay}s）: {e}')
                self._sleep_interruptible(delay)
        raise last_err

    def upload_finish(self, task_id: int):
        for attempt in range(2):
            r = self.session.post(url=self.FINISH_URL, data={'taskId': task_id}, timeout=30)
            if r.status_code == 401 and attempt == 0:
                logger.warning('uploadFinish 返回 401，尝试重新登录...')
                self._do_login()
                continue
            if r.json().get('result') != 0:
                raise RuntimeError(f'uploadFinish 失败: {r.text}')
            return

    def create_video(self, video_key: int, filename: str) -> int:
        for attempt in range(2):
            r = self.session.post(
                url=self.C_VIDEO_URL,
                data={'videoKey': video_key, 'fileName': filename, 'vodType': 'ksCloud'},
                timeout=30,
            )
            if r.status_code == 401 and attempt == 0:
                logger.warning('createVideo 返回 401，session 可能已过期，尝试重新登录...')
                self._do_login()
                continue
            resp = r.json()
            if resp.get('result') != 0:
                raise RuntimeError(f'createVideo 失败: {r.text}')
            self.upload_finish(video_key)
            return resp['videoId']

    def upload_cover(self, image_path: str) -> str:
        """上传封面图片，返回封面 URL。image_path 为空时返回空字符串。"""
        if not image_path:
            return ''
        if self.stoped:
            raise InterruptedError('上传已停止')

        fname = os.path.basename(image_path)
        r = self.session.post(self.QINIU_URL, json={'fileName': fname}, timeout=30)
        r.raise_for_status()
        info = r.json()['info']
        upload_token = info['token']
        host = info['httpEndpointList'][0]
        base = f'https://{host}/api/upload'

        headers = {
            'Accept': 'application/json, text/plain, */*',
            'Accept-Encoding': 'gzip, deflate, br, zstd',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'Cache-Control': 'no-cache',
            'Origin': 'https://member.acfun.cn',
            'Referer': 'https://member.acfun.cn/',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36',
        }

        requests.get(f'{base}/resume', params={'upload_token': upload_token}, timeout=30).raise_for_status()

        with open(image_path, 'rb') as f:
            image_data = f.read()

        requests.post(
            f'{base}/fragment',
            params={'upload_token': upload_token, 'fragment_id': 0},
            data=image_data,
            headers=headers,
            timeout=30,
        ).raise_for_status()

        requests.post(
            f'{base}/complete',
            params={'fragment_count': 1, 'upload_token': upload_token},
            headers=headers,
            timeout=30,
        ).raise_for_status()

        ra = self.session.post(
            self.GET_URL_AFTER,
            data={'bizFlag': 'web-douga-cover', 'token': upload_token, 'fileName': fname},
            timeout=30,
        )
        ra.raise_for_status()
        j = ra.json()
        if j.get('result') != 0 or 'url' not in j:
            raise RuntimeError(f'getUrlAfterUpload 失败: {j}')
        return j['url']

    def _upload_pending_cover(self, image_path: str, title: str = '',
                              max_retries: int = 3, retry_delays=(2, 4)) -> str:
        """上传本地封面，带重试；最终失败返回空字符串，不阻塞视频上传。"""
        if not image_path:
            return ''
        last_err = None
        for attempt in range(1, max_retries + 1):
            if self.stoped:
                raise InterruptedError('上传已停止')
            try:
                return self.upload_cover(image_path)
            except InterruptedError:
                raise
            except Exception as e:
                last_err = e
                if attempt < max_retries and not self.stoped:
                    delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
                    logger.warning(
                        f'视频 {title} 封面上传失败 (第 {attempt}/{max_retries} 次): {e}，{delay}s 后重试'
                    )
                    self._sleep_interruptible(delay)
        logger.error(f'视频 {title} 封面设置失败 (共尝试 {max_retries} 次): {last_err}, 跳过设置.')
        return ''

    def create_douga(self, file_paths, title: str, channel_id: int,
                     cover: str = '', desc: str = '', dynamic: str = '',
                     tags: list = None, creation_type: int = 1,
                     original_link_url: str = '', original_declare=None,
                     watermark_position: int = 3, watermark_signature: bool = False,
                     progress_cb=None, threads: int = None) -> str:
        if tags is None:
            tags = []
        if isinstance(file_paths, str):
            file_paths = [file_paths]

        self.last_cover_url = ''
        cover_url = self._upload_pending_cover(cover, title=title) if cover else ''

        video_infos = []
        for idx, file_path in enumerate(file_paths):
            if self.stoped:
                raise InterruptedError('上传已停止')
            file_name = os.path.basename(file_path)
            file_size = os.path.getsize(file_path)
            task_id, token, part_size = self.get_token(file_name, file_size)
            fragment_count = ceil(file_size / part_size)
            workers = self._resolve_upload_threads(threads, fragment_count)

            logger.info(
                f'[P{idx+1}] 开始上传: {file_name} '
                f'({file_size / 1024**3:.2f} GB, {fragment_count} 块, {workers} 线程)'
            )
            if progress_cb:
                try:
                    progress_cb(0, idx + 1, len(file_paths))
                except Exception:
                    pass
            if self.show_progress and tqdm:
                pbar = tqdm(total=fragment_count, desc=f'[P{idx+1}] {file_name}', unit='块', ncols=80)
            else:
                pbar = None
            try:
                if workers <= 1:
                    with open(file_path, 'rb') as f:
                        for fragment_id in range(fragment_count):
                            chunk_data = f.read(part_size)
                            if not chunk_data:
                                break
                            self.upload_chunk(chunk_data, fragment_id, token, pbar)
                            if progress_cb:   # 回报百分比给 WebUI（按已传分块数算）
                                try:
                                    progress_cb(min(99, int((fragment_id + 1) / fragment_count * 100)),
                                                idx + 1, len(file_paths))
                                except Exception:
                                    pass
                else:
                    completed_chunks = 0
                    max_in_flight = workers * 2
                    in_flight = set()

                    def _collect_done(done_futures):
                        nonlocal completed_chunks
                        first_err = None
                        for fut in done_futures:
                            try:
                                fut.result()
                            except Exception as e:
                                if first_err is None:
                                    first_err = e
                            else:
                                completed_chunks += 1
                                if pbar:
                                    pbar.update(1)
                                if progress_cb:
                                    try:
                                        progress_cb(
                                            min(99, int(completed_chunks / fragment_count * 100)),
                                            idx + 1,
                                            len(file_paths),
                                        )
                                    except Exception:
                                        pass
                        if first_err is not None:
                            for pending_fut in in_flight:
                                pending_fut.cancel()
                            raise first_err

                    with ThreadPoolExecutor(max_workers=workers) as executor:
                        try:
                            with open(file_path, 'rb') as f:
                                for fragment_id in range(fragment_count):
                                    if self.stoped:
                                        raise InterruptedError('上传已停止')
                                    chunk_data = f.read(part_size)
                                    if not chunk_data:
                                        break
                                    fut = executor.submit(
                                        self.upload_chunk,
                                        chunk_data,
                                        fragment_id,
                                        token,
                                        None,
                                        8,
                                        True,
                                    )
                                    in_flight.add(fut)
                                    if len(in_flight) >= max_in_flight:
                                        done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                                        _collect_done(done)
                            while in_flight:
                                done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                                _collect_done(done)
                        except Exception:
                            for pending_fut in in_flight:
                                pending_fut.cancel()
                            raise
            finally:
                if pbar:
                    pbar.close()
                if workers > 1:
                    self._close_worker_upload_sessions()

            self.complete(fragment_count, token)
            video_id = self.create_video(task_id, file_name)
            if progress_cb:
                try:
                    progress_cb(100, idx + 1, len(file_paths))
                except Exception:
                    pass
            video_infos.append({'videoId': video_id, 'title': Path(file_path).stem})
            logger.info(f'[P{idx+1}] 上传完成，videoId={video_id}')

        if cover and not cover_url:
            logger.info('视频上传完成，提交前补试上传封面...')
            cover_url = self._upload_pending_cover(cover, title=title)
        self.last_cover_url = cover_url

        data = {
            'title': title,
            'description': desc,
            'fansOnlyDesc': dynamic,
            'tagNames': json.dumps(tags),
            'creationType': creation_type,
            'channelId': channel_id,
            'coverUrl': cover_url,
            'videoInfos': json.dumps(video_infos),
            'isJoinUpCollege': '0',
            'isSyncKs': 'false',
            'watermarkSetting': json.dumps({'position': watermark_position, 'withSignature': watermark_signature}),
        }
        if creation_type == 1:
            data['originalLinkUrl'] = original_link_url
            data['originalDeclare'] = str(original_declare) if original_declare is not None else '0'
        else:
            data['originalDeclare'] = str(original_declare) if original_declare is not None else '1'

        for attempt in range(2):
            r = self.session.post(url=self.C_DOUGA_URL, data=data, timeout=30)
            if r.status_code == 401 and attempt == 0:
                logger.warning('createDouga 返回 401，尝试重新登录...')
                self._do_login()
                continue
            try:
                resp = r.json()
            except Exception:
                raise RuntimeError(f'createDouga 响应非 JSON: {r.text}')
            if resp.get('result') == 0:
                ac_id = resp['dougaId']
                logger.info(f'投稿成功！AC号: {ac_id}，共 {len(video_infos)} P')
                return ac_id
            else:
                raise RuntimeError(f'createDouga 失败: {r.text}')


# ---------------------------------------------------------------------------
# DMR Uploader 接口
# ---------------------------------------------------------------------------

class acfun:
    def __init__(self,
                 account: str = None,
                 login_info: str = None,
                 **kwargs):
        if not account:
            raise ValueError('account 必须设置')

        self.account = account
        self.logger = logging.getLogger(__name__)
        self.stoped = False
        self._client = _AcFunClient()
        self._client.show_progress = bool(kwargs.get('show_progress', False))

        cookie_file = f'.login_info/{account}.json'

        if not self._client._load_cookies(cookie_file) or not self._client._validate_session():
            # account 配置里通常带 "A站_" 前缀（对应 .login_info 文件名），
            # 但 acfun_login.py 的命令行参数只认不带前缀的裸账号名，这里还原一下
            acfun_prefix = PLATFORM_PREFIXES['acfun']
            bare_account = account[len(acfun_prefix):] if account.startswith(acfun_prefix) else account
            raise RuntimeError(
                f'Cookie 无效或已过期，请在网页端 Cookie 列表点“更新”或“登录”，或运行 python DMR/Login/acfun_login.py {bare_account}\n'
                f'  cookie 文件: {cookie_file}'
            )
        self._client._cookie_file = cookie_file
        self.logger.info(f'AcFun 使用已保存的 cookie 登录 ({account})')

    @staticmethod
    def _safe_filename_part(value):
        return re.sub(r'[\\/:*?"<>|]', '_', str(value or 'unknown'))

    def _record_key(self, video_info):
        file_id = video_info.get('file_id') or video_info.get('dm_video_id')
        if not file_id:
            file_id = hashlib.sha1(os.path.abspath(video_info['path']).encode('utf-8')).hexdigest()[:16]
        return str(file_id)

    def _rename_generated_cover(self, cover_file, video_info, account):
        if not isinstance(cover_file, str) or not os.path.isfile(cover_file):
            return cover_file
        file_id = self._record_key(video_info)
        token = hashlib.sha1(f'{file_id}|{account}'.encode('utf-8')).hexdigest()[:8]
        video_stem = self._safe_filename_part(splitext(basename(video_info['path']))[0])
        account_part = self._safe_filename_part(account)
        ext = splitext(cover_file)[1] or '.jpg'
        destination = os.path.join(
            os.path.dirname(os.path.abspath(video_info['path'])),
            f'{video_stem}__{account_part}__{token}{ext}',
        )
        if os.path.abspath(cover_file) != os.path.abspath(destination):
            os.replace(cover_file, destination)
        return destination

    def format_config(self, config: dict, video_info=None, session: dict=None) -> dict:
        config = config.copy()
        # 合并会话级"格式化标本"，供 replace_keywords 解析
        video_info = {**(video_info or {}), **(session or {})}
        if config.get('title') and video_info:
            config['title'] = replace_keywords(config['title'], video_info, replace_invalid=True)
        if config.get('desc') and video_info:
            config['desc'] = replace_keywords(config['desc'], video_info)
        if config.get('dynamic') and video_info:
            config['dynamic'] = replace_keywords(config['dynamic'], video_info)
        return config

    def upload(self, files: list, session: dict=None, **kwargs) -> tuple:
        if not isinstance(files, list):
            files = [files]

        progress_cb   = kwargs.get('progress_cb')
        config        = self.format_config(kwargs, files[0] if files else None, session=session)
        file_paths    = [f.path for f in files]
        title         = config.get('title') or Path(file_paths[0]).stem
        channel_id    = int(config.get('channel_id', 218))
        creation_type = int(config.get('creation_type', 3))
        desc          = config.get('desc', '')
        tags          = config.get('tag', [])
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(',') if t.strip()]
        dynamic = config.get('dynamic', '')
        copyright = config.get('copyright', None)
        original_declare = int(copyright) if copyright is not None else None
        watermark_position  = int(config.get('watermark_position', 3))
        watermark_signature = bool(config.get('watermark_signature', False))
        # 封面完全由统一的 cover.mode / cover.path 决定，不再隐式抽帧。
        cover, generated_cover = prepare_cover(
            file_paths[0],
            config.get('cover'),
            stime=(session or {}).get('stime'),
            account=config.get('account', ''),
            context={**dict(files[0]), **(session or {})},
        )
        if generated_cover and cover:
            cover = self._rename_generated_cover(cover, files[0], config.get('account') or self.account)
        gen_cover = cover if generated_cover else None
        cover = cover or ''

        try:
            ac_id = self._client.create_douga(
                file_paths=file_paths,
                title=title,
                channel_id=channel_id,
                cover=cover,
                desc=desc,
                dynamic=dynamic,
                tags=tags,
                creation_type=creation_type,
                original_declare=original_declare,
                progress_cb=progress_cb,
                watermark_position=watermark_position,
                watermark_signature=watermark_signature,
                threads=config.get('threads'),
            )
            cover_failed = bool(cover and not getattr(self._client, 'last_cover_url', ''))
            if gen_cover:
                if cover_failed:
                    self.logger.warning(
                        f'视频已投稿成功 ({ac_id})，但封面上传失败，已保留本地封面文件供人工补传: {gen_cover}'
                    )
                else:
                    try:
                        os.remove(gen_cover)
                    except OSError:
                        pass
            return True, ac_id
        except InterruptedError:
            return False, '上传被中止', {'cover': gen_cover}
        except Exception as e:
            self.logger.exception(e)
            return False, e, {'cover': gen_cover}

    def stop(self):
        self.stoped = True
        self._client.stoped = True
        self._client.close_upload_sessions()

    def __del__(self):
        self.stop()
