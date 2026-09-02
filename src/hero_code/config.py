from __future__ import annotations

import json
import os
import uuid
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


def prime_agent_home() -> Path:
    """prime-agent's config root, honoring its own env override."""
    override = os.environ.get("PRIME_AGENT_CODING_AGENT_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".prime" / "agent"


def prime_agent_session_path(number: int, name: str) -> str:
    """The transcript path HC dictates for a prime-agent session.

    prime-agent exposes no ``--session-id``, but ``--resume <path>`` accepts a
    path that does not exist yet and starts a fresh session there. Dictating the
    path makes creation and resume a single code path and removes any need to
    scan for a just-created transcript — which would be racy with many
    concurrent agents. Kept inside prime-agent's own ``sessions/`` directory so
    the session still appears in ``prime-agent list``.
    """
    filename = f"hc-{number}-{name}-{uuid.uuid4()}.jsonl"
    return str(prime_agent_home() / "sessions" / filename)


def prime_agent_runtime_dir() -> Path:
    """Directory holding HC-owned prime-agent runtime state (D1, D6).

    Created mode-0700 on demand: it holds the generated extension (executable
    code loaded into the agent) and the daemon socket, so it must be private
    rather than inherited from the caller's umask.
    """
    base = os.environ.get("XDG_RUNTIME_DIR")
    root = Path(base).expanduser() / APP_NAME if base else state_home() / "runtime"
    path = root / "prime-agent"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def prime_agent_daemon_socket() -> Path:
    """The single HC-owned prime-agent daemon socket (D1).

    One daemon for all HC prime-agent sessions, deliberately separate from the
    operator's personal daemon: `prime-agent update` on theirs cannot disrupt HC
    agents, and HC's daemon starts from hc's own environment, so the daemon's
    env-inheritance quirk degrades to empty HC_* rather than another agent's.
    Not one daemon per agent: that costs ~160 MB each.
    """
    return prime_agent_runtime_dir() / "daemon.sock"


def convos_dir() -> Path:
    return state_home() / "convos"


def identities_dir() -> Path:
    return state_home() / "identities"


def daemon_dir() -> Path:
    return state_home() / "daemon"


def daemon_pidfile() -> Path:
    return daemon_dir() / "hcd.pid"


def daemon_logfile() -> Path:
    return daemon_dir() / "hcd.log"


def mcp_http_dir() -> Path:
    return state_home() / "mcp-http"


def mcp_http_pidfile() -> Path:
    return mcp_http_dir() / "hc-mcp-http.pid"


def mcp_http_logfile() -> Path:
    return mcp_http_dir() / "hc-mcp-http.log"


def team_dir() -> Path:
    return state_home() / "team"


def team_dbfile() -> Path:
    return team_dir() / "ledger.sqlite3"


def team_socket() -> Path:
    return daemon_dir() / "team.sock"


def team_operator_credential() -> Path:
    return team_dir() / "operator-credential.json"


def team_session_credentials_dir() -> Path:
    return team_dir() / "session-credentials"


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
# The shared hc-mcp streamable-HTTP listener. Loopback only, and deliberately
# clear of the local_brain llama server on 8012.
DEFAULT_MCP_HTTP_HOST = "127.0.0.1"
DEFAULT_MCP_HTTP_PORT = 8770

DEFAULT_LOCAL_LLAMA_SERVER = "http://127.0.0.1:8012"
DEFAULT_LOCAL_BASE_URL = f"{DEFAULT_LOCAL_LLAMA_SERVER}/v1"
DEFAULT_LOCAL_BRAIN_REPO = str(Path.home() / "projects" / "agent_work" / "local_brain")
DEFAULT_LOCAL_START_BRAIN = str(Path.home() / ".local" / "bin" / "start_brain")
DEFAULT_LOCAL_OPENCODE_CONFIG = str(
    Path.home() / ".config" / "opencode" / "opencode.json"
)
DEFAULT_LOCAL_HELPER_ALIAS = "gemma4:e4b-pi-helper"


@dataclass(frozen=True)
class Config:
    default_harness: Harness = DEFAULT_HARNESS
    local_base_url: str = DEFAULT_LOCAL_BASE_URL
    local_brain_repo: str = DEFAULT_LOCAL_BRAIN_REPO
    local_start_brain: str = DEFAULT_LOCAL_START_BRAIN
    local_opencode_config: str = DEFAULT_LOCAL_OPENCODE_CONFIG
    local_helper_alias: str = DEFAULT_LOCAL_HELPER_ALIAS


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
    if harness not in (
        "codex",
        "claude",
        "gemini",
        "antigravity",
        "opencode",
        "hermes",
        "local_agent",
        "pi",
        "prime_agent",
    ):
        raise ConfigError(
            f"{path}: default_harness must be one of "
            f"'codex', 'claude', 'gemini', 'antigravity', 'opencode', 'hermes', "
            f"'local_agent', 'pi', 'prime_agent'; got {harness!r}"
        )
    return Config(
        default_harness=harness,
        local_base_url=str(data.get("local_base_url", DEFAULT_LOCAL_BASE_URL)),
        local_brain_repo=str(data.get("local_brain_repo", DEFAULT_LOCAL_BRAIN_REPO)),
        local_start_brain=str(data.get("local_start_brain", DEFAULT_LOCAL_START_BRAIN)),
        local_opencode_config=str(
            data.get("local_opencode_config", DEFAULT_LOCAL_OPENCODE_CONFIG)
        ),
        local_helper_alias=str(
            data.get("local_helper_alias", DEFAULT_LOCAL_HELPER_ALIAS)
        ),
    )
