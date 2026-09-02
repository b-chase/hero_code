from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from hero_code.config import Config
from hero_code.harness import HarnessError
from hero_code.local_sync import load_runtime, sync_harnesses


def test_load_runtime_rejects_non_loopback_endpoint(tmp_path: Path) -> None:
    runtime_path = tmp_path / "runtime.json"
    runtime_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "base_url": "https://models.example.com/v1",
                "server_alias": "example",
                "opencode_model": "llamacpp/example",
                "pi_model": "example",
                "runtime_backend": "openai",
                "context_window": 8192,
                "reasoning_capability": False,
            }
        )
    )

    with pytest.raises(HarnessError, match="loopback"):
        load_runtime(runtime_path)


def test_sync_harnesses_publishes_one_live_model_without_losing_user_config(
    monkeypatch, tmp_path: Path
) -> None:
    runtime_path = tmp_path / "state" / "local_brain" / "runtime.json"
    runtime_path.parent.mkdir(parents=True)
    runtime_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "base_url": "http://127.0.0.1:8012/v1",
                "server_alias": "muse-glimmer-30b",
                "opencode_model": "llamacpp/muse-glimmer-30b",
                "pi_model": "muse-glimmer-30b",
                "runtime_backend": "llama_cpp",
                "context_window": 131072,
                "reasoning_capability": True,
            }
        )
    )
    opencode = tmp_path / "opencode.json"
    opencode.write_text(
        json.dumps(
            {
                "provider": {
                    "llamacpp": {"models": {"muse-glimmer-30b": {"name": "Muse"}}}
                },
                "untouched": True,
            }
        )
    )
    prime_dir = tmp_path / "prime"
    pi_dir = tmp_path / "pi"
    hermes_home = tmp_path / "hermes"
    prime_dir.mkdir()
    (prime_dir / "models.json").write_text(
        json.dumps({"providers": {"hosted": {"models": []}}, "untouched": True})
    )
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text("model:\n  provider: openrouter\n")
    monkeypatch.setenv("PRIME_AGENT_CODING_AGENT_DIR", str(prime_dir))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_dir))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CRUSH_GLOBAL_CONFIG", str(tmp_path / "crush"))

    runtime = load_runtime(runtime_path)
    results = sync_harnesses(
        Config(
            local_opencode_config=str(opencode),
            local_base_url="http://127.0.0.1:8012/v1",
        ),
        runtime,
    )

    assert [item.harness for item in results] == [
        "opencode",
        "crush",
        "prime-agent",
        "pi",
        "hermes",
    ]
    prime = json.loads((prime_dir / "models.json").read_text())
    pi = json.loads((pi_dir / "models.json").read_text())
    hermes = yaml.safe_load((hermes_home / "config.yaml").read_text())
    crush = json.loads((tmp_path / "crush" / "crush.json").read_text())
    assert prime["untouched"] is True
    assert "hosted" in prime["providers"]
    assert prime["providers"]["local_brain"]["models"][0]["id"] == "muse-glimmer-30b"
    assert pi["providers"]["local_brain"]["models"][0]["contextWindow"] == 131072
    assert hermes["model"]["provider"] == "openrouter"
    assert hermes["providers"]["local_brain"]["discover_models"] is True
    assert crush["providers"]["local_brain"]["discover_models"] is True

    second = sync_harnesses(
        Config(
            local_opencode_config=str(opencode),
            local_base_url="http://127.0.0.1:8012/v1",
        ),
        runtime,
    )
    assert not any(item.changed for item in second)
