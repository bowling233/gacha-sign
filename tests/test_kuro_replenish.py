"""鸣潮补签测试。所有签到和扣费请求均由本地模拟接口处理。"""

import unittest
from datetime import date
from unittest.mock import patch

import httpx

from gacha_sign.base import Account
from gacha_sign.http import HttpClient
from gacha_sign.platforms.kuro import (
    CODE_ALREADY_SIGNED, CODE_SUCCESS, KuroPlatform, URL_GAME_REPLENISH,
    URL_GAME_SIGN, URL_GAME_SIGN_INIT, URL_GAME_SIGN_RECORD, URL_GOLD,
)
from gacha_sign.runner import RunSummary


class KuroReplenishTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.sign_code = CODE_SUCCESS
        self.replenish_code = CODE_SUCCESS
        self.before = {"omissionNnm": 3, "expendGold": 150, "expendNum": 4, "repleNum": 1}
        self.after = {**self.before, "omissionNnm": 2, "repleNum": 2}
        self.wallet = {"goldNum": 850}
        self.records = [
            {"sigInDate": "2026-12-24 00:01:11", "type": 1, "goodsName": "中级能源核心", "goodsNum": 2},
            {"sigInDate": "2026-12-24 00:01:10", "type": 3, "goodsName": "高级共鸣促剂", "goodsNum": 3},
            {"sigInDate": "2026-12-24 00:01:10", "type": 0, "goodsName": "星声", "goodsNum": 20},
            {"sigInDate": "2026-12-23 23:12:00", "type": 1, "goodsName": "昨天的奖励", "goodsNum": 1},
        ]

    def request(self, request):
        url = str(request.url)
        self.calls.append(url)
        code, data = CODE_SUCCESS, None
        if url == URL_GAME_SIGN:
            code = self.sign_code
        elif url == URL_GAME_SIGN_INIT:
            data = self.after if URL_GAME_REPLENISH in self.calls else self.before
        elif url == URL_GAME_REPLENISH:
            if self.replenish_code is None:
                raise httpx.ReadTimeout("test-timeout")
            if self.replenish_code == 503:
                return httpx.Response(503)
            code = self.replenish_code
        elif url == URL_GAME_SIGN_RECORD:
            data = self.records
        elif url == URL_GOLD:
            data = self.wallet
        else:
            self.fail("出现非预期请求")
        return httpx.Response(200, json={"code": code, "data": data, "msg": "private-value"})

    def report(self):
        with HttpClient() as http, patch("gacha_sign.platforms.kuro.datetime") as clock:
            http.close()
            http._client = httpx.Client(transport=httpx.MockTransport(self.request))
            clock.now.return_value.date.return_value = date(2026, 12, 24)
            p = KuroPlatform(Account("kuro", "kuro", {}), http)
            p.token, p.role_id, p.user_id = "unit-test", "role", "user"
            summary = RunSummary(p.game_signin())
            self.assertEqual(clock.now.call_args.args[0].key, "Asia/Shanghai")
        text = summary.format_text(for_chat=True)
        self.assertNotIn("private-value", text)
        self.assertNotIn("昨天的奖励", text)
        self.assertLessEqual(self.calls.count(URL_GAME_REPLENISH), 1)
        return text

    def test_paid_replenish(self):
        text = self.report()
        self.assertEqual(self.calls.count(URL_GAME_REPLENISH), 1)
        self.assertIn("游戏签到：「星声」x20", text)
        self.assertIn("限时签到：「高级共鸣促剂」x3", text)
        self.assertIn("游戏补签：自动补签成功 1 次；「中级能源核心」x2；消耗 150 金币；"
                      "余额 850 金币；本月剩余 2/4 次；仍漏签 2 天", text)

    def test_already_signed_separates_today_and_does_not_charge(self):
        self.sign_code = CODE_ALREADY_SIGNED
        self.before = self.after
        self.assertIn("游戏补签：今日已补签 1 次", self.report())
        self.assertNotIn(URL_GAME_REPLENISH, self.calls)

    def test_no_missed_days_or_today_makeup(self):
        self.before["omissionNnm"] = 0
        self.records.pop(0)
        text = self.report()
        self.assertIn("限时签到", text)
        self.assertNotIn("游戏补签", text)
        self.assertNotIn(URL_GAME_REPLENISH, self.calls)
        self.assertNotIn(URL_GOLD, self.calls)

    def test_exhausted_quota(self):
        self.before["repleNum"] = 4
        self.records.pop(0)
        self.assertIn("次数已用完", self.report())
        self.assertNotIn(URL_GAME_REPLENISH, self.calls)

    def test_missing_balance_or_stale_state(self):
        self.wallet = None
        self.after = self.before
        self.records = None
        text = self.report()
        self.assertIn("消耗 150 金币；余额未知；本月预计剩余 2/4 次", text)
        self.assertNotIn("仍漏签 3 天", text)

    def test_timeout_after_charge(self):
        self.replenish_code = None
        self.records = None
        self.wallet = {"goldNum": 0}
        self.after.update(repleNum=4, omissionNnm=0)
        self.before["repleNum"] = 3
        with self.assertLogs("gacha_sign.platforms.kuro"):
            text = self.report()
        self.assertIn("消耗 150 金币；余额 0 金币；本月剩余 0/4 次；本月无漏签", text)
        self.assertEqual(self.calls.count(URL_GAME_REPLENISH), 1)

    def test_rejected_or_uncertain_never_claims_spending_or_retries(self):
        self.records.pop(0)
        self.after = self.before
        for code in (503, None, 1513):
            with self.subTest(code=code), self.assertLogs("gacha_sign.platforms.kuro"):
                self.calls.clear()
                self.replenish_code = code
                text = self.report()
                self.assertIn("游戏签到：「星声」x20", text)
                self.assertIn("补签失败" if code == 1513 else "扣费结果未确认", text)
                self.assertNotIn("消耗", text)
                self.assertEqual(self.calls.count(URL_GAME_REPLENISH), 1)
