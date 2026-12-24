"""单平台配置与私聊更新凭证的回归测试。"""

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from gacha_sign import debug_log
from gacha_sign.base import AuthExpiredError, CheckinStatus
from gacha_sign.config import ConfigError, load_config
from gacha_sign.http import HttpClient
from gacha_sign.platforms.kuro import KuroVerificationError
from gacha_sign.qq import QQBot
from gacha_sign.runner import run, update_kuro_token
from gacha_sign.service import Service


class KuroCredentialsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "config.yaml"
        self.creds = self.path.with_name("credentials.json")
        self.path.write_text("qqbot: {appid: 123, appsecret: secret}\n")
        self.config = load_config(str(self.path))

    def test_accounts_schema(self):
        for accounts in ("[{platform: kuro}]", "{kuro: {token: old}}", "{Kuro: {}}"):
            self.path.write_text("accounts: " + accounts)
            with self.assertRaises(ConfigError):
                load_config(str(self.path))

    def test_implicit_account_and_selector(self):
        self.path.write_text("accounts: {unknown: {name: kuro}}")
        self.assertEqual(run(self.config, account_filter="kuro").results, [])
        self.creds.write_text('{"kuro":{"auth_token":"accepted"}}')
        with patch("gacha_sign.platforms.kuro.KuroPlatform.verify_credential", return_value=True):
            result = run(self.config, account_filter="kuro", check_only=True)
        self.assertEqual([r.platform for r in result.results], ["kuro"])

    def request_client(self, handler):
        """使用真实 HTTP 封装，在本机 transport 截获请求。"""
        client = HttpClient(retries=1)
        client.close()
        client._client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        return patch("gacha_sign.runner.HttpClient", return_value=client)

    def test_replace_credentials_and_omit_token_from_debug_log(self):
        self.creds.write_text('{"kuro":{"auth_token":"old","role_id":"stale","user_id":"uid1"}}')
        new = "test-kuro-token"
        sent = []

        def reply(request):
            sent.append((request.url.path, request.content, request.headers["token"]))
            return httpx.Response(200, json={"code": 200, "data": {"mine": {"userId": "uid2"}},
                                             "msg": new}, headers={"Set-Cookie": new})

        debug_file = debug_log.setup({"debug": True}, self.path.parent)
        self.addCleanup(debug_log.teardown)
        with self.request_client(reply):
            update_kuro_token(self.config, new)
        self.assertEqual(sent, [("/user/mineV2", b"type=1", new)])
        entry = json.loads(self.creds.read_text())["kuro"]
        self.assertEqual((entry["auth_token"], entry["user_id"], entry["role_id"]), (new, "uid2", ""))
        self.assertNotIn(new, debug_file.read_text())
        self.assertNotIn(new, self.path.read_text())

    def test_failed_validation_or_redirect_keeps_old_token(self):
        self.creds.write_text('{"kuro":{"auth_token":"keep","user_id":"uid1","role_id":"keep"}}')
        original = self.creds.read_bytes()
        for response, exc in [(httpx.Response(200, json={"code": 220}), AuthExpiredError),
                              (httpx.Response(500), KuroVerificationError),
                              (httpx.Response(200, json={"code": 200, "data": {}}), KuroVerificationError),
                              (httpx.Response(302, headers={"Location": "https://other.example/"}), KuroVerificationError)]:
            def reply(request):
                self.assertEqual(request.url.host, "api.kurobbs.com")
                return response

            with self.request_client(reply), self.assertRaises(exc):
                update_kuro_token(self.config, "candidate")
            self.assertEqual(self.creds.read_bytes(), original)
        with self.request_client(lambda _: httpx.Response(200, json={"code": 220})):
            result = run(self.config, check_only=True)
        self.assertEqual(result.results[0].status, CheckinStatus.AUTH_EXPIRED)
        self.assertIn("kuro", result.format_text(for_chat=True))

    async def test_command_in_any_dm_only(self):
        bot = AsyncMock(spec=QQBot)
        bot.app_id = "123"
        service = Service(self.config, bot)

        async def dispatch(event, data):
            service.dispatch(event, data)
            await asyncio.gather(*service.tasks)

        with patch("gacha_sign.service.update_kuro_token") as update, self.assertLogs("gacha_sign.service") as logs:
            for scope, sender in (("group", "owner"), ("c2c", "guest"), ("c2c", "owner")):
                message = {"id": scope + sender, "content": "kuro private-candidate",
                           "group_openid": "room", "author": {"member_openid": sender, "user_openid": sender}}
                await dispatch("GROUP_AT_MESSAGE_CREATE" if scope == "group" else "C2C_MESSAGE_CREATE", message)
                if scope == "group":
                    update.assert_not_called()
                    bot.send.assert_not_awaited()
            self.assertEqual(update.call_count, 2)
            update.assert_called_with(self.config, "private-candidate")
            self.assertEqual([call.args[0] for call in bot.send.await_args_list], ["guest", "owner"])
        self.assertIn("command=kuro", "\n".join(logs.output))
        self.assertNotIn("private-candidate", "\n".join(logs.output))
        self.assertNotIn("private-candidate", str(bot.send.await_args_list))
