"""读取以平台代号为键的账号配置。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import yaml

from .base import Account
from .storage import write_private

#: 默认配置文件名
DEFAULT_CONFIG_NAME = "config.yaml"


class ConfigError(Exception):
    """配置加载/校验错误。"""


@dataclass(frozen=True)
class QQBotConfig:
    appid: str
    appsecret: str = field(repr=False)


class AppConfig:
    """整体配置，使用平台代号索引账号。

    通过 :meth:`save` 把账号字段的变更持久化回 YAML 文件。
    """

    def __init__(self, data: dict[str, Any], path: Path):
        self._raw = data
        self.path = path
        self.debug = bool(data.get("debug", False))
        self.service = data.get("service", {})
        self.defaults: dict[str, Any] = data.get("defaults", {}) or {}
        if not isinstance(self.defaults, dict):
            raise ConfigError("defaults 必须是字典")
        raw_accounts = data.get("accounts", {})
        self._dirty = False
        if not isinstance(raw_accounts, dict):
            raise ConfigError("accounts 必须是以平台代号为键的字典")
        self.accounts: dict[str, Account] = {}
        for platform, item in raw_accounts.items():
            if not isinstance(platform, str) or not platform or platform != platform.strip().lower():
                raise ConfigError("accounts 的键必须是非空的小写平台代号")
            if not isinstance(item, dict):
                raise ConfigError(f"accounts.{platform} 必须是字典")
            if platform == "kuro":
                raise ConfigError("库街区凭证保存在 credentials.json，请移除 accounts.kuro 并在私聊中设置凭证")
            if "platform" in item:
                raise ConfigError(f"accounts.{platform} 已由平台代号标识，请移除重复的 platform 字段")
            name = str(item.get("name") or platform)
            self.accounts[platform] = Account(name, platform, item, self._mark_dirty)

    @cached_property
    def qqbot(self) -> QQBotConfig:
        """仅启动 QQ 服务时需要接入凭证，一次性签到可省略整个 qqbot 节。"""
        settings = self._raw.get("qqbot")
        if not isinstance(settings, dict):
            raise ConfigError("请在配置文件中填写 qqbot.appid 和 qqbot.appsecret")
        appid = str(settings.get("appid", "")).strip()
        if not re.fullmatch("[0-9]+", appid):
            raise ConfigError("qqbot.appid 必须是数字 ID")
        secret = settings.get("appsecret")
        if not isinstance(secret, str) or not secret.strip():
            raise ConfigError("qqbot.appsecret 必须是非空字符串")
        if settings.keys() - {"appid", "appsecret"}:
            raise ConfigError("qqbot 仅支持 appid 和 appsecret，所有私聊用户均可执行命令")
        return QQBotConfig(appid, secret.strip())

    # ---- 持久化 ----

    def _mark_dirty(self) -> None:
        self._dirty = True

    def save(self) -> None:
        """若配置有变更，则写回 YAML 文件。"""
        if not self._dirty:
            return
        write_private(self.path, yaml.safe_dump(self._raw, allow_unicode=True, sort_keys=False))
        self._dirty = False


def find_config_path(explicit: str | None = None) -> Path:
    return Path(explicit or os.environ.get("GACHA_SIGN_CONFIG_PATH") or DEFAULT_CONFIG_NAME).expanduser()


def load_config(explicit: str | None = None) -> AppConfig:
    """加载配置文件。文件不存在时抛出 :class:`ConfigError`。"""
    path = find_config_path(explicit)
    if not path.exists():
        raise ConfigError(
            f"配置文件不存在: {path}\n"
            f"请复制 config.example.yaml 为 config.yaml 并填写账号信息。"
        )
    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError:
        raise ConfigError(f"YAML 格式错误: {path}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件格式错误，应为 YAML 字典: {path}")
    return AppConfig(data, path.resolve())
