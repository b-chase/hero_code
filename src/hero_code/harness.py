from __future__ import annotations

import json
import shlex
import os
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config
from .models import Harness, Session


class HarnessError(RuntimeError):
    pass


def agent_command(
    session: Session,
    prompt: str | None = None,
    yolo: bool = False,
    resume: bool = False,
) -> list[str]:
    if session.harness == "codex":
        cmd = ["codex"]
        if resume:
            cmd.extend(["resume", "--last"])
        cmd.extend(["--cd", session.directory])
        if yolo:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        if prompt:
            cmd.append(prompt)
        return cmd

    if session.harness == "claude":
        cmd = ["claude", "--name", session.name]
        if resume:
            cmd.append("--continue")
        if yolo:
            cmd.append("--dangerously-skip-permissions")
        if prompt:
            cmd.append(prompt)
        return cmd

    if session.harness == "opencode":
        if yolo:
            raise HarnessError("--yolo is not supported for opencode yet")
        cmd = ["opencode", session.directory]
        if resume:
            cmd.append("--continue")
        if session.local_model:
            cmd.extend(["--model", session.local_model])
        if session.local_agent:
            cmd.extend(["--agent", session.local_agent])
        if prompt:
            cmd.extend(["--prompt", prompt])
        return cmd

    if session.harness == "shell":
        if yolo:
            raise HarnessError("--yolo is only valid for agent sessions")
        if resume:
            raise HarnessError("--resume is only valid for agent sessions")
        if prompt:
            raise HarnessError("--prompt is only valid for agent sessions")
        shell = os.environ.get("SHELL") or "/bin/bash"
        return [shell, "-l"]

    raise HarnessError(f"unsupported harness: {session.harness}")


def shell_command(argv: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in argv)


def shell_command_with_env(session: Session, argv: list[str]) -> str:
    env = {
        "HC_AGENT_NAME": session.name,
        "HC_AGENT_NUMBER": str(session.number),
        "HC_AGENT_HARNESS": session.harness,
        "HC_AGENT_DIRECTORY": session.directory,
        "HC_TMUX_SESSION": session.tmux_session,
    }
    env_prefix = " ".join(
        f"{key}={shlex.quote(value)}" for key, value in env.items()
    )
    return f"{env_prefix} {shell_command(argv)}"


def parse_harness(
    codex: bool,
    claude: bool,
    opencode: bool,
    shell: bool = False,
    local: bool = False,
) -> Harness | None:
    selected = [
        ("codex", codex),
        ("claude", claude),
        ("opencode", opencode),
        ("shell", shell),
    ]
    enabled = [name for name, value in selected if value]
    if local:
        # --local is a modifier on the opencode harness. Combining it with
        # a different explicit harness is a user error.
        non_opencode = [n for n in enabled if n != "opencode"]
        if non_opencode:
            raise HarnessError(
                "--local is only valid with the opencode harness "
                f"(got --{non_opencode[0]})"
            )
        return "opencode"
    if len(enabled) > 1:
        raise HarnessError("choose only one of --codex, --claude, --opencode, or --shell")
    if not enabled:
        return None
    return enabled[0]  # type: ignore[return-value]


def resolve_local_target(config: Config) -> tuple[str, str | None]:
    """Discover the running llama-server's model and look it up in local_brain.

    Returns (opencode_model, harness_agent_or_none). Raises HarnessError on
    any mismatch — there are no silent fallbacks.
    """
    url = config.local_base_url.rstrip("/") + "/models"
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            if resp.status != 200:
                raise HarnessError(
                    f"local llama-server at {url} returned HTTP {resp.status}"
                )
            payload = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise HarnessError(
            f"local llama-server not reachable at {url} ({exc}). "
            f"Start it with: start_brain   (or `start_brain <server_alias>`)"
        ) from exc
    except json.JSONDecodeError as exc:
        raise HarnessError(f"malformed /v1/models response from {url}: {exc}") from exc

    data = payload.get("data") or []
    if not data:
        raise HarnessError(f"{url} returned no models in `data`")
    server_alias = str(data[0].get("id") or "")
    if not server_alias:
        raise HarnessError(f"{url} returned a model entry with no `id`")

    registry_path = Path(config.local_brain_repo) / "models.yaml"
    if not registry_path.exists():
        raise HarnessError(
            f"local_brain registry not found at {registry_path}. "
            f"Clone or symlink local_brain, then run its bin/install.sh."
        )
    try:
        import yaml  # local import so non-local hc invocations don't pay the cost
    except ImportError as exc:
        raise HarnessError(
            "pyyaml is required for `hc --local`; install it in the hero_code env"
        ) from exc
    try:
        registry = yaml.safe_load(registry_path.read_text()) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise HarnessError(f"cannot read {registry_path}: {exc}") from exc

    schema_version = registry.get("schema_version")
    if schema_version != 2:
        raise HarnessError(
            f"{registry_path}: unsupported schema_version {schema_version!r} "
            f"(expected 2)"
        )
    entries = registry.get("models") or []
    match = next(
        (e for e in entries if str(e.get("server_alias")) == server_alias),
        None,
    )
    if match is None:
        known = ", ".join(str(e.get("server_alias")) for e in entries) or "(none)"
        raise HarnessError(
            f"running model {server_alias!r} (per {url}) is not in {registry_path}. "
            f"Known: {known}. Promote it there first, or check that you're not "
            f"pointed at the dictation server."
        )
    opencode_model = match.get("opencode_model")
    if not opencode_model:
        raise HarnessError(
            f"{registry_path}: entry for {server_alias!r} is missing opencode_model"
        )
    harness_agent = match.get("harness_agent") or None
    return str(opencode_model), (str(harness_agent) if harness_agent else None)
