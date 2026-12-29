"""库街区（鸣潮）签到平台实现。

凭证与接口细节见 `api/kuro.yaml`。

token 来源可以是 APP 抓包（``source: android``）或网页登录
（``source: h5``）。JWT 本身不含来源信息，无法从 token 判断，
因此 :meth:`verify_credential` 会依次尝试两种 source 并缓存成功的一个。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx

from ..base import (
    Account,
    AuthExpiredError,
    CheckinResult,
    CheckinStatus,
    PlatformBase,
    format_reward,
)
from ..http import HttpClient

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
API_BASE = "https://api.kurobbs.com"

WUWA_GAME_ID = "3"
WUWA_SERVER_ID = "76402e5b20be2c39f095a152090afddc"

CODE_SUCCESS = 200
CODE_ALREADY_SIGNED = 1511
CODE_USER_INFO_ERROR = 1513
CODE_LOGIN_EXPIRED = 220

# Token 来源 profile：JWT 与创建时的 source 绑定，无法互换。
_SOURCE_PROFILES: dict[str, dict[str, str]] = {
    "h5": {"source": "h5", "version": "3.2.2"},
    "android": {"source": "android", "version": "3.1.3"},
}

URL_USER_MINE = f"{API_BASE}/user/mineV2"
URL_ROLE_LIST = f"{API_BASE}/user/role/findRoleList"
URL_GAME_SIGN = f"{API_BASE}/encourage/signIn/v2"
URL_GAME_SIGN_INIT = f"{API_BASE}/encourage/signIn/initSignInV2"
URL_GAME_REPLENISH = f"{API_BASE}/encourage/signIn/repleSigInV2"
URL_GOLD = f"{API_BASE}/encourage/gold/getTotalGold"
URL_GAME_SIGN_RECORD = f"{API_BASE}/encourage/signIn/queryRecordV2"

# 社区签到 / 社区任务
URL_BBS_SIGNIN = f"{API_BASE}/user/signIn"
URL_BBS_SIGNIN_INFO = f"{API_BASE}/user/signIn/info"
URL_FORUM_LIST = f"{API_BASE}/forum/list"
URL_POST_DETAIL = f"{API_BASE}/forum/getPostDetail"
URL_FORUM_LIKE = f"{API_BASE}/forum/like"
URL_SHARE_TASK = f"{API_BASE}/encourage/level/shareTask"
URL_TASK_PROCESS = f"{API_BASE}/encourage/level/getTaskProcess"

BBS_GAME_ID = "2"  # 社区签到的 gameId

WEBVIEW_UA = (
    "Mozilla/5.0 (Linux; Android 12; V2314A Build/W528JS; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
    "Chrome/103.0.5060.129 Mobile Safari/537.36"
)


def _number(data: dict, key: str) -> int | None:
    """零余额和零剩余次数有效，缺失值不能当作零。"""
    value = data.get(key)
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal() and len(value) <= 12:
        return int(value)
    return None


class KuroVerificationError(Exception):
    """库街区暂时无法校验凭证。"""


class KuroPlatform(PlatformBase):
    """库街区（鸣潮）签到平台。"""

    name = "kuro"
    display_name = "库街区"

    def __init__(self, account: Account, http: HttpClient, options=None):
        super().__init__(account, http, options)
        self.token: str = self.account.cred_get("auth_token", "") or ""
        # 运行时凭据（credentials.json）
        self.role_id: str = self.account.cred_get("role_id", "") or ""
        self.user_id: str = self.account.cred_get("user_id", "") or ""
        self.dev_code: str = self.account.cred_get("dev_code", "") or ""
        self.cred_source: str = self.account.cred_get("token_source", "") or ""

    def _ensure_dev_code(self) -> str:
        """生成或复用设备指纹（32位大写 hex），持久化到 credentials.json。"""
        if not self.dev_code:
            import uuid
            self.dev_code = uuid.uuid4().hex.upper()
            self.account.cred_set("dev_code", self.dev_code)
        return self.dev_code

    def _source_profile(self) -> dict[str, str]:
        """返回当前 token source 对应的 header profile。"""
        return _SOURCE_PROFILES.get(self.cred_source, _SOURCE_PROFILES["h5"])

    # ---- header ----
    def _okhttp_headers(self) -> dict[str, str]:
        """okhttp 风格请求头，用于基础接口。"""
        p = self._source_profile()
        return {
            "source": p["source"],
            "version": p["version"],
            "token": self.token,
            "devCode": self._ensure_dev_code(),
            "Content-Type": "application/x-www-form-urlencoded",
            "user-agent": "okhttp/3.11.0",
        }

    def _webview_headers(self) -> dict[str, str]:
        """WebView 风格请求头，用于游戏签到接口。"""
        p = self._source_profile()
        return {
            "source": p["source"],
            "version": p["version"],
            "token": self.token,
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://web-static.kurobbs.com",
            "Referer": "https://web-static.kurobbs.com/",
            "X-Requested-With": "com.kurogame.kjq",
            "User-Agent": WEBVIEW_UA,
            "devCode": f"0.0.0.0, {WEBVIEW_UA} KuroGameBox/{p['version']}",
            "Accept": "application/json, text/plain, */*",
        }

    # ---- 凭证校验 ----
    def verify_credential(self) -> bool:
        if not self.token:
            return False
        if not isinstance(self.token, str) or not self.token.isascii() or not self.token.isprintable() or " " in self.token:
            raise AuthExpiredError("库街区凭证格式无效，请重新获取")
        # 查询凭证本人的信息；使用缓存的 viewUserId 会在更换账号时读到旧用户。
        data = {"type": 1}

        # JWT token 与创建时的 source 绑定，但 token 本身不含 source 信息。
        # 策略：先尝试缓存的 source，失败则尝试另一种。
        cached = self.cred_source
        if cached and cached in _SOURCE_PROFILES:
            sources = [cached] + [k for k in _SOURCE_PROFILES if k != cached]
        else:
            sources = list(_SOURCE_PROFILES.keys())

        for source_key in sources:
            self.cred_source = source_key
            resp = self._http.post_form(URL_USER_MINE, data=data, headers=self._okhttp_headers())
            if not resp.is_http_ok:
                raise KuroVerificationError(f"库街区校验失败 (HTTP {resp.status_code})")
            if resp.code == CODE_SUCCESS and isinstance(resp.data, dict):
                mine = resp.data.get("mine", resp.data)
                uid = mine.get("userId") if isinstance(mine, dict) else None
                if not uid:
                    raise KuroVerificationError("库街区未返回用户 ID")
                if str(uid) != self.user_id:
                    self.role_id = ""
                    self.account.cred_set("role_id", "")
                self.user_id = str(uid)
                self.account.cred_set("user_id", self.user_id)
                if source_key != cached:
                    self.account.cred_set("token_source", source_key)
                    _logger.info("库街区 token source 检测为 %s", source_key)
                return True
            if resp.code != CODE_LOGIN_EXPIRED:
                raise KuroVerificationError(f"库街区校验失败 (code={resp.code})")

        self.cred_source = ""
        raise AuthExpiredError("库街区 token 已过期，请重新获取")

    def _ensure_role(self) -> bool:
        """获取鸣潮角色 ID（首次运行自动回填）。"""
        if self.role_id:
            return True
        resp = self._http.post_form(
            URL_ROLE_LIST, data={"gameId": WUWA_GAME_ID}, headers=self._okhttp_headers()
        )
        if resp.code == CODE_SUCCESS and isinstance(resp.data, list) and resp.data:
            self.role_id = str(resp.data[0].get("roleId", ""))
            if self.role_id:
                self.account.cred_set("role_id", self.role_id)
                return True
        return False

    # ---- 游戏签到 ----
    def game_signin(self) -> list[CheckinResult]:
        if not self._ensure_role():
            return [self._fail("game_signin", "未找到鸣潮角色", game="鸣潮")]
        headers = self._webview_headers()
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        data = {
            "gameId": WUWA_GAME_ID,
            "serverId": WUWA_SERVER_ID,
            "roleId": self.role_id,
            "userId": self.user_id,
            "reqMonth": today.strftime("%m"),
        }
        resp = self._http.post_form(URL_GAME_SIGN, data=data, headers=headers)
        code = resp.code
        if code in (CODE_SUCCESS, CODE_ALREADY_SIGNED):
            return self._sign_report(data, headers, today, fresh=code == CODE_SUCCESS)
        if code == CODE_LOGIN_EXPIRED:
            raise AuthExpiredError("游戏签到失败：token 已过期")
        if code == CODE_USER_INFO_ERROR:
            return [self._fail("game_signin", "游戏签到失败：用户信息异常(code=1513)", game="鸣潮")]
        return [self._fail("game_signin", f"游戏签到失败 code={code}", game="鸣潮")]

    def _query(self, url: str, data: dict, headers: dict) -> dict | list | None:
        """辅助查询失败不覆盖已经成功的签到。"""
        try:
            resp = self._http.post_form(url, data=data, headers=headers)
        except httpx.HTTPError:
            return None
        if resp.is_http_ok and resp.code == CODE_SUCCESS and isinstance(resp.data, (dict, list)):
            return resp.data
        return None

    def _sign_state(self, data: dict, headers: dict) -> dict:
        state = self._query(URL_GAME_SIGN_INIT, data, headers)
        return state if isinstance(state, dict) else {}

    def _daily_rewards(self, data: dict, headers: dict, today: date) -> dict[int, list[str]]:
        """按北京时间和奖励类型区分日签、补签、限时活动，接口按领取时间倒序返回。"""
        role = {k: v for k, v in data.items() if k != "reqMonth"}
        records = self._query(URL_GAME_SIGN_RECORD, role, headers)
        rewards: dict[int, list[str]] = {}
        if isinstance(records, list):
            for item in records:
                if not isinstance(item, dict) or str(item.get("sigInDate"))[:10] != today.isoformat():
                    continue
                kind = _number(item, "type")
                if kind is not None:
                    reward = format_reward(item.get("goodsName"), item.get("goodsNum"))
                    rewards.setdefault(kind, []).append(reward)
        return rewards

    def _sign_report(self, data: dict, headers: dict, today: date, *, fresh: bool) -> list[CheckinResult]:
        before = self._sign_state(data, headers) if fresh else {}
        missed = _number(before, "omissionNnm")
        limit = _number(before, "expendNum")
        used = _number(before, "repleNum")
        exhausted = limit is not None and used is not None and used >= limit
        attempted = bool(missed) and not exhausted
        makeup_code = None
        if attempted:
            # 补签会扣金币。超时或网关故障时只复查状态，不重发扣费请求。
            try:
                resp = self._http.post_form(URL_GAME_REPLENISH, data=data, headers=headers, retry=False)
                if resp.is_http_ok:
                    makeup_code = resp.code
            except httpx.HTTPError:
                _logger.warning("鸣潮补签请求异常，将复查签到状态")

        rewards = self._daily_rewards(data, headers, today)
        status = CheckinStatus.SUCCESS if fresh else CheckinStatus.ALREADY_SIGNED
        normal = "签到成功" if fresh else "今日已签到"
        results = [self._ok("game_signin", normal, "、".join(rewards.get(0, [])), status, game="鸣潮")]
        if rewards.get(3):
            results.append(self._ok("event_reward", "已领取", "、".join(rewards[3]), game="鸣潮"))

        makeup = rewards.get(1, [])
        if attempted or makeup:
            after = self._sign_state(data, headers)
            now_used = _number(after, "repleNum")
            increased = used is not None and now_used is not None and now_used > used
            confirmed = attempted and (makeup_code == CODE_SUCCESS or increased)
            if attempted and not confirmed:
                note = ("补签失败" if makeup_code is not None else
                        "本次扣费结果未确认，请核对库街区记录，未自动重试")
                _logger.warning("鸣潮补签未确认，接口返回码 %s", makeup_code)
                result = self._fail("game_replenish", f"code={makeup_code}", game="鸣潮")
                result.progress = note
                results.append(result)
            # 当天再次运行时只列出已记录的补签，不能将其归因于本次请求。
            if confirmed or makeup:
                count = 1 if confirmed else len(makeup)
                title = "自动补签成功" if confirmed else "今日已补签"
                details = [f"{title} {count} 次"]
                names = "、".join(filter(None, makeup[:count]))
                if names:
                    details.append(names)
                details.extend(self._replenish_resources(before, after, count, confirmed))
                results.append(self._ok("game_replenish", "；".join(details), game="鸣潮"))
        elif fresh and missed is None:
            results.append(self._ok("game_replenish", "无法查询漏签情况，未尝试补签",
                                    status=CheckinStatus.SKIPPED, game="鸣潮"))
        elif missed and exhausted:
            results.append(self._ok("game_replenish", f"本月次数已用完，仍漏签 {missed} 天",
                                    status=CheckinStatus.SKIPPED, game="鸣潮"))
        return results

    def _replenish_resources(self, before: dict, after: dict, count: int, confirmed: bool) -> list[str]:
        """消费按本次补签单价计算，余额独立查询，避免把社区任务奖励计入消耗。"""
        price = _number(before, "expendGold")
        if price is None:
            price = _number(after, "expendGold")
        details = [f"消耗 {price * count} 金币" if price is not None else "消耗未知"]
        wallet = self._query(URL_GOLD, {"gameId": "0"}, self._okhttp_headers())
        balance = _number(wallet, "goldNum") if isinstance(wallet, dict) else None
        details.append(f"余额 {balance} 金币" if balance is not None else "余额未知")

        limit = _number(after, "expendNum")
        if limit is None:
            limit = _number(before, "expendNum")
        used = _number(after, "repleNum")
        previous = _number(before, "repleNum")
        estimated = confirmed and previous is not None and (used is None or used <= previous)
        if estimated:
            used = previous + count
        if limit is not None and used is not None:
            prefix = "预计" if estimated else ""
            details.append(f"本月{prefix}剩余 {max(0, limit - used)}/{limit} 次")
        else:
            details.append("本月剩余次数未知")
        missed = _number(after, "omissionNnm")
        if missed is not None and not estimated:
            details.append(f"仍漏签 {missed} 天" if missed else "本月无漏签")
        return details

    # ---- 社区签到 ----
    def bbs_checkin(self) -> list[CheckinResult]:
        """社区每日签到。"""
        headers = self._okhttp_headers()
        # 查询签到状态
        info = self._http.post_form(URL_BBS_SIGNIN_INFO, data={"gameId": BBS_GAME_ID}, headers=headers)
        if info.code == CODE_SUCCESS and isinstance(info.data, dict) and info.data.get("hasSignIn"):
            return [self._ok("bbs_checkin", "社区今日已签到", status=CheckinStatus.ALREADY_SIGNED)]
        # 执行签到
        resp = self._http.post_form(URL_BBS_SIGNIN, data={"gameId": BBS_GAME_ID}, headers=headers)
        if resp.code == CODE_SUCCESS:
            gold = 0
            if isinstance(resp.data, dict):
                for g in resp.data.get("gainVoList", []):
                    if g.get("gainTyp") == 2:
                        gold = g.get("gainValue", 0)
            return [self._ok("bbs_checkin", "社区签到成功", f"+{gold}金币" if gold else "")]
        if resp.code == CODE_LOGIN_EXPIRED:
            raise AuthExpiredError("社区签到失败：token 已过期")
        return [self._fail("bbs_checkin", f"社区签到失败 code={resp.code}")]

    # ---- 社区每日任务 ----
    def bbs_tasks(self) -> list[CheckinResult]:
        """社区每日任务（浏览 / 点赞 / 分享）。"""
        headers = self._okhttp_headers()
        posts = self._get_post_list(headers)
        if not posts:
            return [self._fail("bbs_tasks", "获取帖子列表失败，跳过社区任务")]

        msgs: list[str] = []

        # 浏览
        viewed = 0
        for p in posts[:3]:
            r = self._http.post_form(
                URL_POST_DETAIL,
                data={"isOnlyPublisher": "0", "postId": p["postId"], "showOrderType": "2"},
                headers=headers,
            )
            if r.code == CODE_SUCCESS:
                viewed += 1
        msgs.append(f"浏览{viewed}/3")

        # 点赞
        liked = 0
        for p in posts[:5]:
            r = self._http.post_form(
                URL_FORUM_LIKE,
                data={
                    "forumId": p.get("forumId", "9"),
                    "gameId": WUWA_GAME_ID,
                    "likeType": "1",
                    "operateType": "1",
                    "postCommentId": "0",
                    "postCommentReplyId": "0",
                    "postId": p["postId"],
                    "postType": str(p.get("postType", "1")),
                    "toUserId": str(p.get("userId", "")),
                },
                headers=headers,
            )
            if r.code == CODE_SUCCESS:
                liked += 1
        msgs.append(f"点赞{liked}/5")

        # 分享
        shared = 0
        if posts:
            r = self._http.post_form(
                URL_SHARE_TASK,
                data={"gameId": WUWA_GAME_ID, "postId": posts[0]["postId"]},
                headers=headers,
            )
            if r.code == CODE_SUCCESS:
                shared = 1
        msgs.append(f"分享{shared}/1")

        all_done = viewed >= 3 and liked >= 5 and shared >= 1
        status = CheckinStatus.SUCCESS if all_done else CheckinStatus.FAILED
        return [CheckinResult(self.name, self.account.name, "bbs_tasks", status,
                              display_platform=self.display_name, progress="；".join(msgs))]

    def _get_post_list(self, headers: dict) -> list[dict]:
        """获取帖子列表（用于社区任务）。"""
        resp = self._http.post_form(
            URL_FORUM_LIST,
            data={
                "forumId": "9", "gameId": WUWA_GAME_ID,
                "pageIndex": "1", "pageSize": "20",
                "searchType": "3", "timeType": "0", "topicId": "0",
            },
            headers=headers,
        )
        if resp.code == CODE_SUCCESS and isinstance(resp.data, dict):
            posts = resp.data.get("postList", []) + resp.data.get("topList", [])
            return [
                {
                    "postId": str(p.get("postId", "")),
                    "userId": str(p.get("userId", "")),
                    "forumId": str(p.get("gameForumId", "9")),
                    "postType": str(p.get("postType", "1")),
                }
                for p in posts
                if isinstance(p, dict) and p.get("postId")
            ]
        return []

    # ---- 结果构造辅助 ----
    def _ok(self, action: str, message: str, reward: str = "", status: CheckinStatus = CheckinStatus.SUCCESS, game: str = "") -> CheckinResult:
        return CheckinResult(self.name, self.account.name, action, status, message, reward, game, self.display_name)

    def _fail(self, action: str, message: str, game: str = "") -> CheckinResult:
        return CheckinResult(self.name, self.account.name, action, CheckinStatus.FAILED, message, "", game, self.display_name)
