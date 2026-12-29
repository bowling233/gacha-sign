"""签到结果分组、奖励明细与隐私保护。"""

import unittest
from datetime import date
from unittest.mock import Mock, patch

import httpx

from gacha_sign.base import Account, CheckinResult, CheckinStatus, format_results, format_reward
from gacha_sign.http import ApiResponse
from gacha_sign.platforms.kuro import KuroPlatform
from gacha_sign.platforms.mihoyo import MihoyoPlatform
from gacha_sign.platforms.skland import SklandPlatform
from gacha_sign.platforms.tajiduo import TajiduoPlatform
from gacha_sign.runner import RunSummary


def response(data, code=0, message=""):
    return ApiResponse(httpx.Response(200, json={"code": code, "data": data, "message": message}))


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.sk = SklandPlatform(Account("主号", "skland", {}), self.http)
        self.sk._did = "test-device"
        self.mhy = MihoyoPlatform(Account("主号", "mihoyo", {}), self.http)

    def test_app_game_action_hierarchy(self):
        mhy, sk = self.mhy, self.sk
        results = [
            mhy._ok("game_signin", "今日已签到", "「正式调查员记录」x2", game="绝区零"),
            mhy._ok("game_signin", "今日已签到", "「冒险家的经验」x3", game="原神"),
            mhy._ok("bbs_checkin", "社区今日已签到"),
            mhy._ok("bbs_tasks", "浏览3；点赞5；分享1"),
            sk._result(True, "今日已签到", "", "终末地", "昵称"),
            sk._ok("bbs_checkin", "明日方舟今日已检票", game="明日方舟"),
            sk._ok("bbs_checkin", "终末地今日已检票", game="终末地"),
            sk._ok("bbs_tasks", "浏览5/5；点赞10/10；分享2/2"),
        ]
        expected = """- ✅ 米游社
    - 绝区零：
        - 游戏签到：「正式调查员记录」x2
    - 原神：
        - 游戏签到：「冒险家的经验」x3
    - 社区签到：社区今日已签到
    - 社区任务：浏览3；点赞5；分享1
- ✅ 森空岛
    - 终末地：
        - 游戏签到：今日已签到
        - 社区签到：终末地今日已检票
    - 明日方舟：
        - 社区签到：明日方舟今日已检票
    - 社区任务：浏览5/5；点赞10/10；分享2/2
成功 2/2 个账号"""
        for chat in (True, False):
            self.assertEqual(RunSummary(results).format_text(for_chat=chat), expected)

    def test_multiple_roles_failure_and_credential_check(self):
        results = [
            self.sk._result(True, "今日已签到", "", "终末地", "甲"),
            self.sk._result(False, "private-token", "", "终末地", "乙"),
            CheckinResult("kuro", "kuro", "verify_credential", CheckinStatus.AUTH_EXPIRED,
                          "private-token", display_platform="库街区"),
        ]
        text = RunSummary(results).format_text(for_chat=True)
        self.assertIn("- ❌ 森空岛", text)
        self.assertIn("游戏签到（甲）：今日已签到", text)
        self.assertIn("游戏签到（乙）：执行失败", text)
        self.assertIn("    - 凭证校验：库街区凭证已失效", text)
        self.assertNotIn("private-token", text)
        self.assertIn("成功 0/2 个账号", text)

    def test_skland_reward_variants(self):
        resp = response({"awards": [{"count": 10, "resource": {"name": "龙门币"}}]})
        self.assertEqual(self.sk._parse_sign_resp(resp)[2], "「龙门币」x10")
        items = {"a": {"name": "道具", "count": 2}}
        resp = response({"awardIds": [{"id": "a"}], "resourceInfoMap": items})
        self.assertEqual(self.sk._parse_sign_resp(resp)[2], "「道具」x2")
        calendar = {"hasToday": True, "calendar": [
            {"awardId": "a", "done": True}, {"awardId": "b", "done": False}],
            "resourceInfoMap": items}
        self.http.post_json.return_value = response(None, 1, "请勿重复签到")
        self.http.get.return_value = response(calendar)
        role = {"roles": [{"roleId": "1", "serverId": "2"}]}
        self.assertEqual(self.sk._sign_endfield(role)[0][2], "「道具」x2")
        self.http.get.return_value = response(dict(calendar, hasToday=False))
        self.assertEqual(self.sk._endfield_reward("3_1_2"), "")
        self.http.get.side_effect = httpx.ReadTimeout("timeout")
        self.assertEqual(self.sk._sign_endfield(role)[0][:3], (True, "今日已签到", ""))

    def test_rewards_and_role_name(self):
        kuro = KuroPlatform(Account("kuro", "kuro", {}), self.http)
        self.http.post_form.return_value = response([
            {"goodsName": "星声", "goodsNum": 20, "type": 0, "sigInDate": "2026-12-24 00:01:00"}
        ], 200)
        self.assertEqual(kuro._daily_rewards({}, {}, date(2026, 12, 24)), {0: ["「星声」x20"]})
        self.assertEqual(format_reward("星声"), "「星声」")
        self.assertEqual(format_reward(None, 10), "")
        tj = TajiduoPlatform(Account("主号", "tajiduo", {}), self.http)
        self.http.get.return_value = response([{"name": "甲硬币", "num": 10000}])
        reward = tj._today_reward_from_state("1", "2", {"days": 1})
        self.assertEqual(reward, "「甲硬币」x10000")
        tj.role_ids, tj.role_names = ["1"], {"1": "昵称"}
        with patch.object(tj, "_sign_one_role", return_value=(True, "今日已签到", reward)):
            report = format_results(tj.game_signin())
        self.assertIn("    - 异环：\n        - 游戏签到：「甲硬币」x10000", report)
        self.assertNotIn("昵称", report)

    def test_mihoyo_first_day_and_completed_tasks(self):
        self.http.get.return_value = response({"awards": [{"name": "材料", "cnt": 3}]})
        info = response({"total_sign_day": 0, "is_sign": False})
        self.assertEqual(self.mhy._query_reward("", "", "", {}, info), "「材料」x3")
        self.http.get.return_value = response({"states": [
            {"mission_id": 59, "happened_times": 3}, {"mission_id": 60, "happened_times": 5},
            {"mission_id": 61, "is_get_award": True},
        ]})
        self.assertIn("社区任务：浏览3；点赞5；分享1", format_results(self.mhy.bbs_tasks()))
        self.http.post_json.assert_not_called()

    def test_partial_task_progress_survives_redaction(self):
        kuro = KuroPlatform(Account("kuro", "kuro", {}), self.http)
        self.http.post_form.return_value = response({}, 200)
        with patch.object(kuro, "_get_post_list", return_value=[{"postId": "1"}]):
            results = kuro.bbs_tasks()
        results[0].message = "private-token"
        report = RunSummary(results).format_text(for_chat=True)
        self.assertIn("❌ 库街区", report)
        self.assertIn("社区任务：浏览1/3；点赞1/5；分享1/1", report)
        self.assertNotIn("private-token", report)
