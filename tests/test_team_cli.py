from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path

from hero_code import cli
from hero_code.team_broker import TeamBroker


def test_team_cli_register_actor_create_and_status(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    workspace = tmp_path / "repo"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    monkeypatch.chdir(workspace)
    broker = TeamBroker()
    broker.start()
    thread = threading.Thread(target=broker.serve_forever, daemon=True)
    thread.start()
    try:
        assert cli.main(["team", "project", "register", "--dir", str(workspace)]) == 0
        capsys.readouterr()
        for name, harness in (("builder", "codex"), ("reviewer", "claude")):
            assert (
                cli.main(
                    [
                        "team",
                        "actor",
                        "register",
                        name,
                        "--harness",
                        harness,
                    ]
                )
                == 0
            )
            output = json.loads(capsys.readouterr().out)
            assert "token" not in output
            assert Path(output["credential_file"]).stat().st_mode & 0o777 == 0o600
        assert (
            cli.main(
                [
                    "team",
                    "create",
                    "--title",
                    "Build report",
                    "--producer",
                    "builder",
                    "--waiter",
                    "reviewer",
                    "--predicate-kind",
                    "digest_compare",
                    "--ref",
                    "report.json",
                ]
            )
            == 0
        )
        created = json.loads(capsys.readouterr().out)
        assert created["status"] == "active"
        assert cli.main(["team", "status"]) == 0
        status = json.loads(capsys.readouterr().out)
        assert status["cards"][0]["title"] == "Build report"
    finally:
        broker.close()
        thread.join(timeout=2)
