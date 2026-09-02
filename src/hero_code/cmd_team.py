"""CLI surface for the narrow HC Team pilot."""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from pathlib import Path

from . import daemon
from .config import team_session_credentials_dir, team_socket
from .team_broker import BrokerClient, bootstrap_operator, write_credential_file
from .team_store import TeamError
from .models import Session


def add_parser(subparsers) -> None:
    team = subparsers.add_parser("team", help="durable project coordination pilot")
    commands = team.add_subparsers(dest="team_cmd", required=True)

    project = commands.add_parser("project", help="register/inspect a project")
    project_commands = project.add_subparsers(dest="team_project_cmd", required=True)
    register = project_commands.add_parser("register")
    register.add_argument("--dir", type=Path, default=Path.cwd())
    register.add_argument("--project-id")

    commands.add_parser("status", help="show compact project state")
    commands.add_parser("inbox", help="show this actor's unresolved notifications")

    actor = commands.add_parser("actor", help="register a project actor")
    actor_commands = actor.add_subparsers(dest="team_actor_cmd", required=True)
    actor_register = actor_commands.add_parser("register")
    actor_register.add_argument("name")
    actor_register.add_argument("--harness", required=True)
    actor_register.add_argument(
        "--class", dest="actor_class", choices=("agent", "verifier"), default="agent"
    )
    actor_register.add_argument(
        "--role", choices=("member", "owner", "verifier"), default="member"
    )
    actor_register.add_argument("--provider", default="")
    actor_register.add_argument("--model", default="")
    actor_register.add_argument("--yolo", action="store_true")
    actor_register.add_argument("--credential-file", type=Path)

    create = commands.add_parser("create", help="create one card + waiting edge")
    create.add_argument("--title", required=True)
    create.add_argument("--producer", required=True)
    create.add_argument("--waiter", required=True)
    create.add_argument(
        "--predicate-kind", choices=("digest_compare", "commit_compare"), required=True
    )
    create.add_argument("--ref", required=True)
    create.add_argument("--risk", choices=("low", "medium", "high"), default="low")
    create.add_argument(
        "--evidence-scope", choices=("bounded", "corpus_wide"), default="bounded"
    )
    create.add_argument(
        "--boundary",
        choices=("startup", "interactive_hot_path", "background_job", "explicit_audit"),
        default="background_job",
    )
    create.add_argument(
        "--cost", choices=("latency_critical", "bounded", "long_running"), default="bounded"
    )
    create.add_argument(
        "--wake", choices=("passive", "active_eligible"), default="passive"
    )

    pin = commands.add_parser("pin", help="pin a machine-checkable artifact")
    pin.add_argument("card_id")
    pin.add_argument("--kind", choices=("file_digest", "git_commit"), required=True)
    pin.add_argument("--ref", required=True)
    pin.add_argument("--digest", required=True)

    verify = commands.add_parser("verify", help="verify a pinned artifact in hcd")
    verify.add_argument("artifact_pin_id")

    consume = commands.add_parser("consume", help="consume one logical notification")
    consume.add_argument("logical_id")

    reopen = commands.add_parser("reopen", help="reopen verified/closed work")
    reopen.add_argument("card_id")
    cancel = commands.add_parser("cancel", help="cancel active work")
    cancel.add_argument("card_id")

    lease = commands.add_parser("lease", help="claim a schema-only writer lease")
    lease.add_argument("resource_identity")
    lease.add_argument("--ttl-ms", type=int, default=60_000)

    commands.add_parser("checkpoint", help="append a cheap typed checkpoint")
    commands.add_parser("verify-ledger", help="verify both hash chains")
    commands.add_parser("rebuild", help="rebuild and byte-compare projections")
    team.set_defaults(handler=cmd_team)


def _ensure_broker() -> None:
    if team_socket().exists():
        return
    pid = daemon.ensure_running()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if team_socket().exists():
            return
        time.sleep(0.05)
    if pid is not None:
        raise TeamError(
            "BROKER_UNAVAILABLE",
            "hcd is running without the HC Team socket; restart it with "
            "`hc daemon stop` then `hc daemon start`",
        )


def _operator(
    directory: Path | None = None,
    project_id: str | None = None,
    *,
    ensure: bool = True,
) -> BrokerClient:
    if ensure:
        _ensure_broker()
    elif not team_socket().exists():
        raise TeamError("BROKER_UNAVAILABLE", "HC Team socket is not available")
    return bootstrap_operator(
        directory or Path.cwd(), explicit_project_id=project_id
    )


def _idempotency(prefix: str) -> str:
    return f"cli:{prefix}:{uuid.uuid4()}"


def session_credential_path(session: Session) -> Path:
    return team_session_credentials_dir() / f"hc-{session.number}.json"


