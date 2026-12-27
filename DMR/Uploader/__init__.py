import copy
import json
import logging
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from os.path import exists, join
from typing import Tuple

from DMR.utils import (
    PipeMessage,
    StreamerInfo,
    VideoInfo,
    atomic_json_dump,
    replace_keywords,
    uuid,
)
from .acfun import acfun
from .biliwebapi import BiliWebApi
from .bvid_history import write_period_bvid

# pending_uploads.json 存放目录：项目根下的 data/（与 Cleaner 一致，按端口隔离）
_PENDING_UPLOADS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    'data',
)

_TASK_RETRY_BACKOFFS = (60, 120, 240)
_VIDEO_DATETIME_FIELDS = ('ctime', 'segment_start_time')
_SESSION_DATETIME_FIELDS = ('stime', 'etime')
_PERSISTED_TASK_KEYS = (
    'uuid',
    'source',
    'request_id',
    'upload_group',
    'engine',
    'args',
    'files',
    'config',
    'status',
    'error',
    'extra',
    'created_at',
    'updated_at',
)


def _parse_datetime(value):
    if isinstance(value, datetime) or value is None:
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def _to_jsonable(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _to_jsonable(v) for k, v in value.items() if not str(k).startswith('_')}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(item) for item in value]
    return value


def _restore_video_info(raw):
    if isinstance(raw, VideoInfo):
        return raw
    if not isinstance(raw, dict):
        return raw
    data = copy.deepcopy(raw)
    if isinstance(data.get('streamer'), dict):
        data['streamer'] = StreamerInfo(**data['streamer'])
    if isinstance(data.get('resolution'), list):
        data['resolution'] = tuple(data['resolution'])
    for field in _VIDEO_DATETIME_FIELDS:
        if field in data:
            data[field] = _parse_datetime(data[field])
    return VideoInfo(**data)


def _serialize_task(task: dict) -> dict:
    payload = {}
    for key in _PERSISTED_TASK_KEYS:
        if key in task:
            payload[key] = _to_jsonable(task[key])
    return payload


def _restore_task(raw: dict) -> dict:
    task = copy.deepcopy(raw)
    for field in ('created_at', 'updated_at'):
        if field in task:
            task[field] = _parse_datetime(task[field])

    raw_files = task.get('files') or []
    restored_files = [_restore_video_info(f) for f in raw_files]
    task['files'] = restored_files

    cfg = task.get('config') if isinstance(task.get('config'), dict) else {}
    cfg['files'] = restored_files
    session = cfg.get('session')
    if isinstance(session, dict):
        for field in _SESSION_DATETIME_FIELDS:
            if field in session:
                session[field] = _parse_datetime(session[field])
    task['config'] = cfg

    if not isinstance(task.get('args'), dict):
        task['args'] = cfg.get('args', {}) or {}
    task['_independent_upload'] = True
    task['_held_in_liveevents'] = False
    task.pop('_uploader', None)
    task.pop('_cancelled', None)
    task.pop('_extra', None)
    task.setdefault('status', 'failed')
    return task


def _safe_remove_file(path):
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


