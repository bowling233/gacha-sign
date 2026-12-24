"""CLI、QQ 命令和定时任务共用的签到与凭证校验入口。"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

import httpx
from filelock import FileLock, Timeout

from .base import Account, AuthExpiredError, CheckinResult, CheckinStatus, format_results
from .config import AppConfig, load_config
from .credentials import CREDENTIALS_FILENAME, CredentialStore
from .http import HttpClient
from .platforms import get_platform_cls
from .platforms.kuro import KuroPlatform, KuroVerificationError

logger = logging.getLogger("gacha_sign")


class JobBusy(Exception):
    """其他进程或会话正在操作同一份账号数据。"""


@dataclass
class RunSummary:
    results: list[CheckinResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(r.status.is_ok or r.status.is_neutral for r in self.results)

    def format_text(self, *, for_chat: bool = False) -> str:
        if not self.results:
            return "没有需要执行的账号。"
        accounts = {(r.platform, r.account) for r in self.results}
        failed = {(r.platform, r.account) for r in self.results
                  if not (r.status.is_ok or r.status.is_neutral)}
        results = self.results
        if for_chat:
            # 平台异常可能含完整请求 URL、服务端原文甚至 token，只在本机记录详情。
            errors = {
                CheckinStatus.AUTH_EXPIRED: "凭证无效，请更新账号凭证",
                CheckinStatus.CAPTCHA_NEEDED: "需要手动完成验证",
                CheckinStatus.FAILED: "执行失败，详情见服务日志",
            }
            results = []
            for result in self.results:
                message = errors.get(result.status)
                if result.platform == "kuro" and result.status == CheckinStatus.AUTH_EXPIRED:
                    message = "库街区凭证已失效，请私聊发送 kuro <auth_token>"
                results.append(replace(result, message=message, reward="") if message else result)
        return f"{format_results(results)}\n成功 {len(accounts - failed)}/{len(accounts)} 个账号"


@contextmanager
def account_data(config: AppConfig) -> Iterator[tuple[AppConfig, CredentialStore]]:
    """串行处理同一目录的配置与凭证；取锁后重读，避免覆盖其他任务的更新。"""
    lock = FileLock(config.path.parent / ".gacha-sign.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        raise JobBusy("已有签到或校验任务正在执行。") from None
    try:
        config = load_config(str(config.path))
        store = CredentialStore(config.path.parent / CREDENTIALS_FILENAME)
        if store.get("kuro", "auth_token"):
            config.accounts["kuro"] = Account("kuro", "kuro", {})
        yield config, store
    finally:
        lock.release()


def update_kuro_token(config: AppConfig, token: str) -> None:
    """只读校验新凭证，成功后原子写入 token 和与其匹配的账号信息。"""
    with account_data(config) as (_, store), HttpClient() as http:
        account = Account("kuro", "kuro", {})
        account.bind_credentials(store)
        kuro = KuroPlatform(account, http)
        kuro.token = token
        try:
            if not kuro.verify_credential():
                raise AuthExpiredError("库街区凭证无效")
        except httpx.HTTPError:
            raise KuroVerificationError("连接库街区失败，请稍后重试") from None
        store.set("kuro", "auth_token", token)
        store.save()


def run(config: AppConfig, *, account_filter: str | None = None, check_only: bool = False) -> RunSummary:
    summary = RunSummary()
    with account_data(config) as (config, store), HttpClient() as http:
        for acc in config.accounts.values():
            if account_filter and acc.platform != account_filter:
                continue
            cls = get_platform_cls(acc.platform)
            acc.bind_credentials(store)
            result = CheckinResult(acc.platform, acc.name, "verify_credential", CheckinStatus.FAILED,
                                   display_platform=cls.display_name if cls else "")
            try:
                if cls is None:
                    result.message = "不支持的平台"
                else:
                    platform = cls(acc, http, dict(config.defaults))
                    logger.info("校验凭证 %s/%s", acc.platform, acc.name)
                    if not platform.verify_credential():
                        raise AuthExpiredError("凭证无效，请更新账号凭证")
                    if not check_only:
                        summary.results.extend(platform.run_all())
                        continue
                    result.status = CheckinStatus.SUCCESS
                    result.message = "凭证有效"
            except AuthExpiredError as exc:
                result.status = CheckinStatus.AUTH_EXPIRED
                result.message = str(exc)
            except Exception:
                logger.exception("执行失败 %s/%s", acc.platform, acc.name)
                result.message = "执行异常，详情见服务日志"
            finally:
                store.save()
                config.save()
            summary.results.append(result)
    return summary
