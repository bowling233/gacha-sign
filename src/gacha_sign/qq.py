"""QQ 开放平台 v2 的文本消息与 WebSocket 接入。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from urllib.parse import quote

import aiohttp

from .config import ConfigError

logger = logging.getLogger(__name__)
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
API_URL = "https://api.sgroup.qq.com"
GROUP_AND_C2C = 1 << 25  # 群聊和私聊共用订阅位，分发时仅处理私聊


class QQError(Exception):
    """仅包含响应状态和业务错误码，避免把凭据或消息正文写入日志。"""


class QQBot:
    def __init__(self, http: aiohttp.ClientSession, app_id: str, secret: str):
        self.http = http
        self.app_id = app_id
        self.secret = secret
        self.token = ""
        self.expires = 0.0
        self.token_lock = asyncio.Lock()
        self.session_id = ""
        self.seq: int | None = None
        self.delay = 1

    async def access_token(self) -> str:
        async with self.token_lock:
            if time.monotonic() < self.expires:
                return self.token
            async with self.http.post(TOKEN_URL, json={"appId": self.app_id, "clientSecret": self.secret},
                                      allow_redirects=False) as resp:
                data = await resp.json(content_type=None)
                if resp.status != 200 or not data.get("access_token"):
                    raise QQError(f"获取 QQ access_token 失败 (HTTP {resp.status}, code={data.get('code')})")
            self.token = data["access_token"]
            ttl = int(data["expires_in"])
            self.expires = time.monotonic() + ttl - min(60, ttl / 2)
            return self.token

    async def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        for attempt in range(2):
            token = await self.access_token()
            headers = {"Authorization": f"QQBot {token}", "X-Union-Appid": self.app_id}
            async with self.http.request(method, API_URL + path, headers=headers, json=payload,
                                         allow_redirects=False) as resp:
                if resp.status == 401 and not attempt:
                    if self.token == token:
                        self.expires = 0
                    continue
                data = await resp.json(content_type=None)
                if resp.status >= 300 or data.get("code", 0) != 0:
                    raise QQError(f"QQ API 请求失败 (HTTP {resp.status}, code={data.get('code')})")
                return data
        raise QQError("QQ 鉴权失败")

    async def send(self, openid: str, text: str, msg_id: str | None = None) -> None:
        # 保持一次请求对应一次回复，长消息省略末尾。
        if len(text) > 1800:
            text = text[:1760] + "\n…（消息过长，已截断）"
        payload = {"content": text, "msg_type": 0}
        if msg_id:
            payload.update(msg_id=msg_id, msg_seq=1)
        await self.request("POST", f"/v2/users/{quote(openid, safe='')}/messages", payload)

    async def listen(self, dispatch: Callable[[str, dict], None]) -> None:
        while True:
            try:
                url = (await self.request("GET", "/gateway"))["url"]
                async with self.http.ws_connect(url) as ws:
                    await self._listen_socket(ws, dispatch)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError, KeyError, QQError) as exc:
                logger.warning("QQ 连接中断 (%s)，%s 秒后重连", exc, self.delay)
            await asyncio.sleep(self.delay)
            self.delay = min(60, self.delay * 2)

    async def _listen_socket(self, ws, dispatch: Callable[[str, dict], None]) -> None:
        first = await ws.receive(timeout=20)
        if first.type != aiohttp.WSMsgType.TEXT:
            raise QQError(f"QQ 网关未完成握手 ({ws.close_code})")
        hello = first.json()
        if hello.get("op") != 10:
            raise QQError("QQ 网关缺少 Hello")
        interval = float(hello["d"]["heartbeat_interval"]) / 1000
        token = "QQBot " + await self.access_token()
        if self.session_id and self.seq is not None:
            await ws.send_json({"op": 6, "d": {"token": token, "session_id": self.session_id, "seq": self.seq}})
        else:
            await ws.send_json({"op": 2, "d": {"token": token, "intents": GROUP_AND_C2C, "shard": [0, 1]}})

        deadline = time.monotonic() + interval
        waiting_ack = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if waiting_ack:
                    raise QQError("QQ 网关心跳超时")
                await ws.send_json({"op": 1, "d": self.seq})
                waiting_ack = True
                deadline = time.monotonic() + interval
                continue
            try:
                message = await ws.receive(timeout=remaining)
            except asyncio.TimeoutError:
                continue
            if message.type != aiohttp.WSMsgType.TEXT:
                code = ws.close_code
                if code in (4914, 4915):
                    raise ConfigError(f"QQ 网关拒绝接入 ({code})，请检查机器人的上线状态和权限")
                if code in (4004, 4006, 4007, 4009) or (code and 4900 <= code < 5000):
                    self.session_id, self.seq, self.expires = "", None, 0
                if code == 4008:
                    self.delay = 60
                raise QQError(f"QQ WebSocket 关闭 ({code})")
            frame = message.json()
            op = frame["op"]
            if op == 11:
                waiting_ack = False
            elif op == 1:
                await ws.send_json({"op": 1, "d": self.seq})
            elif op == 7:
                return
            elif op == 9:
                if not frame.get("d"):
                    self.session_id, self.seq = "", None
                return
            elif op == 0:
                self.seq = frame.get("s", self.seq)
                event, data = frame["t"], frame["d"]
                if event == "READY":
                    self.session_id = data["session_id"]
                if event in ("READY", "RESUMED"):
                    self.delay = 1
                    logger.info("QQ 网关已连接 (%s)", event)
                else:
                    dispatch(event, data)
