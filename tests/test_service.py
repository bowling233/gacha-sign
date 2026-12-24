"""独立服务与 QQ 网关协议的回归测试，全程使用本机假网关。"""

import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from filelock import FileLock

from gacha_sign.base import CheckinResult, CheckinStatus
from gacha_sign.config import ConfigError, load_config
from gacha_sign.qq import GROUP_AND_C2C, QQBot
from gacha_sign.runner import JobBusy, RunSummary, run
from gacha_sign.service import Service, daily_trigger


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.yaml"
        path.write_text("accounts: {}\nqqbot:\n  appid: 123\n  appsecret: secret\n")
        self.config = load_config(str(path))
        self.bot = AsyncMock(spec=QQBot)
        self.bot.app_id = "123"
        self.service = Service(self.config, self.bot)

    async def test_binding_report_and_restart(self):
        await self.service.handle("bind", "first", "m0")
        self.assertEqual(self.service.target, "first")
        await self.service.handle("bind", "second", "m1")
        restarted = Service(self.config, self.bot)
        self.assertEqual(restarted.target, "second")
        await restarted.scheduled()
        self.bot.send.assert_awaited_with("second", "没有需要执行的账号。")
        restored = Service(self.config, self.bot)
        await restored.handle("status", "first", "m2")
        self.bot.send.assert_awaited_with("first", "没有需要执行的账号。", "m2")
        await restored.handle("unbind", "first", "m3")
        self.assertIsNone(Service(self.config, self.bot).target)

    async def test_ignore_group(self):
        self.service.dispatch("GROUP_AT_MESSAGE_CREATE", {
            "id": "m", "author": {"member_openid": "member", "user_openid": "user"},
            "group_openid": "g", "content": "bind",
        })
        await asyncio.gather(*self.service.tasks)
        self.bot.send.assert_not_awaited()
        self.assertIsNone(self.service.target)

    async def test_private_whoami_and_replay(self):
        for _ in range(2):
            self.service.dispatch("C2C_MESSAGE_CREATE", {"author": {"user_openid": "user"},
                                  "content": "whoami", "id": "m"})
        await asyncio.gather(*self.service.tasks)
        self.bot.send.assert_awaited_once_with("user", "你的 OpenID：user", "m")

    async def test_private_commands(self):
        async def send(content):
            self.bot.send.reset_mock()
            self.service.dispatch("C2C_MESSAGE_CREATE", {
                "id": content, "author": {"user_openid": "user"}, "content": content,
            })
            await asyncio.gather(*self.service.tasks)
            self.bot.send.assert_awaited_once()
            return self.bot.send.await_args.args[1]

        help_text = await send("help")
        self.assertNotIn("/gacha-sign", help_text)
        for command in ("help", "whoami", "run", "check", "status", "bind", "unbind", "kuro"):
            self.assertIn(f"\n{command} ", help_text)
        self.assertEqual(await send("  check  "), "没有需要执行的账号。")
        self.assertEqual(await send("status"), "暂无签到结果。")
        await send("bind")
        self.assertEqual(self.service.target, "user")
        await send("unbind")
        self.assertIsNone(self.service.target)
        self.assertEqual(await send("kuro"), "用法：kuro <auth_token>")
        self.assertEqual(await send("kuro a b"), "用法：kuro <auth_token>")

    async def test_ignore_unrelated_and_prefixed_messages(self):
        for i, text in enumerate((" ", "hello", "running", "/gacha-sign run", "/gacha-sign bind")):
            self.service.dispatch("C2C_MESSAGE_CREATE", {
                "id": str(i), "author": {"user_openid": "user"}, "content": text,
            })
        await asyncio.gather(*self.service.tasks)
        self.bot.send.assert_not_awaited()
        self.assertIsNone(self.service.target)

    async def test_command_log(self):
        with self.assertLogs("gacha_sign.service", level="INFO") as logs:
            await self.service.handle("whoami", "member", "m1")
            await self.service.handle("private-text", "member", "m2")
        entries = "\n".join(logs.output)
        self.assertIn("command=whoami sender_openid=member msg_id=m1", entries)
        self.assertNotIn("private-text", entries)
        self.bot.send.assert_any_await("member", "你的 OpenID：member", "m1")

    async def test_qqbot_yaml(self):
        self.assertEqual(self.config.qqbot.appid, "123")
        self.assertNotIn("secret", repr(self.config.qqbot))
        for settings in ("{}", "{appid: x}", "{appid: 123, appsecret: ''}",
                         "{appid: 123, appsecret: key, openids: [owner]}"):
            self.config.path.write_text("qqbot: " + settings)
            with self.assertRaises(ConfigError):
                _ = load_config(str(self.config.path)).qqbot

    async def test_validate_and_lock(self):
        tz = ZoneInfo("Asia/Shanghai")
        now = datetime(2026, 11, 18, 6, tzinfo=tz)
        self.assertEqual(daily_trigger({}).get_next_fire_time(None, now), now.replace(hour=9))
        with self.assertRaises(ConfigError):
            daily_trigger({"time": "25:00"})
        self.assertIsNone(daily_trigger({"enabled": False}))
        with FileLock(self.config.path.parent / ".gacha-sign.lock"):
            with self.assertRaises(JobBusy):
                run(self.config)

    async def test_credential_failure_is_visible_and_private(self):
        self.config.path.write_text("accounts: {unknown: {name: test}}")
        self.assertFalse(run(self.config).ok)
        result = CheckinResult("x", "user", "check", CheckinStatus.FAILED, "private-token")
        report = RunSummary([result])
        self.assertIn("private-token", report.format_text())
        self.assertNotIn("private-token", report.format_text(for_chat=True))

    async def test_gateway_command_round_trip(self):
        # 第一次连接后接收消息与心跳。服务端要求重连，客户端须携带会话和序号。
        sent = asyncio.Queue()
        auth_frames = asyncio.Queue()
        heartbeat = asyncio.Event()
        resumed = asyncio.Event()
        release = asyncio.Event()
        authentication = []

        async def token(request):
            authentication.append(await request.json())
            return web.json_response({"access_token": "test-token", "expires_in": "3600"})

        async def gateway(request):
            self.assertEqual(request.headers["Authorization"], "QQBot test-token")
            return web.json_response({"url": str(server.make_url("/socket")).replace("http:", "ws:")})

        async def socket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({"op": 10, "d": {"heartbeat_interval": 50}})
            auth = await ws.receive_json()
            await auth_frames.put(auth)
            if auth["op"] == 2:
                await ws.send_json({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "session"}})
                await ws.send_json({"op": 0, "s": 2, "t": "C2C_MESSAGE_CREATE", "d": {
                    "id": "m", "author": {"user_openid": "owner"}, "content": "run"}})
                if await ws.receive_json() == {"op": 1, "d": 2}:
                    heartbeat.set()
                await ws.send_json({"op": 11})
                await ws.send_json({"op": 7})
            else:
                await ws.send_json({"op": 0, "t": "RESUMED", "s": 3, "d": {}})
                resumed.set()
                await release.wait()
            await ws.close()
            return ws

        async def send(request):
            await sent.put(await request.json())
            return web.json_response({"id": "reply"})

        app = web.Application()
        app.add_routes([web.post("/token", token), web.get("/gateway", gateway),
                        web.get("/socket", socket), web.post("/v2/users/owner/messages", send)])
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            with patch("gacha_sign.qq.TOKEN_URL", str(server.make_url("/token"))), \
                 patch("gacha_sign.qq.API_URL", str(server.make_url("/")).rstrip("/")):
                bot = QQBot(http, self.config.qqbot.appid, self.config.qqbot.appsecret)
                service = Service(self.config, bot)
                listener = asyncio.create_task(bot.listen(service.dispatch))
                try:
                    reply = await asyncio.wait_for(sent.get(), 5)
                    self.assertEqual(reply, {"content": "没有需要执行的账号。", "msg_type": 0,
                                             "msg_id": "m", "msg_seq": 1})
                    await asyncio.wait_for(resumed.wait(), 5)
                    self.assertTrue(heartbeat.is_set())
                    self.assertEqual((await auth_frames.get())["d"]["intents"], GROUP_AND_C2C)
                    self.assertEqual(await auth_frames.get(), {"op": 6, "d": {
                        "token": "QQBot test-token", "session_id": "session", "seq": 2}})
                    self.assertEqual(authentication, [{"appId": "123", "clientSecret": "secret"}])
                finally:
                    listener.cancel()
                    release.set()
                    await asyncio.gather(listener, return_exceptions=True)
