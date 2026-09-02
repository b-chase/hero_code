from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .config import Config
from .harness import HarnessError, ensure_crush_local_brain_provider


@dataclass(frozen=True)
class LocalBrainRuntime:
    schema_version: int
    base_url: str
    server_alias: str
    opencode_model: str
    pi_model: str
    runtime_backend: str
    context_window: int
    reasoning_capability: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SyncResult:
    harness: str
    path: Path
    changed: bool
    detail: str


def runtime_path() -> Path:
    state_root = os.environ.get("XDG_STATE_HOME")
    root = Path(state_root).expanduser() if state_root else Path("~/.local/state").expanduser()
    return root / "local_brain" / "runtime.json"


def load_runtime(path: Path | None = None) -> LocalBrainRuntime:
    source = (path or runtime_path()).expanduser()
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HarnessError(
            f"local_brain runtime metadata not found at {source}; "
            "run `local_brain_info --publish` after starting local_brain"
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(f"cannot read local_brain runtime metadata {source}: {exc}") from exc
    if not isinstance(payload, dict):
        raise HarnessError(f"local_brain runtime metadata {source} must be a JSON object")

    required_strings = (
        "base_url",
        "server_alias",
        "opencode_model",
        "pi_model",
        "runtime_backend",
    )
    for key in required_strings:
        if not isinstance(payload.get(key), str) or not payload[key].strip():
            raise HarnessError(f"local_brain runtime metadata {source} has invalid {key}")
    if payload.get("schema_version") != 1:
        raise HarnessError(
            f"local_brain runtime metadata {source} uses unsupported schema_version "
            f"{payload.get('schema_version')!r} (expected 1)"
        )
    context_window = payload.get("context_window")
    if not isinstance(context_window, int) or isinstance(context_window, bool) or context_window <= 0:
        raise HarnessError(f"local_brain runtime metadata {source} has invalid context_window")
    reasoning = payload.get("reasoning_capability")
    if not isinstance(reasoning, bool):
        raise HarnessError(
            f"local_brain runtime metadata {source} has invalid reasoning_capability"
        )
    base_url = payload["base_url"].rstrip("/")
    if not base_url.startswith(("http://", "https://")) or not base_url.endswith("/v1"):
        raise HarnessError(
            f"local_brain runtime metadata {source} base_url must be an HTTP(S) /v1 endpoint"
        )
    parsed_url = urlsplit(base_url)
    host = parsed_url.hostname or ""
    try:
        is_loopback = host.lower() == "localhost" or ip_address(host).is_loopback
    except ValueError:
        is_loopback = False
    if parsed_url.username or parsed_url.password or not is_loopback:
        raise HarnessError(
            f"local_brain runtime metadata {source} base_url must use a loopback host"
        )
    return LocalBrainRuntime(
        schema_version=1,
        base_url=base_url,
        server_alias=payload["server_alias"].strip(),
        opencode_model=payload["opencode_model"].strip(),
        pi_model=payload["pi_model"].strip(),
        runtime_backend=payload["runtime_backend"].strip(),
        context_window=context_window,
        reasoning_capability=reasoning,
    )


def sync_harnesses(config: Config, runtime: LocalBrainRuntime) -> list[SyncResult]:
    """Make the published local_brain model selectable in every supported harness."""
    results = [_check_opencode(config, runtime)]
    results.append(_sync_crush(config, runtime))
    results.append(
        _sync_pi_style(
            "prime-agent",
            _agent_dir("PRIME_AGENT_CODING_AGENT_DIR", "~/.prime/agent"),
            runtime,
            runtime.server_alias,
        )
    )
    results.append(
        _sync_pi_style(
            "pi",
            _agent_dir("PI_CODING_AGENT_DIR", "~/.pi/agent"),
            runtime,
            runtime.pi_model,
        )
    )
    results.append(_sync_hermes(runtime))
    return results


def _agent_dir(env_name: str, default: str) -> Path:
    return Path(os.environ.get(env_name, default)).expanduser()


def _check_opencode(config: Config, runtime: LocalBrainRuntime) -> SyncResult:
    path = Path(config.local_opencode_config).expanduser()
    payload = _read_json_object(path)
    if "/" not in runtime.opencode_model:
        raise HarnessError(
            "local_brain runtime opencode_model must use provider/model form"
        )
    provider_name, model_name = runtime.opencode_model.split("/", 1)
    providers = payload.get("provider")
    provider = providers.get(provider_name) if isinstance(providers, dict) else None
    models = provider.get("models") if isinstance(provider, dict) else None
    if not isinstance(models, dict) or model_name not in models:
        raise HarnessError(
            f"OpenCode model {runtime.opencode_model!r} is missing from {path}; "
            "refresh local_brain's registry-owned OpenCode catalog"
        )
    return SyncResult("opencode", path, False, runtime.opencode_model)


def _sync_crush(config: Config, runtime: LocalBrainRuntime) -> SyncResult:
    path = ensure_crush_local_brain_provider(config)
    payload = _read_json_object(path)
    providers = payload.get("providers")
    if not isinstance(providers, dict):
        raise HarnessError(f"{path}: providers must be a JSON object")
    if runtime.runtime_backend == "llama_cpp":
        desired = {
            "name": "local_brain",
            "base_url": runtime.base_url.removesuffix("/v1"),
            "type": "llamacpp",
            "discover_models": True,
        }
    else:
        desired = {
            "name": "local_brain",
            "base_url": runtime.base_url,
            "type": "openai-compat",
            "api_key": "local",
            "discover_models": True,
        }
    changed = providers.get("local_brain") != desired
    if changed:
        providers["local_brain"] = desired
        _write_json(path, payload)
    return SyncResult("crush", path, changed, "live /v1/models discovery")


def _sync_pi_style(
    harness: str,
    agent_dir: Path,
    runtime: LocalBrainRuntime,
    model_id: str,
) -> SyncResult:
    path = agent_dir / "models.json"
    payload = _read_json_object(path, missing_ok=True)
    providers = payload.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise HarnessError(f"{path}: providers must be a JSON object")
    desired = {
        "baseUrl": runtime.base_url,
        "api": "openai-completions",
        "apiKey": "local",
        "compat": {
            "supportsDeveloperRole": False,
            "supportsReasoningEffort": False,
        },
        "models": [
            {
                "id": model_id,
                "name": f"Local Brain — {runtime.server_alias}",
                "reasoning": runtime.reasoning_capability,
                "contextWindow": runtime.context_window,
                "maxTokens": min(32768, runtime.context_window),
            }
        ],
    }
    changed = providers.get("local_brain") != desired
    if changed:
        providers["local_brain"] = desired
        _write_json(path, payload)
    return SyncResult(harness, path, changed, f"local_brain/{model_id}")


def _sync_hermes(runtime: LocalBrainRuntime) -> SyncResult:
    hermes_home = Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
    path = hermes_home / "config.yaml"
    payload = _read_yaml_object(path, missing_ok=True)
    providers = payload.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise HarnessError(f"{path}: providers must be a YAML mapping")
    desired = {
        "name": "Local Brain",
        "api": runtime.base_url,
        "transport": "openai_chat",
        "models": {
            runtime.server_alias: {
                "context_length": runtime.context_window,
                "reasoning": runtime.reasoning_capability,
            }
        },
        "discover_models": True,
    }
    changed = providers.get("local_brain") != desired
    if changed:
        providers["local_brain"] = desired
        _write_yaml(path, payload)
    return SyncResult("hermes", path, changed, f"local_brain:{runtime.server_alias}")


def _read_json_object(path: Path, *, missing_ok: bool = False) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise HarnessError(f"required harness config not found: {path}") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(f"cannot read harness config {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise HarnessError(f"harness config {path} must contain a JSON object")
    return payload


def _read_yaml_object(path: Path, *, missing_ok: bool = False) -> dict[str, Any]:
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise HarnessError(f"required harness config not found: {path}") from None
    except (OSError, yaml.YAMLError) as exc:
        raise HarnessError(f"cannot read harness config {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise HarnessError(f"harness config {path} must contain a YAML mapping")
    return payload


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write(path, json.dumps(payload, indent=2) + "\n")


def _write_yaml(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write(path, yaml.safe_dump(payload, sort_keys=False))


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(path)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise HarnessError(f"cannot write harness config {path}: {exc}") from exc
