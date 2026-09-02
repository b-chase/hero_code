"""Unix-socket broker and client for the HC Team single-writer ledger."""

from __future__ import annotations

import json
import os
import selectors
import socket
import struct
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping

from .config import team_dbfile, team_dir, team_socket
from .team_client import (
    Consumption,
    ConsumptionResult,
    InboxItem,
    Snapshot,
)
from .team_store import (
    ActorCredential,
    ProjectIdentity,
    TeamError,
    TeamStore,
    resolve_project_identity,
)


PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 128 * 1024


def _credential_payload(value: ActorCredential) -> dict[str, str]:
    return {
        "actor_id": value.actor_id,
        "context_lineage_id": value.context_lineage_id,
        "credential_id": value.credential_id,
        "token": value.token,
        "project_id": value.project_id,
    }


def _event_payload(event) -> dict[str, Any]:
    value = asdict(event)
    return value


class TeamBroker:
    """The only production owner of a write-mode :class:`TeamStore`."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        socket_path: Path | None = None,
        uid: int | None = None,
    ):
        self.store = TeamStore(db_path or team_dbfile())
        self.socket_path = socket_path or team_socket()
        self.uid = os.getuid() if uid is None else uid
        self._socket: socket.socket | None = None
        self._stop = threading.Event()
        self._system_credentials: dict[str, ActorCredential] = {}

    def start(self) -> None:
        if self._stop.is_set():
            raise TeamError("BROKER_STOPPED", "closed broker instances cannot restart")
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.socket_path.parent, 0o700)
        if self.socket_path.exists():
            try:
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                probe.settimeout(0.1)
                probe.connect(str(self.socket_path))
            except OSError:
                self.socket_path.unlink(missing_ok=True)
            else:
                probe.close()
                raise TeamError("BROKER_ALREADY_RUNNING", str(self.socket_path))
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        server.listen(16)
        server.setblocking(False)
        self._socket = server

    def close(self) -> None:
        self._stop.set()
        if self._socket is not None:
            self._socket.close()
            self._socket = None
        self.socket_path.unlink(missing_ok=True)

    def poll(self, timeout: float = 0.0) -> bool:
        server = self._socket
        if server is None:
            raise TeamError("BROKER_NOT_STARTED", "call start() first")
        try:
            # DefaultSelector uses epoll/kqueue where available and therefore
            # does not inherit select(2)'s low FD_SETSIZE ceiling under a large
            # test suite or long-lived operator process.
            with selectors.DefaultSelector() as selector:
                selector.register(server, selectors.EVENT_READ)
                readable = selector.select(timeout)
        except (OSError, ValueError):
            if self._stop.is_set():
                return False
            raise
        if not readable:
            return False
        if self._stop.is_set():
            return False
        try:
            conn, _ = server.accept()
        except OSError:
            if self._stop.is_set():
                return False
            raise
        try:
            conn.settimeout(5.0)
            self._serve_connection(conn)
        finally:
            conn.close()
        return True

    def serve_forever(self, poll_interval: float = 0.05) -> None:
        if self._stop.is_set():
            return
        if self._socket is None:
            self.start()
        while not self._stop.is_set():
            self.poll(poll_interval)

    def _peer_uid(self, conn: socket.socket) -> int:
        if not hasattr(socket, "SO_PEERCRED"):
            return self.uid
        raw = conn.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        _pid, uid, _gid = struct.unpack("3i", raw)
        return uid

    def _serve_connection(self, conn: socket.socket) -> None:
        if self._peer_uid(conn) != self.uid:
            self._send_error(conn, None, "PEER_UID_MISMATCH", "peer uid refused")
            return
        data = bytearray()
        while b"\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_REQUEST_BYTES:
                self._send_error(
                    conn, None, "REQUEST_TOO_LARGE", f"limit is {MAX_REQUEST_BYTES}"
                )
                return
        try:
            request = json.loads(bytes(data).split(b"\n", 1)[0])
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
            if request.get("version") != PROTOCOL_VERSION:
                raise TeamError("PROTOCOL_MISMATCH", "unsupported protocol version")
            result = self.dispatch(request)
            response = {
                "ok": True,
                "request_id": request.get("request_id"),
                "result": result,
            }
        except TeamError as exc:
            response = {
                "ok": False,
                "request_id": request.get("request_id") if "request" in locals() else None,
                "error": {"code": exc.code, "message": exc.message},
            }
        except (ValueError, KeyError, TypeError) as exc:
            response = {
                "ok": False,
                "request_id": request.get("request_id") if "request" in locals() else None,
                "error": {"code": "INVALID_REQUEST", "message": str(exc)},
            }
        conn.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode())

    @staticmethod
    def _send_error(
        conn: socket.socket, request_id: str | None, code: str, message: str
    ) -> None:
        conn.sendall(
            (
                json.dumps(
                    {
                        "ok": False,
                        "request_id": request_id,
                        "error": {"code": code, "message": message},
                    },
                    separators=(",", ":"),
                )
                + "\n"
            ).encode()
        )

    def _auth(self, request: Mapping[str, Any]) -> tuple[str, str, str]:
        auth = request.get("auth")
        if not isinstance(auth, Mapping):
            raise TeamError("AUTH_FAILED", "auth object is required")
        project_id = str(request.get("project_id", ""))
        actor_id = str(auth.get("actor_id", ""))
        token = str(auth.get("token", ""))
        self.store.authenticate(actor_id, token, project_id=project_id)
        return actor_id, token, project_id

    def dispatch(self, request: Mapping[str, Any]) -> Any:
        op = str(request.get("op", ""))
        args = request.get("args") or {}
        if not isinstance(args, Mapping):
            raise TeamError("INVALID_REQUEST", "args must be an object")
        if op == "bootstrap_operator":
            project = resolve_project_identity(
                Path(str(args["directory"])),
                explicit_project_id=args.get("explicit_project_id"),
            )
            self.store.register_project(project)
            credential = self.store.issue_actor(
                project_id=project.project_id,
                agent_name=str(args.get("name") or f"operator-{self.uid}"),
                harness="cli",
                actor_class="operator",
                role="operator",
            )
            return {
                "project": asdict(project),
                "credential": _credential_payload(credential),
            }
        actor_id, token, project_id = self._auth(request)
        if op == "ping":
            actor, membership = self.store.authenticate(
                actor_id, token, project_id=project_id
            )
            return {
                "project_id": project_id,
                "actor_id": actor_id,
                "context_lineage_id": actor["context_lineage_id"],
                "role": membership["role"],
            }
        if op == "register_actor":
            caller, membership = self.store.authenticate(
                actor_id, token, project_id=project_id
            )
            if caller["class"] != "operator" and membership["role"] != "operator":
                raise TeamError("AUTHORITY_VIOLATION", "operator membership required")
            credential = self.store.issue_actor(project_id=project_id, **dict(args))
            return _credential_payload(credential)
        if op == "actor_lookup":
            actor = self.store.actor_for_name(project_id, str(args["name"]))
            return {
                "actor_id": actor["id"],
                "agent_name": actor["agent_name"],
                "harness": actor["harness"],
                "context_lineage_id": actor["context_lineage_id"],
                "deployment_fingerprint": actor["deployment_fingerprint"],
                "role": actor["role"],
            }
        if op == "revoke_actor":
            caller, membership = self.store.authenticate(
                actor_id, token, project_id=project_id
            )
            if caller["class"] != "operator" and membership["role"] != "operator":
                raise TeamError("AUTHORITY_VIOLATION", "operator membership required")
            self.store.revoke_actor(str(args["actor_id"]))
            return {"revoked": True}
        if op == "create_work":
            value = self.store.create_work(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return {**value, "event": _event_payload(value["event"])}
        if op == "pin_artifact":
            value = self.store.pin_artifact(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return {**value, "event": _event_payload(value["event"])}
        if op == "verify_artifact":
            value = self.store.verify_artifact(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return {**value, "event": _event_payload(value["event"])}
        if op == "consume":
            value = self.store.consume_notification(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return {**value, "event": _event_payload(value["event"])}
        if op == "inbox":
            return self.store.inbox(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
        if op == "status":
            return self.store.project_status(project_id)
        if op == "snapshot":
            return self.store.project_summary(project_id)
        if op == "declare":
            event = self.store.declare_state(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return _event_payload(event)
        if op == "reopen":
            event = self.store.reopen_work(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return _event_payload(event)
        if op == "cancel":
            event = self.store.cancel_work(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return _event_payload(event)
        if op == "claim_lease":
            value = self.store.claim_lease(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return {**value, "event": _event_payload(value["event"])}
        if op == "checkpoint":
            value = self.store.create_checkpoint(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return {**value, "event": _event_payload(value["event"])}
        if op == "verify_ledger":
            return self.store.verify_hash_chains()
        if op == "rebuild":
            caller, membership = self.store.authenticate(
                actor_id, token, project_id=project_id
            )
            if caller["class"] != "operator" and membership["role"] != "operator":
                raise TeamError("AUTHORITY_VIOLATION", "operator required")
            return self.store.rebuild_derived()
        if op == "notification_attempt":
            event = self.store.record_notification_attempt(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return _event_payload(event)
        if op == "notification_transition":
            event = self.store.transition_notification(
                actor_id=actor_id, token=token, project_id=project_id, **dict(args)
            )
            return _event_payload(event)
        if op == "list_consumptions":
            lineage = self.store.authenticate(
                actor_id, token, project_id=project_id
            )[0]["context_lineage_id"]
            with self.store._connect(readonly=True) as conn:
                rows = conn.execute(
                    """SELECT * FROM consumptions WHERE project_id=?
                       AND consumer_lineage_id=? ORDER BY consumed_at""",
                    (project_id, lineage),
                ).fetchall()
            return [dict(row) for row in rows]
        raise TeamError("UNKNOWN_OPERATION", op)

    def system_credential(self, project_id: str) -> ActorCredential:
        value = self._system_credentials.get(project_id)
        if value is not None:
            try:
                self.store.authenticate(value.actor_id, value.token, project_id=project_id)
                return value
            except TeamError:
                pass
        value = self.store.issue_actor(
            project_id=project_id,
            agent_name="hcd-broker",
            harness="hcd",
            actor_class="broker",
            role="operator",
            ttl_ms=24 * 60 * 60 * 1000,
        )
        self._system_credentials[project_id] = value
        return value


class BrokerClient:
    """Bounded request client; mutations fail loudly when hcd is unavailable."""

    def __init__(
        self,
        *,
        socket_path: Path | None = None,
        credential: Mapping[str, str] | None = None,
        timeout: float = 5.0,
    ):
        self.socket_path = socket_path or team_socket()
        self.credential = dict(credential or {})
        self.timeout = timeout

    def request(
        self,
        op: str,
        *,
        args: Mapping[str, Any] | None = None,
        project_id: str | None = None,
        authenticated: bool = True,
    ) -> Any:
        request: dict[str, Any] = {
            "version": PROTOCOL_VERSION,
            "request_id": str(uuid.uuid4()),
            "op": op,
            "args": dict(args or {}),
        }
        if authenticated:
            pid = project_id or self.credential.get("project_id", "")
            request["project_id"] = pid
            request["auth"] = {
                "actor_id": self.credential.get("actor_id", ""),
                "token": self.credential.get("token", ""),
            }
        payload = (json.dumps(request, separators=(",", ":")) + "\n").encode()
        if len(payload) > MAX_REQUEST_BYTES:
            raise TeamError("REQUEST_TOO_LARGE", str(len(payload)))
        try:
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(self.timeout)
            conn.connect(str(self.socket_path))
            conn.sendall(payload)
            data = bytearray()
            while b"\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_REQUEST_BYTES:
                    raise TeamError("RESPONSE_TOO_LARGE", str(len(data)))
        except OSError as exc:
            raise TeamError(
                "BROKER_UNAVAILABLE",
                f"hcd team broker at {self.socket_path} is unavailable: {exc}",
            ) from exc
        finally:
            if "conn" in locals():
                conn.close()
        try:
            response = json.loads(bytes(data).split(b"\n", 1)[0])
        except (json.JSONDecodeError, IndexError) as exc:
            raise TeamError("BROKER_PROTOCOL_ERROR", "invalid response") from exc
        if not response.get("ok"):
            error = response.get("error") or {}
            raise TeamError(str(error.get("code", "BROKER_ERROR")), str(error.get("message", "")))
        return response["result"]

    @classmethod
    def from_credential_file(cls, path: Path, *, socket_path: Path | None = None):
        try:
            credential = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise TeamError("CREDENTIAL_UNAVAILABLE", str(path)) from exc
        return cls(socket_path=socket_path, credential=credential)

    def inbox(self, project_id: str, lineage_id: str, *, include_resolved: bool = False):
        if lineage_id != self.credential.get("context_lineage_id"):
            raise TeamError("NOT_MEMBER", "cannot read another lineage inbox")
        rows = self.request("inbox", project_id=project_id, args={"limit": 100})
        return [
            InboxItem(
                logical_id=row["logical_id"],
                kind="resolution",
                subject=row["title"],
                sender=row.get("producer_name", "producer"),
                delivery_mode=row["delivery_mode"],
                state=row["state"],
            )
            for row in rows
            if include_resolved or row["state"] not in {"consumed", "canceled"}
        ]

    def action(self, action: str, payload: dict) -> dict:
        project_id = self.credential.get("project_id", "")
        args = dict(payload)
        if "idempotency_key" not in args:
            args["idempotency_key"] = f"mcp:{action}:{uuid.uuid4()}"
        if action == "create":
            producer = self.request("actor_lookup", args={"name": args.pop("producer")})
            waiter = self.request("actor_lookup", args={"name": args.pop("waiter")})
            args["producer_actor_id"] = producer["actor_id"]
            args["waiter_actor_id"] = waiter["actor_id"]
            op = "create_work"
        else:
            op = {
                "pin": "pin_artifact",
                "verify": "verify_artifact",
                "consume": "consume",
                "reopen": "reopen",
                "cancel": "cancel",
                "checkpoint": "checkpoint",
            }.get(action)
            if op is None:
                raise TeamError("UNKNOWN_OPERATION", action)
        return self.request(op, project_id=project_id, args=args)

    def snapshot(self, project_id: str) -> Snapshot:
        value = self.request("snapshot", project_id=project_id)
        return Snapshot(
            project_id=project_id,
            unread_notifications=value["unread_notifications"],
            open_card_count=value["open_cards"],
            open_edge_count=value["open_edges"],
            held_lease_count=value["held_leases"],
        )

    def list_consumptions(self, project_id: str, consumer_lineage_id: str):
        if consumer_lineage_id != self.credential.get("context_lineage_id"):
            raise TeamError("NOT_MEMBER", "cannot read another lineage consumption")
        rows = self.request("list_consumptions", project_id=project_id)
        return [
            Consumption(
                project_id=project_id,
                logical_key=row["logical_key"],
                consumer_lineage_id=row["consumer_lineage_id"],
                idempotency_key=row["idempotency_key"],
            )
            for row in rows
        ]

    def insert_consumption(
        self,
        project_id: str,
        logical_key: str,
        consumer_lineage_id: str,
        idempotency_key: str,
        consumed_at: float,
    ) -> ConsumptionResult:
        del consumed_at
        try:
            self.request(
                "consume",
                project_id=project_id,
                args={"logical_id": logical_key, "idempotency_key": idempotency_key},
            )
            return ConsumptionResult(consumed=True)
        except TeamError as exc:
            if exc.code == "IDEMPOTENCY_CONFLICT":
                return ConsumptionResult(False, True, "idempotency_conflict")
            raise

    def set_declaration(
        self,
        project_id: str,
        actor_lineage_id: str,
        declared_state: str,
        observed_ts: float,
    ) -> None:
        del observed_ts
        if actor_lineage_id != self.credential.get("context_lineage_id"):
            raise TeamError("NOT_MEMBER", "cannot declare for another lineage")
        self.request(
            "declare",
            project_id=project_id,
            args={
                "declared_state": declared_state,
                "idempotency_key": f"declaration:{uuid.uuid4()}",
            },
        )

    def record_attempt(
        self, project_id: str, notification_id: str, attempt_no: int, outcome: str
    ) -> None:
        self.request(
            "notification_attempt",
            project_id=project_id,
            args={
                "notification_id": notification_id,
                "idempotency_key": f"notification-attempt:{notification_id}:{attempt_no}:{outcome}",
                "outcome": outcome,
                "evidence": {},
            },
        )

    def transition_notification(
        self,
        project_id: str,
        notification_id: str,
        from_state: str,
        to_state: str,
    ) -> None:
        del from_state
        self.request(
            "notification_transition",
            project_id=project_id,
            args={
                "notification_id": notification_id,
                "state": to_state,
                "idempotency_key": f"notification-transition:{notification_id}:{to_state}",
            },
        )


def write_credential_file(path: Path, credential: Mapping[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(dict(credential), separators=(",", ":")))
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def bootstrap_operator(
    directory: Path,
    *,
    socket_path: Path | None = None,
    credential_path: Path | None = None,
    explicit_project_id: str | None = None,
) -> BrokerClient:
    resolved_directory = directory.expanduser().resolve()
    try:
        identity = resolve_project_identity(
            resolved_directory, explicit_project_id=explicit_project_id
        )
    except TeamError as exc:
        if exc.code != "PROJECT_ID_REQUIRED" or explicit_project_id is not None:
            raise
        # An explicit first registration leaves a protected local binding in
        # the operator credential. Reuse it on later commands without making
        # the operator repeat the UUID.
        for candidate in team_dir().glob("operator-*.json"):
            try:
                saved = json.loads(candidate.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if saved.get("root_dir") != str(resolved_directory):
                continue
            client = BrokerClient(socket_path=socket_path, credential=saved)
            client.request("ping")
            return client
        raise
    path = credential_path or (team_dir() / f"operator-{identity.project_id}.json")
    if path.exists():
        client = BrokerClient.from_credential_file(path, socket_path=socket_path)
        try:
            client.request("ping")
            return client
        except TeamError:
            pass
    client = BrokerClient(socket_path=socket_path)
    value = client.request(
        "bootstrap_operator",
        authenticated=False,
        args={
            "directory": identity.root_dir,
            "explicit_project_id": explicit_project_id,
        },
    )
    credential = value["credential"] | {"root_dir": identity.root_dir}
    write_credential_file(path, credential)
    return BrokerClient(socket_path=socket_path, credential=credential)
