import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
import requests
import jsengine

from typing import Any, Union
from urllib.parse import parse_qs, urlencode, urlparse

from DMR.utils import random_user_agent

from .BaseAPI import BaseAPI

DOUYU_DEFAULT_DID = "10000000000000000000000000001501"
DOUYU_WEB_DOMAIN = "www.douyu.com"
DOUYU_PLAY_DOMAIN = "playweb.douyucdn.cn"
# 登录态取流时 getEncryption 和 getH5PlayV1 用同一个 UA（enc_data 会校验 UA）
DOUYU_LOGIN_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


logger = logging.getLogger(__name__)


class _DouyuOfflineError(ValueError):
    """房间明确返回未开播（error=-5），无需重置密钥、回退游客或重试换线。"""


class douyu(BaseAPI):
    fake_headers = BaseAPI._default_header.copy()
    
    def __init__(self,rid:str) -> None:
        self.rid = rid

        self.sess = requests.Session()
        self.fake_headers['referer'] = f"https://{DOUYU_WEB_DOMAIN}"
        self.stream_headers = self.fake_headers.copy()
        res = self.sess.get('https://m.douyu.com/'+str(rid),timeout=5).text

        try:
            self.rid = re.findall(r'rid":(\d*),"vipId', res)[0]
        except Exception:
            raise Exception('房间号错误')
        
        self.__js_runable = True
        self.plugin_msg = f"douyu-{self.rid}"
        self.__req_query = {
            'cdn': 'hw-h5',
            'rate': '0',
            'ver': '219032101',
            'iar': '0', # ispreload? 1: 忽略 rate 参数，使用默认画质
            'ive': '0', # rate? 0~19 时、19~24 时请求数 >=3 为真
            'rid': self.rid,
            'hevc': '0',
            'fa': '0', # isaudio
            'sov': '0', # use wasm?
        }
    
        self._cookie_source = None
        self._did = DOUYU_DEFAULT_DID
        self._logged_in = False
        # 登录态取流用的加密密钥：要用登录设备号 + cookie 单独申请，不能用全局游客密钥
        self._login_key: dict = {}
        self._login_ua = DOUYU_LOGIN_UA

    def __del__(self):
        self.sess.close()

    @staticmethod
    def _parse_cookies(value: str) -> dict:
        """A browser cookie string, or a file holding one; also accepts the
        .login_info/斗鱼_<账号>.json saved by douyu_login.py, a JSON dict or a
        list of {name, value}."""
        text = str(value).strip()
        if os.path.isfile(text):
            with open(text, "r", encoding="utf-8") as f:
                text = f.read().strip()
        if text.startswith("{") or text.startswith("["):
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("cookies"), dict):
                data = data["cookies"]
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
            return {str(item["name"]): str(item["value"]) for item in data}
        cookies = {}
        for part in text.split(";"):
            name, sep, val = part.strip().partition("=")
            if sep and name:
                cookies[name.strip()] = val.strip()
        return cookies

    def _use_cookies(self, value) -> None:
        """Log in with the configured cookies; reload when the value or the
        cookie file changes (e.g. after a renew in the WebUI)."""
        if not value or str(value).lower() == "none":
            if self._cookie_source != "guest":
                self._cookie_source = "guest"
                logger.warning(
                    f"{self.plugin_msg}: 未配置 douyu_cookies，当前为游客身份，"
                    "可能导致画质不高、连接频繁断开。"
                )
            return
        try:
            stamp = os.path.getmtime(str(value)) if os.path.isfile(str(value)) else None
        except OSError:
            stamp = None
        if (value, stamp) == self._cookie_source:
            return
        self._cookie_source = (value, stamp)
        try:
            cookies = self._parse_cookies(value)
        except Exception as e:
            logger.warning(f"{self.plugin_msg}: 斗鱼 cookie 读取失败（{e}），按未登录录制。")
            return
        # 只带网页登录项：夹带其他浏览器 cookie 可能让播放接口退回游客画质；
        # LTP0 只用于续期（DMR/Login/douyu_auth.py），不用于取流
        login = {
            name: val for name, val in cookies.items()
            if name.startswith("acf_") or name == "dy_did"
        }
        if not login.get("acf_uid"):
            logger.warning(f"{self.plugin_msg}: 斗鱼 cookie 里没有登录信息（acf_uid），按游客录制。")
            return
        self.sess.cookies.clear()
        self.sess.cookies.update(login)
        # 签名要用登录账号对应的设备号，否则会被当成游客
        self._did = login.get("acf_did") or login.get("dy_did") or DOUYU_DEFAULT_DID
        # bililive-go 在下载 FLV 时也带登录 cookie
        self.stream_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in login.items())
        self._logged_in = True
        self._login_key = {}
        logger.info(f"{self.plugin_msg}: 斗鱼已登录（uid={login['acf_uid']}）")

    @staticmethod
    def md5(data):
        return hashlib.md5(data.encode('utf-8')).hexdigest()

    def get_resp_new(self):
        resp = self.sess.get(f'https://www.douyu.com/betard/{self.rid}', headers=self.fake_headers, timeout=5).json()
        return resp
    
    def is_available(self) -> bool:
        return True

    def onair(self) -> bool:
        resp = self.get_resp_new()
        videoloop = resp['room']['videoLoop']
        show_status = resp['room']['show_status']
        if show_status == 1 and videoloop == 0:
            return True
        else:
            return False

    def get_info(self):
        """
        return: title,uname,face_url,keyframe_url
        """
        resp = self.get_resp_new()
        if resp['room']['isVip'] == 1:
            with DouyuUtils._lock:
                DouyuUtils.VipRoom.add(self.rid)
        try:
            title = resp['room']['room_name']
        except Exception:
            title = 'douyu'+self.rid
        try:
            uname = resp['room']['nickname']
        except Exception:
            uname = 'douyu'+self.rid
        try:
            face_url = resp['room']['owner_avatar']
        except Exception:
            face_url = None
        try:
            keyframe_url = resp['room']['room_pic']
        except Exception:
            keyframe_url = None
        return title,uname,face_url,keyframe_url
    
    def aget_sign(self, rid: Union[str, int]) -> dict[str, Any]:
        '''
        :param rid: 房间号
        :return: sign dict
        '''
        if not self.__js_runable:
            raise RuntimeError("jsengine not found")
        try:
            ctx = jsengine.jsengine()
            js_enc = (
                self.sess.get(f'https://www.douyu.com/swf_api/homeH5Enc?rids={rid}',
                                 headers=self.fake_headers)
            ).json()['data'][f'room{rid}']
            js_enc = js_enc.replace('return eval', 'return [strc, vdwdae325w_64we];')

            sign_fun, sign_v = ctx.eval(f'{js_enc};ub98484234();') # type: ignore

            tt = str(int(time.time()))
            did = hashlib.md5(tt.encode('utf-8')).hexdigest()
            rb = hashlib.md5(f"{rid}{did}{tt}{sign_v}".encode('utf-8')).hexdigest()
            sign_fun = sign_fun.rstrip(';').replace("CryptoJS.MD5(cb).toString()", f'"{rb}"')
            sign_fun += f'("{rid}","{did}","{tt}");'

            params = parse_qs(ctx.eval(sign_fun))

        except Exception as e:
            logger.exception(f"{self.plugin_msg}: 获取签名参数异常")
            raise e
        return params
    
    def _fetch_login_key(self, headers: dict) -> dict:
        rsp = self.sess.get(
            f"https://{DOUYU_WEB_DOMAIN}/wgapi/livenc/liveweb/websec/getEncryption",
            params={"did": self._did}, headers=headers, timeout=10,
        )
        rsp.raise_for_status()
        data = rsp.json()
        if data.get("error") != 0:
            raise RuntimeError(f"登录态 getEncryption 失败 {data}")
        key = data["data"]
        # 密钥只有约 10 分钟有效，过期时间写在 enc_data（base64 的 JSON）里；提前 1 分钟换
        try:
            expire_at = int(json.loads(base64.b64decode(key["enc_data"]))["expire_at"])
        except Exception:
            expire_at = int(time.time()) + 300
        return {**key, "expire_at": expire_at - 60}

    def _login_play_info(self, room_id: str, req_query: dict[str, Any]) -> dict[str, Any]:
        """登录态取流（参考 biliup）：用登录设备号 + cookie 申请 getEncryption 密钥，
        本地算签名，再带 cookie 请求 getH5PlayV1。游客路径的密钥绑定默认设备号，用它
        签名会被当成游客：token 里 uid=0，链接 expire=300，CDN 5 分钟就断开。"""
        headers = {
            "User-Agent": self._login_ua,
            "Referer": f"https://{DOUYU_WEB_DOMAIN}/{room_id}",
            "Origin": f"https://{DOUYU_WEB_DOMAIN}",
        }
        for attempt in range(2):
            now = int(time.time())
            fresh = not self._login_key or self._login_key["expire_at"] <= now
            if fresh:
                self._login_key = self._fetch_login_key(headers)
            key = self._login_key
            secret = key["rand_str"]
            for _ in range(int(key["enc_time"])):
                secret = hashlib.md5(f"{secret}{key['key']}".encode("utf-8")).hexdigest()
            salt = "" if key.get("is_special") else f"{room_id}{now}"
            auth = hashlib.md5(f"{secret}{key['key']}{salt}".encode("utf-8")).hexdigest()
            query = {**req_query, "enc_data": key["enc_data"], "tt": now, "did": self._did, "auth": auth}
            try:
                rsp = self.sess.post(
                    f"https://{DOUYU_WEB_DOMAIN}/lapi/live/getH5PlayV1/{room_id}",
                    headers=headers, params=query, data=query, timeout=10,
                )
                rsp.raise_for_status()
                play_data = rsp.json()
                if play_data.get("error") == -5:
                    raise _DouyuOfflineError(f"房间未开播 {play_data}")
                if play_data.get("error") != 0 or not play_data.get("data"):
                    raise ValueError(f"登录态获取播放信息错误 {play_data}")
                return play_data["data"]
            except _DouyuOfflineError:
                raise
            except (requests.RequestException, ValueError):
                # 缓存的密钥可能已被作废：换一把新密钥再试一次
                self._login_key = {}
                if fresh or attempt:
                    raise
        raise RuntimeError("unreachable")

    def get_web_play_info(
        self,
        room_id: Union[str, int],
        req_query: dict[str, Any],
        req_method: str = "POST",
        did: str = DOUYU_DEFAULT_DID,
    ) -> dict[str, Any]:
        '''
        :param room_id: 房间号
        :param req_query: 请求参数
        :param req_method: 请求方法。可选 GET, POST（默认）
        :param did: douyuid
        :return: PlayInfo
        '''
        if type(room_id) == int:
            room_id = str(room_id)
        if self._logged_in:
            try:
                return self._login_play_info(room_id, dict(req_query))
            except _DouyuOfflineError:
                raise
            except Exception as e:
                logger.warning(f"{self.plugin_msg}: 登录态取流失败，改用游客方式：{e}")
        if not self.__js_runable:
            s = DouyuUtils.sign(type="stream", ts=int(time.time()), did=did, rid=room_id)
            logger.debug(f"{self.plugin_msg}: 免 JSEngine 签名参数 {s}")
            auth_param = {
                "enc_data": s['key']['enc_data'],
                "tt": s['ts'],
                "did": did,
                "auth": s['auth'],
            }
            req_query.update(auth_param)
        else:
            s = self.aget_sign(room_id)
            # logger.debug(f"{self.plugin_msg}: JSEngine 签名参数 {s}")
            req_query.update(s)
        api_ver = "V1" if not self.__js_runable else ""
        is_vip = room_id in DouyuUtils.VipRoom # 非 vip room 需要 e 参数，部分直播间可直接请求 hs-h5
        req_method = "GET" if is_vip and not api_ver else "POST"
        path = f"/lapi/live/getH5Play{api_ver}/{room_id}"
        url = f"https://{DOUYU_PLAY_DOMAIN}{path}" if req_method == "GET" else f"https://{DOUYU_WEB_DOMAIN}{path}"
        # url += f"?{urlencode(req_query, doseq=True, encoding='utf-8')}"
        if req_method == "GET":
            rsp = self.sess.get(
                url,
                headers=self.fake_headers,
                params=req_query
            )
        else:
            rsp = self.sess.post(
                url,
                headers={**self.fake_headers, 'user-agent': DouyuUtils.UserAgent},
                params=req_query, # V1 接口需使用查询参数
                data=req_query # 原接口需使用请求体
            )
        rsp.raise_for_status()
        play_data = json.loads(rsp.text)
        if not play_data:
            raise RuntimeError(f"获取播放信息失败 {rsp}")
        if play_data.get('error') == -5:
            raise _DouyuOfflineError(f"房间未开播 {play_data}")
        if play_data['error'] != 0 or not play_data.get('data', {}):
            raise ValueError(f"获取播放信息错误 {str(play_data)}")
        return play_data['data']


    def get_play_info_for_cdn(self, cdn: str, douyu_cookies=None) -> dict[str, Any]:
        """按指定 CDN 获取播放信息（供测线对比使用）。"""
        self._use_cookies(douyu_cookies)
        req_query = dict(self.__req_query)
        if cdn and str(cdn).strip():
            req_query['cdn'] = str(cdn).strip()
        return self.get_web_play_info(self.rid, req_query)

    def get_stream_urls(self, douyu_cookies=None, douyu_cdn=None, **kwargs) -> list[dict]:
        self._use_cookies(douyu_cookies)
        req_query = dict(self.__req_query)
        if douyu_cdn and str(douyu_cdn).strip():
            req_query['cdn'] = str(douyu_cdn).strip()
        play_info = None
        last_error = None
        for _ in range(2): # 允许多重试一次以剔除 scdn
            try:
                # 传副本：游客路径会把签名参数写进去，留在共享参数里会污染下一次请求
                play_info = self.get_web_play_info(self.rid, dict(req_query))
                if play_info['rtmp_cdn'].startswith('scdn'):
                    candidates = [
                        item.get('cdn')
                        for item in (play_info.get('cdnsWithName') or [])
                        if item.get('cdn') and not str(item.get('cdn')).startswith('scdn')
                    ]
                    if candidates:
                        new_cdn = candidates[-1]
                        logger.debug(f"{self.plugin_msg}: 回避 scdn 为 {new_cdn}")
                        req_query['cdn'] = new_cdn
                        continue
                break
            except _DouyuOfflineError:
                raise
            except (RuntimeError, ValueError) as e:
                last_error = e
                logger.warning(f"{self.plugin_msg}: {e}")
        if not play_info:
            raise last_error or RuntimeError(f"{self.plugin_msg}: 获取播放地址失败")

        raw_stream_url = f"{play_info['rtmp_url']}/{play_info['rtmp_live']}"
        return [{
            'stream_url': raw_stream_url,
        }]
    
    def get_stream_header(self):
        return self.stream_headers
    