def provision_session(session: Session) -> dict[str, str]:
    """Issue a fresh actor credential and return non-secret launch env values."""
    operator = _operator(Path(session.directory), ensure=False)
    path = session_credential_path(session)
    if path.exists():
        try:
            stale = json.loads(path.read_text())
            operator.request("revoke_actor", args={"actor_id": stale["actor_id"]})
        except (OSError, json.JSONDecodeError, KeyError, TeamError):
            pass
    parent_actor_id = None
    parent_file = Path(os.environ["HC_TEAM_CREDENTIAL_FILE"]) if os.environ.get("HC_TEAM_CREDENTIAL_FILE") else None
    if parent_file:
        try:
            parent_actor_id = json.loads(parent_file.read_text()).get("actor_id")
        except (OSError, json.JSONDecodeError):
            parent_actor_id = None
    value = operator.request(
        "register_actor",
        args={
            "agent_name": session.name,
            "harness": session.harness,
            "actor_class": "agent",
            "role": "member",
            "provider": session.provider or "",
            "model": session.model or session.local_model or "",
            "yolo": session.yolo,
            "parent_actor_id": parent_actor_id,
        },
    )
    write_credential_file(path, value)
    return {
        "HC_TEAM_PROJECT_ID": value["project_id"],
        "HC_TEAM_CONTEXT_LINEAGE_ID": value["context_lineage_id"],
        "HC_AGENT_CONTEXT_LINEAGE_ID": value["context_lineage_id"],
        "HC_TEAM_CREDENTIAL_FILE": str(path),
    }


def retire_session(session: Session) -> None:
    path = session_credential_path(session)
    if not path.exists():
        return
    try:
        value = json.loads(path.read_text())
        operator = _operator(Path(session.directory), ensure=False)
        operator.request("revoke_actor", args={"actor_id": value["actor_id"]})
    except (OSError, json.JSONDecodeError, KeyError, TeamError):
        pass
    path.unlink(missing_ok=True)


def _print(value) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def cmd_team(args: argparse.Namespace, _store) -> int:
    if args.team_cmd == "project":
        client = _operator(args.dir, args.project_id)
        _print(client.request("ping"))
        return 0
    client = _operator()
    if args.team_cmd == "status":
        _print(client.request("status"))
    elif args.team_cmd == "inbox":
        _print(client.request("inbox", args={"limit": 100}))
    elif args.team_cmd == "actor":
        value = client.request(
            "register_actor",
            args={
                "agent_name": args.name,
                "harness": args.harness,
                "actor_class": args.actor_class,
                "role": args.role,
                "provider": args.provider,
                "model": args.model,
                "yolo": args.yolo,
            },
        )
        path = args.credential_file or (
            team_session_credentials_dir() / f"{value['actor_id']}.json"
        )
        write_credential_file(path, value)
        _print(
            {
                "actor_id": value["actor_id"],
                "context_lineage_id": value["context_lineage_id"],
                "credential_file": str(path),
            }
        )
    elif args.team_cmd == "create":
        producer_actor = client.request("actor_lookup", args={"name": args.producer})
        waiter_actor = client.request("actor_lookup", args={"name": args.waiter})
        _print(
            client.request(
                "create_work",
                args={
                    "idempotency_key": _idempotency("create"),
                    "title": args.title,
                    "producer_actor_id": producer_actor["actor_id"],
                    "waiter_actor_id": waiter_actor["actor_id"],
                    "predicate_kind": args.predicate_kind,
                    "predicate_ref": args.ref,
                    "risk_class": args.risk,
                    "evidence_scope": args.evidence_scope,
                    "execution_boundary": args.boundary,
                    "cost_class": args.cost,
                    "wake_policy": args.wake,
                },
            )
        )
    elif args.team_cmd == "pin":
        _print(
            client.request(
                "pin_artifact",
                args={
                    "card_id": args.card_id,
                    "idempotency_key": _idempotency("pin"),
                    "kind": args.kind,
                    "ref": args.ref,
                    "digest": args.digest,
                },
            )
        )
    elif args.team_cmd == "verify":
        _print(
            client.request(
                "verify_artifact",
                args={
                    "artifact_pin_id": args.artifact_pin_id,
                    "idempotency_key": _idempotency("verify"),
                },
            )
        )
    elif args.team_cmd == "consume":
        _print(
            client.request(
                "consume",
                args={
                    "logical_id": args.logical_id,
                    "idempotency_key": _idempotency("consume"),
                },
            )
        )
    elif args.team_cmd in {"reopen", "cancel"}:
        _print(
            client.request(
                args.team_cmd,
                args={
                    "card_id": args.card_id,
                    "idempotency_key": _idempotency(args.team_cmd),
                },
            )
        )
    elif args.team_cmd == "lease":
        _print(
            client.request(
                "claim_lease",
                args={
                    "resource_identity": args.resource_identity,
                    "ttl_ms": args.ttl_ms,
                    "idempotency_key": _idempotency("lease"),
                },
            )
        )
    elif args.team_cmd == "checkpoint":
        _print(
            client.request(
                "checkpoint", args={"idempotency_key": _idempotency("checkpoint")}
            )
        )
    elif args.team_cmd == "verify-ledger":
        _print(client.request("verify_ledger"))
    elif args.team_cmd == "rebuild":
        _print(client.request("rebuild"))
    else:  # pragma: no cover - argparse enforces the set
        raise TeamError("UNKNOWN_OPERATION", args.team_cmd)
    return 0
