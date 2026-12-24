"""按平台代号保存账号的运行时凭证。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ConfigError
from .storage import write_private

CREDENTIALS_FILENAME = "credentials.json"


class CredentialStore:
    """按平台键存取凭据，延迟写入磁盘。"""

    def __init__(self, path: Path):
        self._path = path
        self._data: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        if self._path.exists():
            try:
                self._data = json.loads(self._path.read_text(encoding="utf-8"))
                if not isinstance(self._data, dict) or not all(isinstance(v, dict) for v in self._data.values()):
                    raise ValueError
            except ValueError:
                raise ConfigError(f"凭据文件格式错误: {self._path}") from None

    def get(self, platform: str, key: str, default: Any = None) -> Any:
        return self._data.get(platform, {}).get(key, default)

    def set(self, platform: str, key: str, value: Any) -> None:
        entry = self._data.setdefault(platform, {})
        if key not in entry or entry[key] != value:
            entry[key] = value
            self._dirty = True

    def save(self) -> None:
        """若有变更则写入磁盘。"""
        if not self._dirty:
            return
        write_private(self._path, json.dumps(self._data, ensure_ascii=False, indent=2))
        self._dirty = False