class DouyuUtils:
    '''
    逆向实现 //shark2.douyucdn.cn/front-publish/live-master/js/player_first_preload_stream/player_first_preload_stream_6cd7aab.js
    '''
    WhiteEncryptKey: dict = dict()
    VipRoom: set = set()
    # enc_data 会校验 UA
    UserAgent: str = ""
    # 防止并发访问
    _lock = threading.Lock()
    _update_key_event: threading.Event = None

    @staticmethod
    def is_key_valid():
        return (
            bool(DouyuUtils.WhiteEncryptKey) # Key 存在
            and
            DouyuUtils.WhiteEncryptKey.get('expire_at', 0) > int(time.time()) # Key 过期
        )

    @staticmethod
    def update_key(
        domain: str = DOUYU_WEB_DOMAIN,
        did: str = DOUYU_DEFAULT_DID
    ) -> bool:
        # single-flight
        with DouyuUtils._lock:
            if DouyuUtils._update_key_event is not None:
                evt = DouyuUtils._update_key_event
                leader = False
            else:
                DouyuUtils._update_key_event = threading.Event()
                evt = DouyuUtils._update_key_event
                leader = True
        if not leader:
            evt.wait()
            return DouyuUtils.is_key_valid()

        try:
            # 防风控
            with DouyuUtils._lock:
                DouyuUtils.UserAgent = random_user_agent()

            rsp = requests.get(
                f"https://{domain}/wgapi/livenc/liveweb/websec/getEncryption",
                params={"did": did},
                headers={
                    "User-Agent": DouyuUtils.UserAgent
                },
            )
            rsp.raise_for_status()
            data = json.loads(rsp.text)
            if data['error'] != 0:
                raise RuntimeError(f'getEncryption error: code={data["error"]}, msg={data["msg"]}')
            data['data']['cpp']['expire_at'] = int(time.time()) + 86400

            with DouyuUtils._lock:
                DouyuUtils.WhiteEncryptKey = data['data']
            return True
        except Exception:
            logger.exception(f"{DouyuUtils.__name__}: 获取加密密钥失败")
            return False
        finally:
            with DouyuUtils._lock:
                if DouyuUtils._update_key_event is not None:
                    DouyuUtils._update_key_event.set()
                    DouyuUtils._update_key_event = None


    @staticmethod
    def sign(
        type: str, # unused
        ts: int,
        did: str,
        rid: Union[str, int],
    ) -> dict[str, Any]:
        '''
        :param type: unused
        :param ts: 10位Unix时间戳
        :param did: douyuid
        :param rid: 房间号
        '''
        if not rid:
            raise ValueError("rid is None")

        # 确保密钥有效
        for _ in range(2): # 重试两次
            if not DouyuUtils.is_key_valid():
                if not (DouyuUtils.update_key()):
                    continue
            break
        else:
            raise RuntimeError("获取加密密钥失败")

        if not type:
            type = "stream"
        if not ts:
            ts = int(time.time())
        if not did:
            did = DOUYU_DEFAULT_DID

        rand_str = DouyuUtils.WhiteEncryptKey['rand_str']
        enc_time = DouyuUtils.WhiteEncryptKey['enc_time']
        key = DouyuUtils.WhiteEncryptKey['key']
        is_special = DouyuUtils.WhiteEncryptKey['is_special']
        key_data = {k: v for k, v in DouyuUtils.WhiteEncryptKey.items() if k not in ["cpp"]}

        secret = rand_str
        salt = "" if is_special else f"{rid}{ts}"
        for _ in range(enc_time):
            secret = hashlib.md5(f"{secret}{key}".encode('utf-8')).hexdigest()
        auth = hashlib.md5(f"{secret}{key}{salt}".encode('utf-8')).hexdigest()

        return {
            'key': key_data,
            'alg_ver': "1.0",
            "key_ver": "",
            'auth': auth,
            'ts': ts,
        }