class Uploader():
    def __init__(self,
                 pipe:Tuple[queue.Queue, queue.Queue],
                 nuploaders:int=1,
                 **kwargs,
                 ) -> None:
        
        self.nuploaders = int(nuploaders)
        self.send_queue, self.recv_queue = pipe
        self.logger = logging.getLogger(__name__)
        self.kwargs = kwargs

        self.stoped = True
        self._piperecvprocess = None
        self._uploader_pool = {}
        self.upload_tasks = {}
        self.failed_tasks = {}

        pending_file = kwargs.get('pending_file')
        if pending_file:
            self.failed_tasks_file = str(pending_file)
            os.makedirs(os.path.dirname(os.path.abspath(self.failed_tasks_file)), exist_ok=True)
        else:
            port = kwargs.get('port', '')
            suffix = f'_{port}' if port else ''
            os.makedirs(_PENDING_UPLOADS_DIR, exist_ok=True)
            self.failed_tasks_file = join(_PENDING_UPLOADS_DIR, f'pending_uploads{suffix}.json')
        
        self.upload_executors = ThreadPoolExecutor(max_workers=self.nuploaders)
        self._lock = threading.Lock()
        self.load_failed_tasks()

    def load_failed_tasks(self):
        if exists(self.failed_tasks_file):
            try:
                with open(self.failed_tasks_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    items = data.items()
                elif isinstance(data, list):
                    items = ((item.get('uuid'), item) for item in data if isinstance(item, dict) and item.get('uuid'))
                else:
                    items = ()
                for task_uuid, raw_task in items:
                    if not isinstance(raw_task, dict):
                        continue
                    raw_task.setdefault('uuid', task_uuid)
                    task = _restore_task(raw_task)
                    if not task.get('error'):
                        task['error'] = '程序重启前任务尚未完成，可点击重试继续上传'
                    task['status'] = 'failed'
                    self.failed_tasks[task_uuid] = task
                if self.failed_tasks:
                    self.logger.info(f'已从 {self.failed_tasks_file} 恢复 {len(self.failed_tasks)} 个未完成/失败上传任务。')
            except Exception as e:
                self.logger.error(f'加载未完成上传任务失败: {e}')

    def _save_pending_locked(self):
        """在已持有 self._lock 的前提下，将进行中与失败/挂起的上传任务原子落盘。"""
        merged = {}
        for task_uuid, task in self.failed_tasks.items():
            merged[task_uuid] = _serialize_task(task)
        for task_uuid, task in self.upload_tasks.items():
            merged[task_uuid] = _serialize_task(task)
        try:
            atomic_json_dump(self.failed_tasks_file, merged)
        except Exception as e:
            self.logger.error(f'保存未完成上传任务失败: {e}')

    def save_failed_tasks(self):
        with self._lock:
            self._save_pending_locked()

    def build_failed_display_info(self, task: dict) -> dict:
        cfg = task.get('config') if isinstance(task.get('config'), dict) else {}
        args = task.get('args') if isinstance(task.get('args'), dict) else (cfg.get('args') or {})
        session = cfg.get('session') if isinstance(cfg.get('session'), dict) else {}
        files = task.get('files') or []
        first_file = dict(files[0]) if files and isinstance(files[0], dict) else {}
        fmt = {**first_file, **session}

        def _fmt(key):
            tpl = args.get(key)
            if not tpl:
                return ''
            try:
                return replace_keywords(tpl, fmt)
            except Exception:
                return str(tpl)

        extra = task.get('extra') if isinstance(task.get('extra'), dict) else {}
        return {
            'files': [getattr(f, 'path', None) for f in files],
            'account': args.get('account'),
            'title': _fmt('title'),
            'desc': _fmt('desc'),
            'dynamic': _fmt('dynamic'),
            'cover': extra.get('cover'),
            'error': str(task.get('error') or '上传失败，可点击重试'),
        }

    def retry_task(self, uuid):
        with self._lock:
            if uuid in self.failed_tasks:
                task = self.failed_tasks.pop(uuid)
                task.pop('_cancelled', None)
                task.pop('_uploader', None)
                task.pop('_extra', None)
                task.pop('progress', None)
                task['error'] = ''
                task['status'] = 'waiting'
                task['updated_at'] = datetime.now()
                task['_independent_upload'] = True
                task['_held_in_liveevents'] = False
                self.upload_tasks[task['uuid']] = task
                self._save_pending_locked()
                try:
                    self.upload_executors.submit(self._upload_subprocess, task)
                except Exception as e:
                    self.upload_tasks.pop(task['uuid'], None)
                    task['status'] = 'failed'
                    task['error'] = str(e)
                    task['updated_at'] = datetime.now()
                    self.failed_tasks[task['uuid']] = task
                    self._save_pending_locked()
                    self.logger.error(f'重新提交上传任务 {uuid} 失败: {e}')
                    return False
                return True
            return False

    def delete_failed_task(self, uuid):
        with self._lock:
            task = self.failed_tasks.pop(uuid, None)
            if task is not None:
                extra = task.get('extra') if isinstance(task.get('extra'), dict) else {}
                _safe_remove_file(extra.get('cover'))
                self._save_pending_locked()
                return True
            return False

    def resolve_pending_by_request(self, request_id: str) -> bool:
        """清理 liveevents 已人工处理（重试/已完成/忽略）的对应持久化上传记录。"""
        if not request_id:
            return False
        removed = False
        with self._lock:
            to_delete = [
                task_uuid
                for task_uuid, task in self.failed_tasks.items()
                if task.get('request_id') == request_id
            ]
            for task_uuid in to_delete:
                self.failed_tasks.pop(task_uuid, None)
                removed = True
            if removed:
                self._save_pending_locked()
        return removed

    def stop_task(self, uuid):
        """手动停止一个正在排队或正在上传的任务。"""
        with self._lock:
            task = self.upload_tasks.get(uuid)
            if not task:
                return False
            task['_cancelled'] = True
            task['status'] = 'cancelled'
            uploader = task.get('_uploader')
            upload_group = task.get('upload_group')

        # 在锁外停止底层上传进程，避免阻塞
        if uploader is not None:
            try:
                uploader.stop()
            except Exception as e:
                self.logger.warning(f'停止上传任务 {uuid} 时出错: {e}')
            # 该 group 的上传器实例已被打断，移出池子，后续任务会重建一个干净的实例
            with self._lock:
                pooled = self._uploader_pool.get(upload_group)
                if pooled and pooled['class'] is uploader:
                    self._uploader_pool.pop(upload_group, None)
        else:
            # 还在排队、尚未开始上传：直接从队列移除（执行线程启动时会因 _cancelled 标志跳过）
            with self._lock:
                self.upload_tasks.pop(uuid, None)
                self._save_pending_locked()

        self.logger.info(f'已发送停止指令到上传任务 {uuid}.')
        return True

    def _pipeRecvMonitor(self):
        while self.stoped == False and self.recv_queue is not None:
            message:PipeMessage = self.recv_queue.get()
            try:
                if message.target == 'uploader':
                    if message.event == 'newtask':
                        self.add_task(message)
                    elif message.event == 'resolve_pending':
                        req_id = (message.data or {}).get('request_id') if isinstance(message.data, dict) else None
                        self.resolve_pending_by_request(req_id)
            except Exception as e:
                self.logger.error(f'Message:{message} raise an error.')
                self.logger.exception(e)

    def start(self):
        self.stoped = False
        self._piperecvprocess = threading.Thread(target=self._pipeRecvMonitor, daemon=True)
        self._piperecvprocess.start()

    def _free_uploader_pool(self):
        expired = []
        with self._lock:
            for upload_group in list(self._uploader_pool.keys()):
                expire = self._uploader_pool[upload_group]['expire']
                if expire > 0 and time.time() - self._uploader_pool[upload_group]['ctime'] > expire:
                    expired.append(self._uploader_pool.pop(upload_group)['class'])
                    self.logger.debug(f'Uploader {upload_group} expired and removed.')
        for instance in expired:
            try:
                instance.stop()
            except Exception as e:
                self.logger.debug(f'停止过期上传器失败: {e}')

    def add_task(self, msg:PipeMessage):
        now = datetime.now()
        with self._lock:
            # 这里的msg是liveevents里checkforupload里构造的upload_msg
            # 这里的config是 upload_msg 里的 data
            config = msg.data
            task = {
                'uuid': uuid(),
                'source': msg.source,
                'request_id': msg.request_id,
                'upload_group': config.get('upload_group'),
                'engine': config.get('engine', 'biliwebapi'),
                'args': config.get('args', {}),
                'files': config.get('files'),
                'config': config, # task里的config是 upload_msg 里的 data
                'status': 'waiting',
                'error': '',
                'extra': None,
                'created_at': now,
                'updated_at': now,
                '_independent_upload': False,
                '_held_in_liveevents': False,
            }
            self.upload_tasks[task['uuid']] = task
            self._save_pending_locked()
            self.upload_executors.submit(self._upload_subprocess, task)

    def _pipeSend(self, event, msg, target='engine', request_id=None, dtype=None, data=None, **kwargs):
        if self.send_queue:
            msg = PipeMessage(
                source='uploader',
                target=target,
                event=event,
                request_id=request_id,
                msg=msg,
                dtype=dtype,
                data=data,
                **kwargs,
            )
            self.send_queue.put(msg)

    def _record_independent_bvid(self, task: dict, bvid: str):
        if task.get('engine') != 'biliwebapi' or not bvid:
            return
        cfg = task.get('config') if isinstance(task.get('config'), dict) else {}
        args = task.get('args') if isinstance(task.get('args'), dict) else (cfg.get('args') or {})
        period = args.get('auto_append_period')
        if period not in ('monthly', 'daily'):
            return
        if bvid == args.get('base_bvid', ''):
            return
        output_dir = cfg.get('output_dir')
        session = cfg.get('session') if isinstance(cfg.get('session'), dict) else {}
        stime = session.get('stime')
        if not output_dir or not stime:
            return
        try:
            account = args.get('account')
            account_tag = f'[{account}] ' if account else ''
            write_period_bvid(output_dir, stime, bvid, period=period, account=account)
            self.logger.info(f"{account_tag}独立重试上传成功，已补写 {period} bvid 历史: {bvid}")
        except Exception as e:
            self.logger.error(f"独立重试补写 bvid 历史失败: {e}")

    def _gather(self, task, status, desc=''):
        is_independent = bool(task.get('_independent_upload'))
        with self._lock:
            self.upload_tasks.pop(task['uuid'], None)
            if status == 'cancelled':
                task['status'] = 'failed'
                task['error'] = '已手动停止'
                task['extra'] = task.get('_extra')
                task['updated_at'] = datetime.now()
                task['_held_in_liveevents'] = not is_independent
                self.failed_tasks[task['uuid']] = task
                self._save_pending_locked()
                if not is_independent:
                    # 手动停止：和失败一样挂到人工处理队列（可重试），故带上 config/extra 让 WebUI 填充标题简介
                    self._pipeSend(
                        event='error',
                        msg=f"上传已被手动停止: {[f.path for f in task['files']]}",
                        target=task['source'],
                        request_id=task['request_id'],
                        dtype='dict',
                        data={'config': task.get('config', {}), 'error': '已手动停止', 'extra': task.get('_extra')},
                    )
            elif status == 'error':
                task['status'] = 'failed'
                task['error'] = str(desc)
                task['extra'] = task.get('_extra')
                task['updated_at'] = datetime.now()
                task['_held_in_liveevents'] = not is_independent
                self.failed_tasks[task['uuid']] = task
                self._save_pending_locked()
                if not is_independent:
                    # 上传失败交由 liveevents 挂起转人工（见 onUploadError），同时持久化防重启丢失
                    self._pipeSend(
                        event='error',
                        msg=f"上传视频 {[f.path for f in task['files']]} 时出现错误:{desc}",
                        target=task['source'],
                        request_id=task['request_id'],
                        dtype='dict',
                        # 带上 config（含 args/session）和 extra（如生成的封面路径），供 liveevents 挂起展示
                        data={'config': task.get('config', {}), 'error': str(desc), 'extra': task.get('_extra')},
                    )
            else:
                self.failed_tasks.pop(task['uuid'], None)
                self._save_pending_locked()
                if not is_independent:
                    self._pipeSend(
                        event='end',
                        msg=f"视频 {[f.path for f in task['files']]} 上传完成: {desc}",
                        target=task['source'],
                        request_id=task['request_id'],
                        dtype='dict',
                        data={
                            'config': task['config'], # task里的config是 upload_msg 里的 data
                            "bvid":desc, # zhixin 增加bvid
                        },
                    )

        if status not in ('cancelled', 'error') and is_independent:
            args = task.get('args') if isinstance(task.get('args'), dict) else {}
            account = args.get('account')
            account_tag = f'[{account}] ' if account else ''
            files = task.get('files') or []
            taskname = (getattr(files[0], 'taskname', None) if files else None) or str(task.get('source', '')).split('/', 1)[-1]
            prefix = f'{account_tag}{taskname}: ' if taskname else account_tag
            self.logger.info(f"{prefix}视频 {[f.path for f in files]} 上传完成: {desc}.")
            self._record_independent_bvid(task, str(desc))

    def _sleep_interruptible(self, task: dict, seconds: float) -> bool:
        """可被 task._cancelled 或 self.stoped 中断的退避等待。返回 True 表示被中断。"""
        deadline = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < deadline:
            if task.get('_cancelled') or self.stoped:
                return True
            remaining = deadline - time.monotonic()
            time.sleep(min(1.0, max(0.0, remaining)))
        return bool(task.get('_cancelled') or self.stoped)

    def _create_uploader(self, engine: str, upload_args: dict):
        if engine == 'biliwebapi':
            return BiliWebApi(**upload_args)
        if engine == 'acfun':
            return acfun(**upload_args)
        raise ValueError(f'Unknown engine: {engine}')

    def _upload_subprocess(self, task): # 这里的task是add_task里构造的那个字典
        if task.get('_cancelled'):       # 启动前已被手动停止，直接跳过
            self._gather(task, 'cancelled')
            return
        with self._lock:
            task['status'] = 'uploading'
            task['updated_at'] = datetime.now()
            self._save_pending_locked()
        try:
            upload_args = task['args']  # 重要参数传入上传器（初始化 + upload 函数）
            upload_group:str = task['upload_group']

            # 先短持锁查池；未命中时在锁外实例化上传器，避免网络/登录 I/O 阻塞全局入队、停止与 WebUI
            with self._lock:
                pooled = self._uploader_pool.get(upload_group)
                if pooled:
                    target_uploader = pooled['class']
                    pooled['ctime'] = time.time()
                else:
                    target_uploader = None

            if target_uploader is None:
                candidate = self._create_uploader(task['engine'], upload_args)
                extra_to_stop = None
                with self._lock:
                    pooled = self._uploader_pool.get(upload_group)
                    if pooled:
                        target_uploader = pooled['class']
                        pooled['ctime'] = time.time()
                        extra_to_stop = candidate
                    else:
                        target_uploader = candidate
                        self._uploader_pool[upload_group] = {
                            'class': target_uploader,
                            'ctime': time.time(),
                            'expire': task.get('expire', 7*24*3600)
                        }
                if extra_to_stop is not None:
                    try:
                        extra_to_stop.stop()
                    except Exception:
                        pass

            task['_uploader'] = target_uploader   # 记录底层上传器，便于手动停止

            # 取得上传器后、真正开始上传前再次检查是否已被手动停止
            if task.get('_cancelled'):
                self._gather(task, 'cancelled')
                self._free_uploader_pool()
                return

            files = task['files']
            taskname = (getattr(files[0], 'taskname', None) if files else None) or str(task.get('source', '')).split('/', 1)[-1]
            tag = f"[{taskname}] " if taskname else ""
            retry = upload_args.get('retry', 0)
            attempt = 0
            status = info = None
            extra = None        # 引擎失败时可能返回的第三元素（如 biliwebapi 带回生成的封面路径）

            # 上传进度回调：各引擎按块/字节回报，写进共享的 task 字典供 WebUI 读取展示
            def on_progress(pct, file_idx, n_files):
                task['progress'] = (f'{file_idx}/{n_files} {pct}%' if n_files > 1 else f'{pct}%')

            while retry >= 0:
                task['progress'] = None
                try:
                    self.logger.info(
                        f"{tag}正在将投稿任务交给 {task['engine']} 处理: "
                        f"{[f.path for f in files]} (账号: {upload_args.get('account')})"
                    )
                    # logging.debug(task)
                    res = target_uploader.upload(files=files,
                                                 session=task['config'].get('session'),
                                                 output_dir=task['config'].get('output_dir'),
                                                 progress_cb=on_progress,
                                                 **upload_args)

                    if len(res) == 3:
                        status, info, extra = res
                    else:
                        status, info = res
                        extra = None

                except KeyboardInterrupt:
                    target_uploader.stop()
                    self.stop()
                    return
                except Exception as e:
                    status, info = False, e
                    self.logger.exception(e)
                
                retry -= 1
                if task.get('_cancelled'):   # 被手动停止，立即结束，不再重试
                    break
                if status or self.stoped:
                    break
                elif retry < 0:
                    self.logger.warning(f'{tag}上传 {[f.path for f in files]} 时出现错误，跳过上传.')
                    break
                else:
                    delay = _TASK_RETRY_BACKOFFS[min(attempt, len(_TASK_RETRY_BACKOFFS) - 1)]
                    attempt += 1
                    self.logger.warning(f'{tag}上传 {[f.path for f in files]} 时出现错误，将于 {delay} 秒后重传.')
                    self.logger.debug(info)
                    task['progress'] = None
                    if self._sleep_interruptible(task, delay):
                        break
            
            task['_extra'] = extra   # 失败时随 error 消息发回（如生成的封面路径）
            if task.get('_cancelled'):
                self._gather(task, 'cancelled')
            elif status:
                self._gather(task, 'info', desc=info)
            else:
                self._gather(task, 'error', desc=info)

            self._free_uploader_pool()
        
        except Exception as e:
            self.logger.exception(e)
            self._gather(task, 'error', desc=e)

    def stop(self):
        self.stoped = True
        self.upload_executors.shutdown(wait=False)
        with self._lock:
            uploaders = [item['class'] for item in self._uploader_pool.values()]
        for uploader in uploaders:
            try:
                uploader.stop()
            except Exception as e:
                self.logger.debug(f'停止上传器时出错: {e}')
        
        with self._lock:
            self._save_pending_locked()

        self.logger.info('Uploader stopped.')
