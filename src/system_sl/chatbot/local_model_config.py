"""Separate local-model config for task enrichment / knowledge notes.

This is deliberately independent from ``ChatConfig``: the chat LLM keeps
using its configured provider (e.g. OpenRouter), while enrichment and link
notes only ever talk to a loopback endpoint chosen here.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from system_sl.utils.paths import get_tasks_file_path

LOCAL_PROVIDERS = ("managed", "lmstudio", "ollama", "endpoint")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def is_loopback_url(value: str | None) -> bool:
    if not value:
        return False
    try:
        host = (urlsplit(str(value)).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOCAL_HOSTS


@dataclass
class LocalModelConfig:
    provider: str = ""  # managed | lmstudio | ollama | endpoint | ""
    base_url: str = ""
    model: str = ""
    model_key: str = "qwen3-0.6b-q8_0"
    managed_idle_seconds: int = 120

    @property
    def configured(self) -> bool:
        if self.provider == "managed":
            return bool(self.model_key)
        return bool(self.provider and self.base_url and self.model)

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.provider:
            return errors
        if self.provider not in LOCAL_PROVIDERS:
            errors.append(f"Unknown local model provider: {self.provider}")
        if self.provider == "managed":
            if not self.model_key:
                errors.append("Managed local model key is required")
            return errors
        if not is_loopback_url(self.base_url):
            errors.append("Local model endpoint must be on this machine (localhost/127.0.0.1)")
        if not self.model:
            errors.append("Local model name is required")
        return errors


def local_model_config_path() -> Path:
    return Path(get_tasks_file_path("local_model_config.json"))


def load_local_model_config() -> LocalModelConfig:
    try:
        data = json.loads(local_model_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return LocalModelConfig()
    if not isinstance(data, dict):
        return LocalModelConfig()
    provider = str(data.get("provider") or "")
    if provider not in LOCAL_PROVIDERS:
        provider = ""
    try:
        idle = int(data.get("managed_idle_seconds") or 120)
    except (TypeError, ValueError):
        idle = 120
    idle = max(10, min(idle, 3600))
    return LocalModelConfig(
        provider=provider,
        base_url=str(data.get("base_url") or ""),
        model=str(data.get("model") or ""),
        model_key=str(data.get("model_key") or "qwen3-0.6b-q8_0"),
        managed_idle_seconds=idle,
    )


def save_local_model_config(config: LocalModelConfig) -> None:
    errors = config.validate()
    if errors:
        raise ValueError("; ".join(errors))
    path = local_model_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "provider": config.provider,
        "base_url": config.base_url.rstrip("/"),
        "model": config.model,
        "model_key": config.model_key,
        "managed_idle_seconds": int(config.managed_idle_seconds),
    }
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".local_model.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
