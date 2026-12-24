"""通过 QQ 私聊管理签到，共用本地的账号与运行记录。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import signal
from collections import OrderedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .base import AuthExpiredError
from .config import AppConfig, ConfigError
from .qq import QQBot
from .runner import JobBusy, run, update_kuro_token
from .platforms.kuro import KuroVerificationError
from .storage import write_private

logger = logging.getLogger(__name__)
COMMANDS = {"whoami", "help", "bind", "unbind", "run", "check", "status", "kuro"}
HELP = """gacha-sign 二游签到
help  查看帮助
whoami  查看当前会话中的个人 OpenID
kuro <auth_token>  私聊更新库街区凭证
run  执行签到
check  校验凭证
status  查看上次签到结果
bind  将每日推送绑定到本会话
unbind  取消每日推送"""


def daily_trigger(settings: dict) -> CronTrigger | None:
    enabled = settings.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("service.schedule.enabled 必须为布尔值")
    if not enabled:
        return None
    time = settings.get("time", "09:00")
    if not isinstance(time, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time):
        raise ConfigError('service.schedule.time 格式须为 "HH:MM"')
    hour, minute = map(int, time.split(":"))
    try:
        zone = ZoneInfo(settings.get("timezone", "Asia/Shanghai"))
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise ConfigError("service.schedule.timezone 须为 IANA 时区名") from None
    return CronTrigger(hour=hour, minute=minute, timezone=zone)


class Service:
    def __init__(self, config: AppConfig, bot: QQBot):
        self.config = config
        self.bot = bot
        settings = config.service
        if not isinstance(settings, dict) or not isinstance(settings.get("schedule", {}), dict):
            raise ConfigError("service 和 service.schedule 必须是字典")
        self.trigger = daily_trigger(settings.get("schedule", {}))
        self.state_path = config.path.parent / f"service-{bot.app_id}.json"
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
            self.target = state.get("target_openid")
            self.last_report = state.get("last_report", "")
            if self.target is not None and (not isinstance(self.target, str) or not self.target.strip()):
                raise ValueError
            if not isinstance(self.last_report, str):
                raise ValueError
        except (AttributeError, TypeError, ValueError):
            raise ConfigError(f"服务状态文件格式错误: {self.state_path}") from None
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.tasks: set[asyncio.Task] = set()
        self.job_lock = asyncio.Lock()

    def save(self, target: str | None, report: str) -> None:
        state = {"target_openid": target, "last_report": report}
        write_private(self.state_path, json.dumps(state, ensure_ascii=False, indent=2))
        self.target, self.last_report = target, report

    def start_task(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.task_done)

    def task_done(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            logger.error("QQ 任务失败: %s", exc, exc_info=exc)

    def dispatch(self, event: str, data: dict) -> None:
        if event != "C2C_MESSAGE_CREATE":
            return
        sender = (data.get("author") or {}).get("user_openid")
        words = (data.get("content") or "").split()
        msg_id = data.get("id")
        if not (sender and msg_id and words and words[0] in COMMANDS):
            return
        if msg_id in self.seen:
            return
        self.seen[msg_id] = None
        if len(self.seen) > 2048:
            self.seen.popitem(last=False)
        command = " ".join(words)
        self.start_task(self.handle(command, sender, msg_id))

    async def execute(self, check_only: bool) -> str:
        if self.job_lock.locked():
            raise JobBusy("已有签到或校验任务正在执行。")
        async with self.job_lock:
            summary = await asyncio.to_thread(run, self.config, check_only=check_only)
            if not summary.ok:
                logger.warning("任务结果\n%s", summary.format_text())
            report = summary.format_text(for_chat=True)
            if not check_only:
                self.save(self.target, report)
            return report

    async def handle(self, command: str, sender: str, msg_id: str) -> None:
        # 未知命令可能包含误发的凭证，不记录其原文。
        verb, _, argument = command.partition(" ")
        logger.info("收到 QQ 命令 command=%s sender_openid=%s msg_id=%s",
                    verb if verb in COMMANDS else "unknown", sender, msg_id)
        try:
            if command == "whoami":
                reply = f"你的 OpenID：{sender}"
            elif command == "help":
                reply = HELP
            elif verb == "kuro":
                if not argument or len(argument.split()) != 1:
                    reply = "用法：kuro <auth_token>"
                else:
                    await asyncio.to_thread(update_kuro_token, self.config, argument)
                    reply = "已更新库街区凭证。"
            elif command == "bind":
                self.save(sender, self.last_report)
                reply = "已将每日签到推送绑定到当前会话。"
            elif command == "unbind":
                self.save(None, self.last_report)
                reply = "已取消每日签到推送。"
            elif command == "status":
                reply = self.last_report or "暂无签到结果。"
            elif command in ("run", "check"):
                reply = await self.execute(check_only=command == "check")
            else:
                reply = HELP
        except AuthExpiredError:
            reply = "库街区凭证无效或已过期，请重新网页登录。"
        except KuroVerificationError:
            reply = "暂时无法校验库街区凭证，请稍后重试。"
        except JobBusy as exc:
            reply = str(exc)
        except Exception:
            logger.exception("处理签到命令失败")
            reply = "执行失败，详情见服务日志。"
        await self.bot.send(sender, reply, msg_id)
        logger.info("已回复 QQ 命令 msg_id=%s", msg_id)

    async def scheduled(self) -> None:
        try:
            report = await self.execute(check_only=False)
        except JobBusy as exc:
            logger.warning("定时签到跳过: %s", exc)
            return
        if self.target:
            await self.bot.send(self.target, report)

    async def enqueue_scheduled(self) -> None:
        self.start_task(self.scheduled())


async def serve(config: AppConfig) -> None:
    settings = config.qqbot
    timeout = aiohttp.ClientTimeout(total=30, sock_connect=15)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as http:
        bot = QQBot(http, settings.appid, settings.appsecret)
        service = Service(config, bot)
        scheduler = AsyncIOScheduler()
        if service.trigger:
            scheduler.add_job(service.enqueue_scheduled, service.trigger, misfire_grace_time=3600)
            scheduler.start()
            logger.info("每日签到计划: %s (%s)", service.trigger, service.trigger.timezone)
        listener = asyncio.create_task(bot.listen(service.dispatch))
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGTERM, listener.cancel)
        except NotImplementedError:  # Windows
            pass
        try:
            await listener
        except asyncio.CancelledError:
            pass
        finally:
            if scheduler.running:
                scheduler.shutdown(wait=False)
            if service.tasks:
                await asyncio.gather(*service.tasks, return_exceptions=True)
