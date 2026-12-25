"""설정과 매매 상태를 파일로, 앱 키를 OS 키체인에 저장한다."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import keyring

from .engine import State
from .settings import Settings

KEYCHAIN_SERVICE = "Top-Traders 키움 모의투자"


def data_dir() -> Path:
    if override := os.environ.get("TOP_TRADERS_HOME"):
        path = Path(override)
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / "Top-Traders"
    else:
        path = Path.home() / ".top-traders"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write(path: Path, data: dict[str, Any]) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def load_settings() -> Settings:
    path = data_dir() / "settings.json"
    if not path.exists():
        return Settings()
    return Settings.from_dict(json.loads(path.read_text(encoding="utf-8")))


def save_settings(settings: Settings) -> None:
    _write(data_dir() / "settings.json", settings.to_dict())


class StateFile:
    """앱 키마다 따로 두어 다른 계좌의 포지션과 섞이지 않게 한다."""

    def __init__(self, app_key: str) -> None:
        digest = hashlib.sha256(app_key.encode()).hexdigest()[:12]
        self.path = data_dir() / f"state-{digest}.json"
        self._saved: dict[str, Any] | None = None

    def load(self) -> State:
        if not self.path.exists():
            return State()
        return State.from_dict(json.loads(self.path.read_text(encoding="utf-8")))

    def save(self, state: State) -> None:
        data = state.to_dict()
        if data != self._saved:
            _write(self.path, data)
            self._saved = data


def load_keys() -> tuple[str, str]:
    return (
        keyring.get_password(KEYCHAIN_SERVICE, "app_key") or "",
        keyring.get_password(KEYCHAIN_SERVICE, "app_secret") or "",
    )


def save_keys(app_key: str, app_secret: str) -> None:
    keyring.set_password(KEYCHAIN_SERVICE, "app_key", app_key)
    keyring.set_password(KEYCHAIN_SERVICE, "app_secret", app_secret)
