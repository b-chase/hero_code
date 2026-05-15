from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import Harness


APP_NAME = "hero_code"
DEFAULT_HARNESS: Harness = "codex"


def state_home() -> Path:
    override = os.environ.get("HC_STATE_HOME")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_STATE_HOME")
    if base:
        return Path(base).expanduser() / APP_NAME
    return Path.home() / ".local" / "state" / APP_NAME


def config_home() -> Path:
    override = os.environ.get("HC_CONFIG_HOME")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base).expanduser() / APP_NAME
    return Path.home() / ".config" / APP_NAME


# Defaults for `hc --local`. Override via `~/.config/hero_code/config.json`
# if your llama-server runs on a different port or your local_brain checkout
# lives somewhere else. If you run multiple llama-servers on the same host,
# be careful: `hc --local` trusts whichever server it reaches at this URL.
DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:8012/v1"
DEFAULT_LOCAL_BRAIN_REPO = str(Path.home() / "projects" / "local_brain")


@dataclass(frozen=True)
class Config:
    default_harness: Harness = DEFAULT_HARNESS
    local_base_url: str = DEFAULT_LOCAL_BASE_URL
    local_brain_repo: str = DEFAULT_LOCAL_BRAIN_REPO


class ConfigError(RuntimeError):
    pass


def load_config() -> Config:
    path = config_home() / "config.json"
    if not path.exists():
        return Config()
    try:
        data: dict[str, Any] = json.loads(path.read_text())
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
    harness = data.get("default_harness", DEFAULT_HARNESS)
    if harness not in ("codex", "claude", "opencode"):
        raise ConfigError(
            f"{path}: default_harness must be one of "
            f"'codex', 'claude', 'opencode'; got {harness!r}"
        )
    return Config(
        default_harness=harness,
        local_base_url=str(data.get("local_base_url", DEFAULT_LOCAL_BASE_URL)),
        local_brain_repo=str(data.get("local_brain_repo", DEFAULT_LOCAL_BRAIN_REPO)),
    )