def _extract_douyu_room_id(room_input: str) -> str:
    text = str(room_input or "").strip()
    if not text:
        return ""
    if text.isdigit():
        return text
    match = re.search(r"[?&]rid=(\d+)", text)
    if match:
        return match.group(1)
    match = re.search(r"douyu\.com/(?:topic/[^?]+\?rid=)?([A-Za-z0-9_-]+)", text)
    if match:
        return match.group(1)
    return text


def list_hot_douyu_rooms(limit: int = 10, timeout: float = 8.0) -> list[dict[str, Any]]:
    """从斗鱼公开全站热度榜获取热度最高的开播房间列表。"""
    headers = {
        "User-Agent": DOUYU_LOGIN_UA,
        "Referer": f"https://{DOUYU_WEB_DOMAIN}/",
    }
    resp = requests.get(
        f"https://{DOUYU_WEB_DOMAIN}/gapi/rkc/directory/mixList/0_0/1",
        headers=headers,
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    items = (payload.get("data") or {}).get("rl") or []
    rooms = []
    for item in items:
        rid = str(item.get("rid") or "").strip()
        if not rid.isdigit():
            continue
        rooms.append(
            {
                "rid": rid,
                "uname": str(item.get("nn") or f"douyu{rid}"),
                "title": str(item.get("rn") or ""),
                "hot": item.get("ol"),
            }
        )
        if len(rooms) >= limit:
            break
    return rooms


def find_hot_douyu_room(timeout: float = 8.0) -> dict[str, Any] | None:
    """从斗鱼公开全站热度榜挑选一个正在开播的房间。"""
    rooms = list_hot_douyu_rooms(limit=1, timeout=timeout)
    return rooms[0] if rooms else None


def _parse_flv_probe_stats(chunks, duration: float = 5.0, ttfb_ms: float = 0.0) -> dict[str, Any]:
    """纯内存解析 FLV 字节流分片，统计帧率、码率与最大视频帧间隔。"""
    started = None
    buf = bytearray()
    header_parsed = False
    bytes_read = 0
    video_frames = 0
    audio_frames = 0
    keyframes = 0
    first_v_ts: int | None = None
    last_v_ts: int | None = None
    max_v_gap_ms = 0

    for chunk in chunks:
        if not chunk:
            continue
        if started is None:
            started = time.perf_counter()
        bytes_read += len(chunk)
        buf.extend(chunk)

        if not header_parsed:
            if len(buf) < 13:
                continue
            if buf[:3] != b"FLV":
                return {
                    "status": "error",
                    "ttfb_ms": round(ttfb_ms),
                    "fps": 0.0,
                    "bitrate_mbps": 0.0,
                    "max_gap_s": 0.0,
                    "video_frames": 0,
                    "audio_frames": 0,
                    "error": "非 FLV 流格式",
                }
            del buf[:13]
            header_parsed = True

        pos = 0
        while pos + 11 <= len(buf):
            tag_type = buf[pos]
            data_size = (buf[pos + 1] << 16) | (buf[pos + 2] << 8) | buf[pos + 3]
            ts = (
                (buf[pos + 7] << 24)
                | (buf[pos + 4] << 16)
                | (buf[pos + 5] << 8)
                | buf[pos + 6]
            )
            tag_end = pos + 11 + data_size + 4
            if tag_end > len(buf):
                break

            if tag_type == 9 and data_size >= 2:
                frame_header = buf[pos + 11]
                frame_type = (frame_header >> 4) & 0x0F
                codec_id = frame_header & 0x0F
                is_seq_header = codec_id in (7, 12) and buf[pos + 12] == 0
                if not is_seq_header:
                    video_frames += 1
                    if frame_type == 1:
                        keyframes += 1
                    if first_v_ts is None:
                        first_v_ts = ts
                    if last_v_ts is not None and ts > last_v_ts:
                        gap = ts - last_v_ts
                        if gap > max_v_gap_ms:
                            max_v_gap_ms = gap
                    last_v_ts = ts
            elif tag_type == 8:
                audio_frames += 1

            pos = tag_end

        if pos:
            del buf[:pos]

        if started is not None and time.perf_counter() - started >= duration:
            break

    elapsed_s = max(time.perf_counter() - started, 0.05) if started is not None else 0.05
    if video_frames >= 2 and first_v_ts is not None and last_v_ts is not None and last_v_ts > first_v_ts:
        v_span_s = (last_v_ts - first_v_ts) / 1000.0
        fps = round((video_frames - 1) / max(v_span_s, elapsed_s), 1)
    elif video_frames >= 1:
        fps = round(video_frames / elapsed_s, 1)
    else:
        fps = 0.0

    bitrate_mbps = round(bytes_read * 8 / elapsed_s / 1_000_000, 2)
    max_gap_s = round(max_v_gap_ms / 1000.0, 2)
    if video_frames == 0:
        status = "error"
        error = "测速期内未收到视频帧"
    elif fps < 20.0 or max_gap_s >= 1.5:
        status = "warn"
        error = ""
    else:
        status = "ok"
        error = ""

    return {
        "status": status,
        "ttfb_ms": round(ttfb_ms),
        "fps": fps,
        "bitrate_mbps": bitrate_mbps,
        "max_gap_s": max_gap_s,
        "video_frames": video_frames,
        "audio_frames": audio_frames,
        "keyframes": keyframes,
        "elapsed_s": round(elapsed_s, 2),
        "error": error,
    }


def _probe_single_flv_stream(
    url: str, headers: dict[str, str], duration: float = 5.0
) -> dict[str, Any]:
    req_start = time.perf_counter()
    try:
        with requests.get(
            url, headers=headers, stream=True, timeout=(6, 6)
        ) as resp:
            resp.raise_for_status()
            first_byte_at = None

            def _iter_chunks():
                nonlocal first_byte_at
                for chunk in resp.iter_content(chunk_size=8192):
                    if not chunk:
                        continue
                    if first_byte_at is None:
                        first_byte_at = time.perf_counter()
                    yield chunk

            stats = _parse_flv_probe_stats(
                _iter_chunks(),
                duration=duration,
                ttfb_ms=0.0,
            )
            if first_byte_at is not None:
                stats["ttfb_ms"] = round((first_byte_at - req_start) * 1000)
            return stats
    except Exception as e:
        return {
            "status": "error",
            "ttfb_ms": None,
            "fps": 0.0,
            "bitrate_mbps": 0.0,
            "max_gap_s": 0.0,
            "video_frames": 0,
            "audio_frames": 0,
            "error": str(e),
        }


def probe_douyu_cdns(
    room: str | None = None,
    douyu_cookies: str | None = None,
    duration: float = 5.0,
    task_rooms: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """对斗鱼各非 scdn 线路执行短时内存测线，返回房间信息及对比结果。"""
    duration = max(2.0, min(60.0, float(duration or 5.0)))
    api = None
    room_meta: dict[str, Any] = {}
    use_cookies = douyu_cookies

    manual_input = str(room or "").strip()
    if manual_input:
        rid_input = _extract_douyu_room_id(manual_input)
        try:
            api = douyu(rid_input)
            if not api.onair():
                return {
                    "ok": False,
                    "message": f"房间 {api.rid} 当前未开播，请换一个正在开播的斗鱼房间或留空自动选择",
                }
            title, uname, _, _ = api.get_info()
            room_meta = {
                "rid": api.rid,
                "uname": uname,
                "title": title,
                "source": "手动输入",
            }
        except Exception as e:
            return {"ok": False, "message": f"斗鱼房间 {rid_input} 检测失败: {e}"}

    if api is None and task_rooms:
        for item in task_rooms:
            rid_val = _extract_douyu_room_id(item.get("rid") or item.get("url") or "")
            if not rid_val:
                continue
            try:
                candidate = douyu(rid_val)
                if candidate.onair():
                    api = candidate
                    if not use_cookies and item.get("douyu_cookies"):
                        use_cookies = item["douyu_cookies"]
                    title, uname, _, _ = api.get_info()
                    room_meta = {
                        "rid": api.rid,
                        "uname": uname,
                        "title": title,
                        "source": f"已配置任务：{item.get('taskname') or api.rid}",
                    }
                    break
            except Exception:
                continue

    if api is None:
        try:
            hot = find_hot_douyu_room()
        except Exception as e:
            return {"ok": False, "message": f"获取斗鱼热度榜失败: {e}"}
        if not hot:
            return {"ok": False, "message": "未能从斗鱼热度榜找到正在开播的房间，请手动输入房间号"}
        try:
            api = douyu(hot["rid"])
            room_meta = {
                "rid": api.rid,
                "uname": hot["uname"],
                "title": hot["title"],
                "source": "斗鱼全站热度榜",
            }
        except Exception as e:
            return {"ok": False, "message": f"初始化斗鱼热度榜房间失败: {e}"}

    cdn_map: dict[str, str] = {}
    cached_infos: dict[str, dict[str, Any]] = {}
    last_seed_info = None
    for seed_cdn in ("hw-h5", "tct-h5"):
        try:
            seed_info = api.get_play_info_for_cdn(seed_cdn, douyu_cookies=use_cookies)
            last_seed_info = seed_info
            cached_infos[seed_cdn] = seed_info
            for entry in seed_info.get("cdnsWithName") or []:
                code = str(entry.get("cdn") or "").strip()
                label = str(entry.get("name") or code).strip()
                if code and not code.startswith("scdn") and code not in cdn_map:
                    cdn_map[code] = label
            break
        except Exception:
            continue

    if not cdn_map and last_seed_info and last_seed_info.get("rtmp_cdn"):
        fallback_code = str(last_seed_info["rtmp_cdn"]).strip()
        cdn_map[fallback_code] = fallback_code

    results = []
    jobs = []
    probed_actual_cdns: set[str] = set()
    headers = api.get_stream_header()
    for code, label in cdn_map.items():
        try:
            info = cached_infos.get(code) or api.get_play_info_for_cdn(
                code, douyu_cookies=use_cookies
            )
            actual_cdn = str(info.get("rtmp_cdn") or "")
            if actual_cdn and actual_cdn in probed_actual_cdns:
                continue
            if actual_cdn:
                probed_actual_cdns.add(actual_cdn)
            stream_url = f"{info['rtmp_url']}/{info['rtmp_live']}"
            host = urlparse(stream_url).netloc or ""
            is_scdn = actual_cdn.startswith("scdn")
            jobs.append((code, label, actual_cdn, host, is_scdn, stream_url))
        except Exception as e:
            results.append(
                {
                    "cdn": code,
                    "name": label,
                    "actual_cdn": "",
                    "host": "",
                    "is_scdn": False,
                    "status": "error",
                    "ttfb_ms": None,
                    "fps": 0.0,
                    "bitrate_mbps": 0.0,
                    "max_gap_s": 0.0,
                    "video_frames": 0,
                    "audio_frames": 0,
                    "error": str(e),
                }
            )

    if jobs:
        def _run_job(job):
            code, label, actual_cdn, host, is_scdn, stream_url = job
            stats = _probe_single_flv_stream(stream_url, headers, duration=duration)
            return {
                "cdn": code,
                "name": label,
                "actual_cdn": actual_cdn,
                "host": host,
                "is_scdn": is_scdn,
                **stats,
            }

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            results.extend(pool.map(_run_job, jobs))

    def _sort_key(item: dict[str, Any]):
        if item["status"] == "ok" and not item["is_scdn"]:
            rank = 0
        elif item["status"] == "warn" and not item["is_scdn"]:
            rank = 1
        elif item["status"] in ("ok", "warn"):
            rank = 2
        else:
            rank = 3
        ttfb = item["ttfb_ms"] if item["ttfb_ms"] is not None else 999999
        return (rank, -float(item.get("fps") or 0.0), ttfb)

    results.sort(key=_sort_key)
    recommended = None
    if results and results[0]["status"] in ("ok", "warn") and not results[0]["is_scdn"]:
        recommended = results[0]["cdn"]

    return {
        "ok": True,
        "room": room_meta,
        "duration": duration,
        "logged_in": bool(api._logged_in),
        "recommended": recommended,
        "results": results,
    }


if __name__ == '__main__':
    api=douyu(3125893)
    print(api.onair())