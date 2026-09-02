"""Durable event ledger and typed state for the HC Team pilot.

All mutations pass through :class:`TeamStore.append_event`.  The canonical
``events`` table is append-only; the remaining tables are deterministic
projections which can be deleted and rebuilt from that ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


HC_TEAM_NS = uuid.UUID("9f2a3c4d-5b6e-7f80-91a2-b3c4d5e6f708")
GLOBAL_GENESIS = ""
MAX_PAYLOAD_BYTES = 64 * 1024
_HASH_REPR_VERSION = 1


class TeamError(RuntimeError):
    """A stable, machine-readable HC Team failure."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ProjectIdentity:
    project_id: str
    root_dir: str
    common_dir: str
    name: str


@dataclass(frozen=True)
class ActorCredential:
    actor_id: str
    context_lineage_id: str
    credential_id: str
    token: str
    project_id: str


@dataclass(frozen=True)
class Event:
    seq: int
    project_seq: int
    project_id: str
    idempotency_key: str
    broker_ts: int
    actor_id: str
    context_lineage_id: str
    kind: str
    kind_version: int
    subject: str
    causal_event_seq: int | None
    payload: dict[str, Any]
    prior_global_hash: str
    prior_project_hash: str
    event_hash: str


def _reject_floats(value: Any) -> None:
    if isinstance(value, float):
        raise TeamError(
            "PAYLOAD_NON_INTEGRAL_NUMBER",
            "floating-point JSON values are not allowed in the pilot ledger",
        )
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TeamError("INVALID_PAYLOAD", "JSON object keys must be strings")
            _reject_floats(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_floats(item)
    elif not isinstance(value, (str, int, bool, type(None))):
        raise TeamError(
            "INVALID_PAYLOAD", f"unsupported JSON value {type(value).__name__}"
        )


def canonical_json(value: Any) -> str:
    """Return the one byte representation used for hashes and snapshots."""
    _reject_floats(value)
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def sha256_hex(value: str | bytes) -> str:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(raw).hexdigest()


GLOBAL_GENESIS = sha256_hex(canonical_json(["hc-team-global-genesis-v1"]))


def project_genesis(project_id: str) -> str:
    return sha256_hex(canonical_json(["hc-team-project-genesis-v1", project_id]))


def lineage_id(project_id: str, actor_type: str, name: str) -> str:
    normalized = " ".join(name.strip().casefold().split())
    if not normalized:
        raise TeamError("INVALID_ACTOR", "actor name cannot be blank")
    return str(
        uuid.uuid5(
            HC_TEAM_NS,
            canonical_json(["lineage", project_id, actor_type, normalized]),
        )
    )


def deployment_fingerprint(
    *,
    harness: str,
    provider: str = "",
    model: str = "",
    yolo: bool = False,
    integration_version: str = "hc-team-v1",
) -> str:
    return sha256_hex(
        canonical_json([harness, provider, model, yolo, integration_version])
    )


def resolve_project_identity(
    directory: Path, *, explicit_project_id: str | None = None
) -> ProjectIdentity:
    root = directory.expanduser().resolve()
    git = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-common-dir",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if git.returncode == 0:
        values = [line.strip() for line in git.stdout.splitlines() if line.strip()]
        if len(values) != 2:
            raise TeamError("PROJECT_DISCOVERY_FAILED", "git returned an invalid root")
        worktree_root = Path(values[0]).resolve()
        common_dir = Path(values[1]).resolve()
        project_id = str(uuid.uuid5(HC_TEAM_NS, str(common_dir)))
        return ProjectIdentity(
            project_id=project_id,
            root_dir=str(worktree_root),
            common_dir=str(common_dir),
            name=worktree_root.name,
        )
    if explicit_project_id is None:
        raise TeamError(
            "PROJECT_ID_REQUIRED",
            "non-Git workspaces require --project-id with a UUID",
        )
    try:
        project_id = str(uuid.UUID(explicit_project_id))
    except ValueError as exc:
        raise TeamError("PROJECT_ID_NOT_UUID", "--project-id must be a UUID") from exc
    return ProjectIdentity(project_id, str(root), str(root), root.name)


_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  root_dir TEXT NOT NULL,
  common_dir TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('active','archived'))
);

CREATE TABLE IF NOT EXISTS actor_instances (
  id TEXT PRIMARY KEY,
  agent_name TEXT NOT NULL,
  harness TEXT NOT NULL,
  context_lineage_id TEXT NOT NULL,
  deployment_fingerprint TEXT NOT NULL CHECK(length(deployment_fingerprint)=64),
  class TEXT NOT NULL CHECK(class IN ('agent','operator','broker','verifier')),
  parent_actor_id TEXT REFERENCES actor_instances(id),
  created_at INTEGER NOT NULL,
  revoked_at INTEGER
);
CREATE INDEX IF NOT EXISTS actor_lineage_idx
  ON actor_instances(context_lineage_id, created_at);

CREATE TABLE IF NOT EXISTS actor_credentials (
  credential_id TEXT PRIMARY KEY,
  actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash)=64),
  issued_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  revoked_at INTEGER
);

CREATE TABLE IF NOT EXISTS project_memberships (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  context_lineage_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('member','owner','verifier','operator')),
  state TEXT NOT NULL CHECK(state IN ('active','suspended','removed')),
  granted_at INTEGER NOT NULL,
  revoked_at INTEGER,
  UNIQUE(project_id, context_lineage_id)
);
CREATE INDEX IF NOT EXISTS membership_lineage_idx
  ON project_memberships(project_id, context_lineage_id, state);

CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY,
  project_seq INTEGER NOT NULL,
  project_id TEXT NOT NULL REFERENCES projects(id),
  idempotency_key TEXT NOT NULL,
  broker_ts INTEGER NOT NULL,
  actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  context_lineage_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  kind_version INTEGER NOT NULL CHECK(kind_version > 0),
  subject TEXT NOT NULL,
  causal_event_seq INTEGER REFERENCES events(seq),
  payload_json TEXT NOT NULL,
  prior_global_hash TEXT NOT NULL CHECK(length(prior_global_hash)=64),
  prior_project_hash TEXT NOT NULL CHECK(length(prior_project_hash)=64),
  event_hash TEXT NOT NULL UNIQUE CHECK(length(event_hash)=64),
  UNIQUE(project_id, project_seq),
  UNIQUE(project_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS events_actor_idx ON events(actor_id);
CREATE INDEX IF NOT EXISTS events_causal_idx ON events(causal_event_seq);
CREATE TRIGGER IF NOT EXISTS events_no_update
BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events_are_immutable'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete
BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events_are_immutable'); END;

CREATE TABLE IF NOT EXISTS predicates (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN
    ('digest_compare','commit_compare','supervisor_test','contract')),
  ref TEXT NOT NULL,
  risk_class TEXT NOT NULL CHECK(risk_class IN ('low','medium','high')),
  evidence_scope TEXT NOT NULL CHECK(evidence_scope IN ('bounded','corpus_wide')),
  required_verifier_authority TEXT NOT NULL,
  executable TEXT,
  pre_registered_at INTEGER NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq)
);

CREATE TABLE IF NOT EXISTS cards (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  owner_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  owner_lineage_id TEXT NOT NULL,
  authority_class TEXT NOT NULL,
  acceptance_contract_ref TEXT NOT NULL REFERENCES predicates(id),
  execution_boundary TEXT NOT NULL CHECK(execution_boundary IN
    ('startup','interactive_hot_path','background_job','explicit_audit')),
  cost_class TEXT NOT NULL CHECK(cost_class IN
    ('latency_critical','bounded','long_running')),
  resource_claim_refs TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN
    ('open','active','completion_claimed','verifying','verified','closed','reopened','canceled')),
  origin_seq INTEGER NOT NULL REFERENCES events(seq)
);

CREATE TABLE IF NOT EXISTS waiting_edges (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  card_id TEXT NOT NULL REFERENCES cards(id),
  waiter_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  waiter_lineage_id TEXT NOT NULL,
  producer_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  producer_lineage_id TEXT NOT NULL,
  authority_class TEXT NOT NULL,
  deliverable_predicate_ref TEXT NOT NULL REFERENCES predicates(id),
  verifier_authority TEXT NOT NULL,
  deadline INTEGER,
  wake_policy TEXT NOT NULL CHECK(wake_policy IN ('passive','active_eligible')),
  status TEXT NOT NULL CHECK(status IN
    ('open','resolution_claimed','resolved_verified','closed','reopened','canceled')),
  observed_revision TEXT NOT NULL,
  env_fingerprint TEXT NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq),
  UNIQUE(project_id, card_id)
);

CREATE TABLE IF NOT EXISTS artifact_pins (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  card_id TEXT NOT NULL REFERENCES cards(id),
  waiting_edge_id TEXT NOT NULL REFERENCES waiting_edges(id),
  kind TEXT NOT NULL CHECK(kind IN
    ('git_commit','file_digest','test_run','wiki_digest','deployment_fingerprint','manual')),
  ref TEXT NOT NULL,
  digest TEXT NOT NULL,
  producer_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  producer_lineage_id TEXT NOT NULL,
  env_fingerprint TEXT NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq)
);

CREATE TABLE IF NOT EXISTS verification_attempts (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  artifact_pin_id TEXT NOT NULL REFERENCES artifact_pins(id),
  predicate_ref TEXT NOT NULL REFERENCES predicates(id),
  risk_class TEXT NOT NULL CHECK(risk_class IN ('low','medium','high')),
  producer_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  verifier_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  required_verifier_authority TEXT NOT NULL,
  env_json TEXT NOT NULL,
  result TEXT NOT NULL CHECK(result IN ('verified','failed','stale')),
  observed_at INTEGER NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq),
  CHECK(risk_class != 'high' OR verifier_actor_id != producer_actor_id)
);
CREATE TABLE IF NOT EXISTS latest_verification (
  project_id TEXT NOT NULL REFERENCES projects(id),
  artifact_pin_id TEXT NOT NULL REFERENCES artifact_pins(id),
  attempt_id TEXT NOT NULL REFERENCES verification_attempts(id),
  origin_seq INTEGER NOT NULL REFERENCES events(seq),
  PRIMARY KEY(project_id, artifact_pin_id)
);

CREATE TABLE IF NOT EXISTS notifications (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  event_seq INTEGER NOT NULL REFERENCES events(seq),
  logical_id TEXT NOT NULL,
  target_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  target_lineage_id TEXT NOT NULL,
  subject TEXT NOT NULL,
  delivery_mode TEXT NOT NULL CHECK(delivery_mode IN ('passive','active_eligible')),
  state TEXT NOT NULL CHECK(state IN
    ('queued','dispatching','delivered','consumed','canceled','ambiguous')),
  badge_state TEXT NOT NULL,
  coalesce_key TEXT NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq),
  UNIQUE(project_id, target_lineage_id, logical_id)
);
CREATE INDEX IF NOT EXISTS notifications_target_idx
  ON notifications(project_id, target_lineage_id, state);

CREATE TABLE IF NOT EXISTS notification_attempts (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  notification_id TEXT NOT NULL REFERENCES notifications(id),
  attempt_no INTEGER NOT NULL,
  dispatched_at INTEGER NOT NULL,
  outcome TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq),
  UNIQUE(project_id, notification_id, attempt_no)
);

CREATE VIEW IF NOT EXISTS notification_delivery_summary AS
  SELECT n.id, n.project_id, n.logical_id, n.target_lineage_id, n.state,
         COUNT(na.attempt_no) AS attempt_count,
         MAX(na.dispatched_at) AS last_attempt_at
  FROM notifications n
  LEFT JOIN notification_attempts na ON na.notification_id=n.id
  GROUP BY n.id;

CREATE TABLE IF NOT EXISTS consumptions (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id),
  notification_id TEXT REFERENCES notifications(id),
  resolution_ref TEXT,
  consumer_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  consumer_lineage_id TEXT NOT NULL,
  logical_key TEXT NOT NULL,
  consumed_at INTEGER NOT NULL,
  idempotency_key TEXT NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq),
  CHECK((notification_id IS NOT NULL) + (resolution_ref IS NOT NULL) = 1),
  UNIQUE(project_id, consumer_lineage_id, logical_key)
);

CREATE TABLE IF NOT EXISTS entitlements (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
  actor_id TEXT NOT NULL REFERENCES actor_instances(id), capability TEXT NOT NULL,
  scope TEXT NOT NULL, origin_seq INTEGER NOT NULL REFERENCES events(seq)
);
CREATE TABLE IF NOT EXISTS leases (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
  owner_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  resource_key TEXT NOT NULL, scope TEXT NOT NULL, resource_identity TEXT NOT NULL,
  epoch INTEGER NOT NULL, expires_at INTEGER NOT NULL, heartbeat_at INTEGER,
  status TEXT NOT NULL CHECK(status IN ('held','contested','escalated','expired')),
  origin_seq INTEGER NOT NULL REFERENCES events(seq),
  UNIQUE(project_id, resource_identity, epoch)
);
CREATE UNIQUE INDEX IF NOT EXISTS leases_single_active
  ON leases(project_id, resource_identity) WHERE status='held';
CREATE TABLE IF NOT EXISTS lease_claims (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
  lease_id TEXT NOT NULL REFERENCES leases(id),
  claimant_actor_id TEXT NOT NULL REFERENCES actor_instances(id),
  claim_seq INTEGER NOT NULL, claimed_at INTEGER NOT NULL, intent TEXT NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq),
  UNIQUE(project_id, lease_id, claim_seq)
);

CREATE TABLE IF NOT EXISTS agent_declarations (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
  actor_id TEXT NOT NULL REFERENCES actor_instances(id), context_lineage_id TEXT NOT NULL,
  observed_ts INTEGER NOT NULL, declared_state TEXT NOT NULL CHECK(declared_state IN
    ('working','waiting','question','completion_claim')),
  origin_seq INTEGER NOT NULL REFERENCES events(seq)
);
CREATE TABLE IF NOT EXISTS observations (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
  agent_id TEXT NOT NULL REFERENCES actor_instances(id), harness TEXT NOT NULL,
  observed_state TEXT NOT NULL CHECK(observed_state IN ('active','idle','missing')),
  observed_at INTEGER NOT NULL, origin_seq INTEGER NOT NULL REFERENCES events(seq)
);
CREATE TABLE IF NOT EXISTS decisions (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
  subject TEXT NOT NULL, decided_by TEXT NOT NULL REFERENCES actor_instances(id),
  authority TEXT NOT NULL, source_ruling_ref TEXT NOT NULL, made_at INTEGER NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq)
);
CREATE TABLE IF NOT EXISTS obligations (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
  actor_id TEXT NOT NULL REFERENCES actor_instances(id), kind TEXT NOT NULL,
  ref TEXT NOT NULL, deadline INTEGER NOT NULL, status TEXT NOT NULL,
  origin_seq INTEGER NOT NULL REFERENCES events(seq)
);
CREATE TABLE IF NOT EXISTS checkpoints (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
  depth INTEGER NOT NULL, root_hash TEXT NOT NULL CHECK(length(root_hash)=64),
  derived_at INTEGER NOT NULL, origin_seq INTEGER NOT NULL REFERENCES events(seq),
  UNIQUE(project_id, depth)
);
"""


_DERIVED_TABLES = (
    "predicates",
    "cards",
    "waiting_edges",
    "artifact_pins",
    "verification_attempts",
    "latest_verification",
    "notifications",
    "notification_attempts",
    "consumptions",
    "entitlements",
    "lease_claims",
    "leases",
    "agent_declarations",
    "observations",
    "decisions",
    "obligations",
    "checkpoints",
)

_DERIVED_DELETE_ORDER = (
    "checkpoints",
    "consumptions",
    "notification_attempts",
    "notifications",
    "latest_verification",
    "verification_attempts",
    "artifact_pins",
    "waiting_edges",
    "cards",
    "predicates",
    "lease_claims",
    "leases",
    "entitlements",
    "agent_declarations",
    "observations",
    "decisions",
    "obligations",
)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _entity_id(project_id: str, idempotency_key: str, label: str) -> str:
    return str(uuid.uuid5(uuid.UUID(project_id), f"{idempotency_key}:{label}"))


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


class TeamStore:
    """SQLite-backed HC Team ledger.

    A daemon owns the only write-mode instance in production.  Tests may open
    a store directly; every mutation still uses ``BEGIN IMMEDIATE``.
    """

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        self._initialize()

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            conn = sqlite3.connect(
                f"file:{self.path}?mode=ro", uri=True, timeout=5.0
            )
        else:
            conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
        os.chmod(self.path, 0o600)

    def register_project(self, project: ProjectIdentity) -> dict[str, Any]:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM projects WHERE id=?", (project.project_id,)
            ).fetchone()
            if existing:
                if existing["common_dir"] != project.common_dir:
                    raise TeamError(
                        "PROJECT_BINDING_CONFLICT",
                        "project UUID is already bound to a different common directory",
                    )
                return _row_dict(existing)
            conn.execute(
                "INSERT INTO projects VALUES(?,?,?,?,?,?)",
                (
                    project.project_id,
                    project.name,
                    project.root_dir,
                    project.common_dir,
                    _now_ms(),
                    "active",
                ),
            )
            return _row_dict(
                conn.execute(
                    "SELECT * FROM projects WHERE id=?", (project.project_id,)
                ).fetchone()
            )

    def issue_actor(
        self,
        *,
        project_id: str,
        agent_name: str,
        harness: str,
        actor_class: str = "agent",
        role: str = "member",
        provider: str = "",
        model: str = "",
        yolo: bool = False,
        integration_version: str = "hc-team-v1",
        parent_actor_id: str | None = None,
        ttl_ms: int = 30 * 24 * 60 * 60 * 1000,
    ) -> ActorCredential:
        if actor_class not in {"agent", "operator", "broker", "verifier"}:
            raise TeamError("INVALID_ACTOR", f"unknown actor class {actor_class!r}")
        if not agent_name.strip() or len(agent_name) > 80:
            raise TeamError("INVALID_ACTOR", "actor name must be 1-80 characters")
        if not harness.strip() or len(harness) > 40:
            raise TeamError("INVALID_ACTOR", "harness must be 1-40 characters")
        actor_id = str(uuid.uuid4())
        credential_id = str(uuid.uuid4())
        context_id = lineage_id(project_id, actor_class, agent_name)
        token = secrets.token_urlsafe(32)
        now = _now_ms()
        with self._connect() as conn:
            if not conn.execute(
                "SELECT 1 FROM projects WHERE id=? AND state='active'", (project_id,)
            ).fetchone():
                raise TeamError("PROJECT_NOT_FOUND", project_id)
            conn.execute(
                """INSERT INTO actor_instances
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    actor_id,
                    agent_name,
                    harness,
                    context_id,
                    deployment_fingerprint(
                        harness=harness,
                        provider=provider,
                        model=model,
                        yolo=yolo,
                        integration_version=integration_version,
                    ),
                    actor_class,
                    parent_actor_id,
                    now,
                    None,
                ),
            )
            conn.execute(
                "INSERT INTO actor_credentials VALUES(?,?,?,?,?,NULL)",
                (credential_id, actor_id, sha256_hex(token), now, now + ttl_ms),
            )
            if not conn.execute(
                """SELECT 1 FROM project_memberships
                   WHERE project_id=? AND context_lineage_id=?""",
                (project_id, context_id),
            ).fetchone():
                conn.execute(
                    "INSERT INTO project_memberships VALUES(?,?,?,?,?,?,?,NULL)",
                    (
                        str(uuid.uuid4()),
                        project_id,
                        actor_id,
                        context_id,
                        role,
                        "active",
                        now,
                    ),
                )
        return ActorCredential(actor_id, context_id, credential_id, token, project_id)

    def rotate_credential(
        self, actor_id: str, token: str, *, overlap_ms: int = 30_000
    ) -> ActorCredential:
        actor, membership = self.authenticate(actor_id, token)
        now = _now_ms()
        new_token = secrets.token_urlsafe(32)
        credential_id = str(uuid.uuid4())
        with self._connect() as conn:
            conn.execute(
                """UPDATE actor_credentials
                   SET expires_at=MIN(expires_at, ?)
                   WHERE actor_id=? AND revoked_at IS NULL""",
                (now + overlap_ms, actor_id),
            )
            conn.execute(
                "INSERT INTO actor_credentials VALUES(?,?,?,?,?,NULL)",
                (credential_id, actor_id, sha256_hex(new_token), now, now + 30 * 86400_000),
            )
        return ActorCredential(
            actor_id,
            actor["context_lineage_id"],
            credential_id,
            new_token,
            membership["project_id"],
        )

    def revoke_actor(self, actor_id: str, *, now: int | None = None) -> None:
        stamp = _now_ms() if now is None else now
        with self._connect() as conn:
            conn.execute(
                "UPDATE actor_instances SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                (stamp, actor_id),
            )
            conn.execute(
                "UPDATE actor_credentials SET revoked_at=? WHERE actor_id=? AND revoked_at IS NULL",
                (stamp, actor_id),
            )
            # Membership belongs to the durable lineage, not this ephemeral
            # session actor. Revoking a session must not remove project access
            # for its successor; suspension/removal is a separate operator act.

    def authenticate(
        self, actor_id: str, token: str, *, project_id: str | None = None
    ) -> tuple[sqlite3.Row, sqlite3.Row]:
        now = _now_ms()
        with self._connect(readonly=True) as conn:
            actor = conn.execute(
                "SELECT * FROM actor_instances WHERE id=?", (actor_id,)
            ).fetchone()
            if not actor or actor["revoked_at"] is not None:
                raise TeamError("AUTH_FAILED", "actor is unknown or revoked")
            credential = conn.execute(
                """SELECT 1 FROM actor_credentials
                   WHERE actor_id=? AND token_hash=? AND revoked_at IS NULL
                     AND expires_at>?""",
                (actor_id, sha256_hex(token), now),
            ).fetchone()
            if not credential:
                raise TeamError("AUTH_FAILED", "credential is invalid, expired, or revoked")
            if project_id is None:
                membership = conn.execute(
                    """SELECT * FROM project_memberships
                       WHERE context_lineage_id=? AND state='active'
                       ORDER BY granted_at DESC LIMIT 1""",
                    (actor["context_lineage_id"],),
                ).fetchone()
            else:
                membership = conn.execute(
                    """SELECT * FROM project_memberships
                       WHERE context_lineage_id=? AND project_id=? AND state='active'""",
                    (actor["context_lineage_id"], project_id),
                ).fetchone()
            if not membership:
                raise TeamError("NOT_MEMBER", "actor has no active project membership")
            return actor, membership

    def suspend_membership(self, project_id: str, actor_id: str) -> None:
        with self._connect() as conn:
            actor = conn.execute(
                "SELECT context_lineage_id FROM actor_instances WHERE id=?",
                (actor_id,),
            ).fetchone()
            if not actor:
                raise TeamError("NOT_MEMBER", "actor not found")
            changed = conn.execute(
                """UPDATE project_memberships SET state='suspended'
                   WHERE project_id=? AND context_lineage_id=? AND state='active'""",
                (project_id, actor["context_lineage_id"]),
            ).rowcount
            if not changed:
                raise TeamError("NOT_MEMBER", "active membership not found")

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> Event:
        return Event(
            seq=row["seq"],
            project_seq=row["project_seq"],
            project_id=row["project_id"],
            idempotency_key=row["idempotency_key"],
            broker_ts=row["broker_ts"],
            actor_id=row["actor_id"],
            context_lineage_id=row["context_lineage_id"],
            kind=row["kind"],
            kind_version=row["kind_version"],
            subject=row["subject"],
            causal_event_seq=row["causal_event_seq"],
            payload=json.loads(row["payload_json"]),
            prior_global_hash=row["prior_global_hash"],
            prior_project_hash=row["prior_project_hash"],
            event_hash=row["event_hash"],
        )

    def _existing_semantic_event(
        self,
        *,
        project_id: str,
        idempotency_key: str,
        context_lineage_id: str,
        kind: str,
        subject: str,
        expected_payload: Mapping[str, Any],
    ) -> Event | None:
        """Return a completed retry after checking its stable client intent.

        Event payloads also carry broker-derived evidence such as an ephemeral
        actor instance, attempt number, environment fingerprint, or expiry
        timestamp. Those values must be preserved from the first commit rather
        than recomputed on a retry after a response loss or session restart.
        Every caller lists the stable client-supplied fields that still have to
        match; any difference remains a loud idempotency conflict.
        """
        with self._connect(readonly=True) as conn:
            row = conn.execute(
                "SELECT * FROM events WHERE project_id=? AND idempotency_key=?",
                (project_id, idempotency_key),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        matches = (
            row["context_lineage_id"] == context_lineage_id
            and row["kind"] == kind
            and row["subject"] == subject
            and all(payload.get(key) == value for key, value in expected_payload.items())
        )
        if not matches:
            raise TeamError(
                "IDEMPOTENCY_CONFLICT",
                "the key is already bound to a different full intent",
            )
        return self._event_from_row(row)

    @staticmethod
    def _intent_fingerprint(
        *,
        project_id: str,
        context_lineage_id: str,
        kind: str,
        kind_version: int,
        subject: str,
        causal_event_seq: int | None,
        payload_json: str,
    ) -> str:
        return sha256_hex(
            canonical_json(
                [
                    project_id,
                    context_lineage_id,
                    kind,
                    kind_version,
                    subject,
                    causal_event_seq,
                    payload_json,
                ]
            )
        )

    @staticmethod
    def _row_fingerprint(row: sqlite3.Row) -> str:
        return TeamStore._intent_fingerprint(
            project_id=row["project_id"],
            context_lineage_id=row["context_lineage_id"],
            kind=row["kind"],
            kind_version=row["kind_version"],
            subject=row["subject"],
            causal_event_seq=row["causal_event_seq"],
            payload_json=row["payload_json"],
        )

    @staticmethod
    def _event_hash(
        *,
        seq: int,
        project_seq: int,
        project_id: str,
        idempotency_key: str,
        broker_ts: int,
        actor_id: str,
        context_lineage_id: str,
        kind: str,
        kind_version: int,
        subject: str,
        causal_event_seq: int | None,
        payload_json: str,
        prior_global_hash: str,
        prior_project_hash: str,
    ) -> str:
        return sha256_hex(
            canonical_json(
                [
                    _HASH_REPR_VERSION,
                    seq,
                    project_seq,
                    project_id,
                    idempotency_key,
                    broker_ts,
                    actor_id,
                    context_lineage_id,
                    kind,
                    kind_version,
                    subject,
                    causal_event_seq,
                    payload_json,
                    prior_global_hash,
                    prior_project_hash,
                ]
            )
        )

    def append_event(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        idempotency_key: str,
        kind: str,
        subject: str,
        payload: Mapping[str, Any],
        kind_version: int = 1,
        causal_event_seq: int | None = None,
        broker_ts: int | None = None,
    ) -> Event:
        actor, _membership = self.authenticate(
            actor_id, token, project_id=project_id
        )
        if not idempotency_key or len(idempotency_key) > 240:
            raise TeamError("INVALID_IDEMPOTENCY_KEY", "key must be 1-240 characters")
        if not kind or len(kind) > 100 or not subject or len(subject) > 240:
            raise TeamError("INVALID_INTENT", "kind and subject are required and bounded")
        if kind_version != 1:
            raise TeamError("UNSUPPORTED_KIND_VERSION", f"{kind}@{kind_version}")
        normalized_payload = dict(payload)
        payload_json = canonical_json(normalized_payload)
        if len(payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise TeamError("PAYLOAD_TOO_LARGE", f"maximum is {MAX_PAYLOAD_BYTES} bytes")
        fingerprint = self._intent_fingerprint(
            project_id=project_id,
            context_lineage_id=actor["context_lineage_id"],
            kind=kind,
            kind_version=kind_version,
            subject=subject,
            causal_event_seq=causal_event_seq,
            payload_json=payload_json,
        )
        stamp = _now_ms() if broker_ts is None else broker_ts
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """SELECT * FROM events
                   WHERE project_id=? AND idempotency_key=?""",
                (project_id, idempotency_key),
            ).fetchone()
            if existing:
                if self._row_fingerprint(existing) != fingerprint:
                    raise TeamError(
                        "IDEMPOTENCY_CONFLICT",
                        "the key is already bound to a different full intent",
                    )
                conn.rollback()
                return self._event_from_row(existing)
            if causal_event_seq is not None:
                causal = conn.execute(
                    "SELECT project_id FROM events WHERE seq=?", (causal_event_seq,)
                ).fetchone()
                if not causal or causal["project_id"] != project_id:
                    raise TeamError(
                        "INVALID_CAUSAL_EVENT",
                        "causal event must exist in the same project",
                    )
            latest = conn.execute(
                "SELECT seq,event_hash FROM events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            project_latest = conn.execute(
                """SELECT project_seq,event_hash FROM events
                   WHERE project_id=? ORDER BY project_seq DESC LIMIT 1""",
                (project_id,),
            ).fetchone()
            seq = (latest["seq"] if latest else 0) + 1
            project_seq = (project_latest["project_seq"] if project_latest else 0) + 1
            prior_global = latest["event_hash"] if latest else GLOBAL_GENESIS
            prior_project = (
                project_latest["event_hash"]
                if project_latest
                else project_genesis(project_id)
            )
            event_hash = self._event_hash(
                seq=seq,
                project_seq=project_seq,
                project_id=project_id,
                idempotency_key=idempotency_key,
                broker_ts=stamp,
                actor_id=actor_id,
                context_lineage_id=actor["context_lineage_id"],
                kind=kind,
                kind_version=kind_version,
                subject=subject,
                causal_event_seq=causal_event_seq,
                payload_json=payload_json,
                prior_global_hash=prior_global,
                prior_project_hash=prior_project,
            )
            conn.execute(
                """INSERT INTO events VALUES(
                   ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    seq,
                    project_seq,
                    project_id,
                    idempotency_key,
                    stamp,
                    actor_id,
                    actor["context_lineage_id"],
                    kind,
                    kind_version,
                    subject,
                    causal_event_seq,
                    payload_json,
                    prior_global,
                    prior_project,
                    event_hash,
                ),
            )
            row = conn.execute("SELECT * FROM events WHERE seq=?", (seq,)).fetchone()
            self._apply_event(conn, row)
            conn.commit()
            return self._event_from_row(row)
        except TeamError:
            conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise TeamError("INTEGRITY_ERROR", str(exc)) from exc
        finally:
            conn.close()

    @staticmethod
    def _require_origin(row: sqlite3.Row, expected: int | None) -> None:
        if expected is not None and row["origin_seq"] != expected:
            raise TeamError(
                "STALE_ORIGIN",
                f"expected origin_seq {expected}, found {row['origin_seq']}",
            )

    @staticmethod
    def _require_state(row: sqlite3.Row, allowed: Iterable[str]) -> None:
        allowed_set = set(allowed)
        if row["status"] not in allowed_set:
            raise TeamError(
                "INVALID_TRANSITION",
                f"state {row['status']!r} not in {sorted(allowed_set)}",
            )

    def _apply_event(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        payload = json.loads(row["payload_json"])
        handler = getattr(self, f"_apply_{row['kind'].replace('.', '_')}", None)
        if handler is None:
            raise TeamError("UNKNOWN_EVENT_KIND", row["kind"])
        handler(conn, row, payload)

    def actor_for_name(self, project_id: str, agent_name: str) -> dict[str, Any]:
        with self._connect(readonly=True) as conn:
            row = conn.execute(
                """SELECT ai.*, pm.role, pm.state AS membership_state
                   FROM actor_instances ai
                   JOIN project_memberships pm
                     ON pm.context_lineage_id=ai.context_lineage_id
                   WHERE pm.project_id=? AND pm.state='active'
                     AND lower(ai.agent_name)=lower(?) AND ai.revoked_at IS NULL
                   ORDER BY ai.created_at DESC LIMIT 1""",
                (project_id, agent_name),
            ).fetchone()
            if not row:
                raise TeamError("ACTOR_NOT_FOUND", agent_name)
            return _row_dict(row)

    def create_work(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        idempotency_key: str,
        title: str,
        producer_actor_id: str,
        waiter_actor_id: str,
        predicate_kind: str,
        predicate_ref: str,
        risk_class: str = "low",
        evidence_scope: str = "bounded",
        execution_boundary: str = "background_job",
        cost_class: str = "bounded",
        required_verifier_authority: str = "member",
        wake_policy: str = "passive",
        deadline: int | None = None,
        resource_claim_refs: Sequence[str] = (),
        executable: str | None = None,
    ) -> dict[str, Any]:
        actor, _ = self.authenticate(actor_id, token, project_id=project_id)
        normalized_title = title.strip()
        if not normalized_title or len(normalized_title) > 240:
            raise TeamError("INVALID_INTENT", "card title must be 1-240 characters")
        if not predicate_ref or len(predicate_ref) > 1024:
            raise TeamError("INVALID_INTENT", "predicate ref must be 1-1024 characters")
        if len(resource_claim_refs) > 16 or any(
            not ref or len(ref) > 240 for ref in resource_claim_refs
        ):
            raise TeamError(
                "INVALID_INTENT",
                "resource claims are limited to 16 nonempty 240-character refs",
            )
        if predicate_kind not in {"digest_compare", "commit_compare"}:
            raise TeamError(
                "PREDICATE_NOT_ALLOWLISTED",
                "pilot supports only digest_compare and commit_compare",
            )
        if executable:
            raise TeamError(
                "PREDICATE_NOT_ALLOWLISTED",
                "arbitrary executable predicates are disabled in the pilot",
            )
        if predicate_kind == "digest_compare":
            relative_ref = Path(predicate_ref)
            if relative_ref.is_absolute() or ".." in relative_ref.parts:
                raise TeamError(
                    "PREDICATE_NOT_ALLOWLISTED",
                    "digest paths must stay under the project root",
                )
        if (
            execution_boundary == "interactive_hot_path"
            and evidence_scope == "corpus_wide"
        ):
            raise TeamError(
                "BOUNDARY_EVIDENCE_MISMATCH",
                "corpus-wide evidence cannot be classified as interactive hot-path",
            )
        producer = self._active_actor(project_id, producer_actor_id)
        waiter = self._active_actor(project_id, waiter_actor_id)
        ids = {
            "predicate_id": _entity_id(project_id, idempotency_key, "predicate"),
            "card_id": _entity_id(project_id, idempotency_key, "card"),
            "edge_id": _entity_id(project_id, idempotency_key, "waiting-edge"),
        }
        payload = {
            **ids,
            "title": normalized_title,
            "producer_actor_id": producer_actor_id,
            "producer_lineage_id": producer["context_lineage_id"],
            "waiter_actor_id": waiter_actor_id,
            "waiter_lineage_id": waiter["context_lineage_id"],
            "predicate_kind": predicate_kind,
            "predicate_ref": predicate_ref,
            "risk_class": risk_class,
            "evidence_scope": evidence_scope,
            "execution_boundary": execution_boundary,
            "cost_class": cost_class,
            "required_verifier_authority": required_verifier_authority,
            "wake_policy": wake_policy,
            "deadline": deadline,
            "resource_claim_refs": list(resource_claim_refs),
        }
        existing = self._existing_semantic_event(
            project_id=project_id,
            idempotency_key=idempotency_key,
            context_lineage_id=actor["context_lineage_id"],
            kind="work.created",
            subject=ids["card_id"],
            expected_payload={
                key: payload[key]
                for key in (
                    "title",
                    "producer_lineage_id",
                    "waiter_lineage_id",
                    "predicate_kind",
                    "predicate_ref",
                    "risk_class",
                    "evidence_scope",
                    "execution_boundary",
                    "cost_class",
                    "required_verifier_authority",
                    "wake_policy",
                    "deadline",
                    "resource_claim_refs",
                )
            },
        )
        if existing is not None:
            return ids | {"event": existing, "status": "active"}
        event = self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="work.created",
            subject=ids["card_id"],
            payload=payload,
        )
        return ids | {"event": event, "status": "active"}

    def _active_actor(
        self, project_id: str, actor_id: str, conn: sqlite3.Connection | None = None
    ) -> sqlite3.Row:
        own = conn is None
        if conn is None:
            conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                """SELECT ai.*,pm.role FROM actor_instances ai
                   JOIN project_memberships pm
                     ON pm.context_lineage_id=ai.context_lineage_id
                   WHERE ai.id=? AND ai.revoked_at IS NULL
                     AND pm.project_id=? AND pm.state='active'""",
                (actor_id, project_id),
            ).fetchone()
            if not row:
                raise TeamError("NOT_MEMBER", f"actor {actor_id} is not active")
            return row
        finally:
            if own:
                conn.close()

    def _historical_actor(
        self, project_id: str, actor_id: str, conn: sqlite3.Connection
    ) -> sqlite3.Row:
        """Resolve immutable actor evidence without requiring current liveness."""
        row = conn.execute(
            """SELECT ai.*,pm.role FROM actor_instances ai
               JOIN project_memberships pm
                 ON pm.context_lineage_id=ai.context_lineage_id
               WHERE ai.id=? AND pm.project_id=?""",
            (actor_id, project_id),
        ).fetchone()
        if not row:
            raise TeamError("RELATIONSHIP_MISMATCH", f"historical actor {actor_id} missing")
        return row

    def _apply_work_created(
        self, conn: sqlite3.Connection, event: sqlite3.Row, p: dict[str, Any]
    ) -> None:
        if not p["title"]:
            raise TeamError("INVALID_INTENT", "card title cannot be blank")
        if p["predicate_kind"] not in {"digest_compare", "commit_compare"}:
            raise TeamError("PREDICATE_NOT_ALLOWLISTED", p["predicate_kind"])
        if (
            p["execution_boundary"] == "interactive_hot_path"
            and p["evidence_scope"] == "corpus_wide"
        ):
            raise TeamError("BOUNDARY_EVIDENCE_MISMATCH", "invalid boundary claim")
        # Replay validates immutable historical identity evidence, not current
        # session liveness. The live create path already required both actors
        # to be active; revoked instances must remain replayable after their
        # replacement sessions inherit the same lineages.
        producer = self._historical_actor(
            event["project_id"], p["producer_actor_id"], conn
        )
        waiter = self._historical_actor(
            event["project_id"], p["waiter_actor_id"], conn
        )
        if producer["context_lineage_id"] != p["producer_lineage_id"]:
            raise TeamError("RELATIONSHIP_MISMATCH", "producer lineage does not match actor")
        if waiter["context_lineage_id"] != p["waiter_lineage_id"]:
            raise TeamError("RELATIONSHIP_MISMATCH", "waiter lineage does not match actor")
        conn.execute(
            """INSERT INTO predicates VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                p["predicate_id"],
                event["project_id"],
                p["title"],
                p["predicate_kind"],
                p["predicate_ref"],
                p["risk_class"],
                p["evidence_scope"],
                p["required_verifier_authority"],
                None,
                event["broker_ts"],
                event["seq"],
            ),
        )
        conn.execute(
            """INSERT INTO cards VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                p["card_id"],
                event["project_id"],
                "deliverable",
                p["title"],
                p["waiter_actor_id"],
                p["waiter_lineage_id"],
                "owner",
                p["predicate_id"],
                p["execution_boundary"],
                p["cost_class"],
                canonical_json(p["resource_claim_refs"]),
                "active",
                event["seq"],
            ),
        )
        conn.execute(
            """INSERT INTO waiting_edges VALUES(
               ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                p["edge_id"],
                event["project_id"],
                p["card_id"],
                p["waiter_actor_id"],
                p["waiter_lineage_id"],
                p["producer_actor_id"],
                p["producer_lineage_id"],
                "producer",
                p["predicate_id"],
                p["required_verifier_authority"],
                p["deadline"],
                p["wake_policy"],
                "open",
                "",
                producer["deployment_fingerprint"],
                event["seq"],
            ),
        )

    def pin_artifact(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        card_id: str,
        idempotency_key: str,
        kind: str,
        ref: str,
        digest: str,
        expected_origin_seq: int | None = None,
    ) -> dict[str, Any]:
        actor, membership = self.authenticate(actor_id, token, project_id=project_id)
        with self._connect(readonly=True) as conn:
            card = conn.execute(
                "SELECT * FROM cards WHERE id=? AND project_id=?",
                (card_id, project_id),
            ).fetchone()
            edge = conn.execute(
                "SELECT * FROM waiting_edges WHERE card_id=? AND project_id=?",
                (card_id, project_id),
            ).fetchone()
            if not card or not edge:
                raise TeamError("CARD_NOT_FOUND", card_id)
            if (
                actor["context_lineage_id"] != edge["producer_lineage_id"]
                and membership["role"] not in {"owner", "operator"}
            ):
                raise TeamError("INVALID_TRANSITION", "only the producer may pin")
            predicate = conn.execute(
                "SELECT * FROM predicates WHERE id=?",
                (edge["deliverable_predicate_ref"],),
            ).fetchone()
            project = conn.execute(
                "SELECT * FROM projects WHERE id=?", (project_id,)
            ).fetchone()
        expected_kind = {
            "digest_compare": "file_digest",
            "commit_compare": "git_commit",
        }[predicate["kind"]]
        if kind != expected_kind or ref != predicate["ref"]:
            raise TeamError(
                "RELATIONSHIP_MISMATCH",
                "artifact kind/ref does not satisfy the registered predicate",
            )
        normalized_digest = digest.strip().lower()
        valid_digest_lengths = {64} if kind == "file_digest" else {40, 64}
        if (
            len(normalized_digest) not in valid_digest_lengths
            or any(char not in "0123456789abcdef" for char in normalized_digest)
        ):
            raise TeamError("INVALID_INTENT", "artifact digest has an invalid format")
        pin_id = _entity_id(project_id, idempotency_key, "artifact-pin")
        existing = self._existing_semantic_event(
            project_id=project_id,
            idempotency_key=idempotency_key,
            context_lineage_id=actor["context_lineage_id"],
            kind="artifact.pinned",
            subject=card_id,
            expected_payload={
                "card_id": card_id,
                "kind": kind,
                "ref": ref,
                "digest": normalized_digest,
                "producer_lineage_id": actor["context_lineage_id"],
                "expected_origin_seq": expected_origin_seq,
            },
        )
        if existing is not None:
            return {"artifact_pin_id": pin_id, "event": existing}
        producer_env = self.verifier_environment(Path(project["root_dir"]))
        payload = {
            "pin_id": pin_id,
            "card_id": card_id,
            "edge_id": edge["id"],
            "kind": kind,
            "ref": ref,
            "digest": normalized_digest,
            "producer_actor_id": actor_id,
            "producer_lineage_id": actor["context_lineage_id"],
            "env_fingerprint": self.environment_fingerprint(producer_env),
            "expected_origin_seq": expected_origin_seq,
        }
        event = self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="artifact.pinned",
            subject=card_id,
            payload=payload,
        )
        return {"artifact_pin_id": pin_id, "event": event}

    def _apply_artifact_pinned(
        self, conn: sqlite3.Connection, event: sqlite3.Row, p: dict[str, Any]
    ) -> None:
        card = conn.execute(
            "SELECT * FROM cards WHERE id=? AND project_id=?",
            (p["card_id"], event["project_id"]),
        ).fetchone()
        edge = conn.execute(
            "SELECT * FROM waiting_edges WHERE id=? AND project_id=?",
            (p["edge_id"], event["project_id"]),
        ).fetchone()
        if not card or not edge or edge["card_id"] != card["id"]:
            raise TeamError("RELATIONSHIP_MISMATCH", "card/edge link is invalid")
        self._require_origin(card, p.get("expected_origin_seq"))
        self._require_state(card, {"active", "completion_claimed"})
        self._require_state(edge, {"open", "resolution_claimed"})
        if p["producer_lineage_id"] != edge["producer_lineage_id"]:
            raise TeamError("RELATIONSHIP_MISMATCH", "producer lineage changed")
        conn.execute(
            """INSERT INTO artifact_pins VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                p["pin_id"],
                event["project_id"],
                card["id"],
                edge["id"],
                p["kind"],
                p["ref"],
                p["digest"],
                p["producer_actor_id"],
                p["producer_lineage_id"],
                p["env_fingerprint"],
                event["seq"],
            ),
        )
        conn.execute(
            "UPDATE cards SET status='completion_claimed',origin_seq=? WHERE id=?",
            (event["seq"], card["id"]),
        )
        conn.execute(
            """UPDATE waiting_edges SET status='resolution_claimed',
               observed_revision=?,env_fingerprint=?,origin_seq=? WHERE id=?""",
            (p["pin_id"], p["env_fingerprint"], event["seq"], edge["id"]),
        )

    def verify_artifact(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        artifact_pin_id: str,
        idempotency_key: str,
        expected_origin_seq: int | None = None,
    ) -> dict[str, Any]:
        verifier, membership = self.authenticate(
            actor_id, token, project_id=project_id
        )
        with self._connect(readonly=True) as conn:
            pin = conn.execute(
                "SELECT * FROM artifact_pins WHERE id=? AND project_id=?",
                (artifact_pin_id, project_id),
            ).fetchone()
            if not pin:
                raise TeamError("ARTIFACT_NOT_FOUND", artifact_pin_id)
            card = conn.execute("SELECT * FROM cards WHERE id=?", (pin["card_id"],)).fetchone()
            edge = conn.execute(
                "SELECT * FROM waiting_edges WHERE id=?", (pin["waiting_edge_id"],)
            ).fetchone()
            predicate = conn.execute(
                "SELECT * FROM predicates WHERE id=?",
                (edge["deliverable_predicate_ref"],),
            ).fetchone()
            project = conn.execute(
                "SELECT * FROM projects WHERE id=?", (project_id,)
            ).fetchone()
        if membership["role"] not in {"verifier", "operator", "owner"}:
            if predicate["required_verifier_authority"] not in {"member", "self"}:
                raise TeamError(
                    "VERIFIER_AUTHORITY_VIOLATION",
                    "membership lacks required verifier authority",
                )
        if predicate["risk_class"] == "high" and actor_id == pin["producer_actor_id"]:
            raise TeamError(
                "VERIFIER_AUTHORITY_VIOLATION",
                "a high-risk producer cannot verify its own artifact",
            )
        start_payload = {
            "card_id": card["id"],
            "edge_id": edge["id"],
            "artifact_pin_id": pin["id"],
            "expected_origin_seq": expected_origin_seq,
        }
        started = self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=f"{idempotency_key}:start",
            kind="verification.started",
            subject=card["id"],
            payload=start_payload,
        )
        existing = self._existing_semantic_event(
            project_id=project_id,
            idempotency_key=f"{idempotency_key}:result",
            context_lineage_id=verifier["context_lineage_id"],
            kind="verification.recorded",
            subject=card["id"],
            expected_payload={
                "card_id": card["id"],
                "edge_id": edge["id"],
                "artifact_pin_id": pin["id"],
                "predicate_id": predicate["id"],
                "risk_class": predicate["risk_class"],
                "producer_actor_id": pin["producer_actor_id"],
                "required_verifier_authority": predicate[
                    "required_verifier_authority"
                ],
            },
        )
        if existing is not None:
            result_payload = existing.payload
            result = result_payload["result"]
            return {
                "result": result,
                "verification_attempt_id": result_payload["attempt_id"],
                "notification_id": (
                    result_payload["notification_id"] if result == "verified" else None
                ),
                "logical_id": (
                    result_payload["logical_id"] if result == "verified" else None
                ),
                "event": existing,
            }
        result, env = self._run_predicate(project, predicate, pin)
        attempt_id = _entity_id(project_id, idempotency_key, "verification-attempt")
        notification_id = _entity_id(project_id, idempotency_key, "notification")
        logical_id = _entity_id(project_id, idempotency_key, "logical-resolution")
        result_payload = {
            "attempt_id": attempt_id,
            "card_id": card["id"],
            "edge_id": edge["id"],
            "artifact_pin_id": pin["id"],
            "predicate_id": predicate["id"],
            "risk_class": predicate["risk_class"],
            "producer_actor_id": pin["producer_actor_id"],
            "verifier_actor_id": actor_id,
            "required_verifier_authority": predicate["required_verifier_authority"],
            "result": result,
            "env": env,
            "notification_id": notification_id,
            "logical_id": logical_id,
        }
        recorded = self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=f"{idempotency_key}:result",
            kind="verification.recorded",
            subject=card["id"],
            causal_event_seq=started.seq,
            payload=result_payload,
        )
        return {
            "result": result,
            "verification_attempt_id": attempt_id,
            "notification_id": notification_id if result == "verified" else None,
            "logical_id": logical_id if result == "verified" else None,
            "event": recorded,
        }

    def _run_predicate(
        self, project: sqlite3.Row, predicate: sqlite3.Row, pin: sqlite3.Row
    ) -> tuple[str, dict[str, Any]]:
        root = Path(project["root_dir"]).resolve()
        try:
            env = self.verifier_environment(root)
        except (OSError, subprocess.SubprocessError) as exc:
            env = {
                "git_head": "unknown",
                "host_boot_id": "unknown",
                "mount_namespace": "unknown",
                "runtime_fingerprint": "unknown",
                "observed_at": _now_ms(),
                "environment_error": type(exc).__name__,
            }
        if pin["env_fingerprint"] != self.environment_fingerprint(env):
            return "stale", env | {
                "reason": "environment_fingerprint_changed",
                "pinned_env_fingerprint": pin["env_fingerprint"],
                "observed_env_fingerprint": self.environment_fingerprint(env),
            }
        if predicate["kind"] == "digest_compare":
            relative = Path(predicate["ref"])
            if relative.is_absolute() or ".." in relative.parts:
                return "failed", env | {"reason": "predicate_path_invalid"}
            target = (root / relative).resolve()
            if root not in target.parents and target != root:
                return "failed", env | {"reason": "predicate_path_escaped"}
            if not target.is_file():
                return "failed", env | {"reason": "file_missing"}
            try:
                digest = self._sha256_file(target)
            except OSError as exc:
                return "failed", env | {
                    "reason": "file_unreadable",
                    "io_error": type(exc).__name__,
                }
            return (
                ("verified" if digest == pin["digest"] else "failed"),
                env | {"observed_digest": digest},
            )
        if predicate["kind"] == "commit_compare":
            try:
                check = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(root),
                        "cat-file",
                        "-e",
                        f"{pin['digest']}^{{commit}}",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=10,
                )
            except subprocess.TimeoutExpired:
                return "failed", env | {"reason": "git_verifier_timeout"}
            return (
                ("verified" if check.returncode == 0 else "failed"),
                env | {"observed_commit": pin["digest"]},
            )
        raise TeamError("PREDICATE_NOT_ALLOWLISTED", predicate["kind"])

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def verifier_environment(root: Path) -> dict[str, Any]:
        def _read(path: Path) -> str:
            try:
                return path.read_text().strip()
            except OSError:
                return "unknown"

        try:
            head = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
            git_head = head.stdout.strip() if head.returncode == 0 else "unknown"
        except subprocess.TimeoutExpired:
            git_head = "unknown"
        return {
            "git_head": git_head,
            "host_boot_id": _read(Path("/proc/sys/kernel/random/boot_id")),
            "mount_namespace": os.readlink("/proc/self/ns/mnt")
            if Path("/proc/self/ns/mnt").exists()
            else "unknown",
            "runtime_fingerprint": sha256_hex(
                canonical_json([os.name, os.uname().sysname, os.uname().machine])
            ),
            "observed_at": _now_ms(),
        }

    @staticmethod
    def environment_fingerprint(env: Mapping[str, Any]) -> str:
        stable = {key: value for key, value in env.items() if key != "observed_at"}
        return sha256_hex(canonical_json(stable))

    def _apply_verification_started(
        self, conn: sqlite3.Connection, event: sqlite3.Row, p: dict[str, Any]
    ) -> None:
        card = conn.execute("SELECT * FROM cards WHERE id=?", (p["card_id"],)).fetchone()
        edge = conn.execute(
            "SELECT * FROM waiting_edges WHERE id=?", (p["edge_id"],)
        ).fetchone()
        pin = conn.execute(
            "SELECT * FROM artifact_pins WHERE id=?", (p["artifact_pin_id"],)
        ).fetchone()
        if (
            not card
            or not edge
            or not pin
            or edge["card_id"] != card["id"]
            or pin["card_id"] != card["id"]
            or pin["waiting_edge_id"] != edge["id"]
        ):
            raise TeamError("RELATIONSHIP_MISMATCH", "verification links do not match")
        self._require_origin(card, p.get("expected_origin_seq"))
        self._require_state(card, {"completion_claimed"})
        self._require_state(edge, {"resolution_claimed"})
        conn.execute(
            "UPDATE cards SET status='verifying',origin_seq=? WHERE id=?",
            (event["seq"], card["id"]),
        )

    def _apply_verification_recorded(
        self, conn: sqlite3.Connection, event: sqlite3.Row, p: dict[str, Any]
    ) -> None:
        card = conn.execute("SELECT * FROM cards WHERE id=?", (p["card_id"],)).fetchone()
        edge = conn.execute(
            "SELECT * FROM waiting_edges WHERE id=?", (p["edge_id"],)
        ).fetchone()
        pin = conn.execute(
            "SELECT * FROM artifact_pins WHERE id=?", (p["artifact_pin_id"],)
        ).fetchone()
        if not card or not edge or not pin or pin["waiting_edge_id"] != edge["id"]:
            raise TeamError("RELATIONSHIP_MISMATCH", "verification target changed")
        self._require_state(card, {"verifying"})
        if p["risk_class"] == "high" and p["producer_actor_id"] == p["verifier_actor_id"]:
            raise TeamError(
                "VERIFIER_AUTHORITY_VIOLATION", "high-risk self-verification"
            )
        conn.execute(
            """INSERT INTO verification_attempts VALUES(
               ?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                p["attempt_id"],
                event["project_id"],
                p["artifact_pin_id"],
                p["predicate_id"],
                p["risk_class"],
                p["producer_actor_id"],
                p["verifier_actor_id"],
                p["required_verifier_authority"],
                canonical_json(p["env"]),
                p["result"],
                p["env"]["observed_at"],
                event["seq"],
            ),
        )
        conn.execute(
            """INSERT INTO latest_verification VALUES(?,?,?,?)
               ON CONFLICT(project_id,artifact_pin_id) DO UPDATE SET
               attempt_id=excluded.attempt_id,origin_seq=excluded.origin_seq""",
            (event["project_id"], p["artifact_pin_id"], p["attempt_id"], event["seq"]),
        )
        conn.execute(
            "INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?)",
            (
                _entity_id(event["project_id"], event["idempotency_key"], "decision"),
                event["project_id"],
                card["id"],
                p["verifier_actor_id"],
                p["required_verifier_authority"],
                p["attempt_id"],
                event["broker_ts"],
                event["seq"],
            ),
        )
        if p["result"] != "verified":
            conn.execute(
                "UPDATE cards SET status='completion_claimed',origin_seq=? WHERE id=?",
                (event["seq"], card["id"]),
            )
            return
        conn.execute(
            "UPDATE cards SET status='verified',origin_seq=? WHERE id=?",
            (event["seq"], card["id"]),
        )
        conn.execute(
            """UPDATE waiting_edges SET status='resolved_verified',origin_seq=?
               WHERE id=?""",
            (event["seq"], edge["id"]),
        )
        conn.execute(
            """INSERT INTO notifications VALUES(
               ?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                p["notification_id"],
                event["project_id"],
                event["seq"],
                p["logical_id"],
                edge["waiter_actor_id"],
                edge["waiter_lineage_id"],
                card["id"],
                edge["wake_policy"],
                "queued",
                "unread",
                f"card:{card['id']}",
                event["seq"],
            ),
        )

    def inbox(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        actor, _ = self.authenticate(actor_id, token, project_id=project_id)
        limit = max(1, min(int(limit), 100))
        with self._connect(readonly=True) as conn:
            rows = conn.execute(
                """SELECT n.*,c.title,c.status AS card_status,
                          nds.attempt_count,nds.last_attempt_at
                   FROM notifications n
                   JOIN cards c ON c.id=n.subject
                   JOIN notification_delivery_summary nds ON nds.id=n.id
                   WHERE n.project_id=? AND n.target_lineage_id=?
                     AND n.state IN ('queued','dispatching','delivered','ambiguous')
                   ORDER BY n.event_seq LIMIT ?""",
                (project_id, actor["context_lineage_id"], limit),
            ).fetchall()
            return [_row_dict(row) for row in rows]

    def consume_notification(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        logical_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        actor, _ = self.authenticate(actor_id, token, project_id=project_id)
        with self._connect(readonly=True) as conn:
            notification = conn.execute(
                """SELECT * FROM notifications WHERE project_id=?
                   AND target_lineage_id=? AND logical_id=?""",
                (project_id, actor["context_lineage_id"], logical_id),
            ).fetchone()
            if not notification:
                raise TeamError("NOTIFICATION_NOT_FOUND", logical_id)
        consumption_id = _entity_id(project_id, idempotency_key, "consumption")
        existing = self._existing_semantic_event(
            project_id=project_id,
            idempotency_key=idempotency_key,
            context_lineage_id=actor["context_lineage_id"],
            kind="notification.consumed",
            subject=notification["id"],
            expected_payload={
                "notification_id": notification["id"],
                "logical_id": logical_id,
                "consumer_lineage_id": actor["context_lineage_id"],
            },
        )
        if existing is not None:
            return {"consumed": True, "logical_id": logical_id, "event": existing}
        event = self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="notification.consumed",
            subject=notification["id"],
            causal_event_seq=notification["event_seq"],
            payload={
                "consumption_id": consumption_id,
                "notification_id": notification["id"],
                "logical_id": logical_id,
                "consumer_actor_id": actor_id,
                "consumer_lineage_id": actor["context_lineage_id"],
            },
        )
        return {"consumed": True, "logical_id": logical_id, "event": event}

    def _apply_notification_consumed(
        self, conn: sqlite3.Connection, event: sqlite3.Row, p: dict[str, Any]
    ) -> None:
        notification = conn.execute(
            "SELECT * FROM notifications WHERE id=?", (p["notification_id"],)
        ).fetchone()
        if not notification or notification["logical_id"] != p["logical_id"]:
            raise TeamError("RELATIONSHIP_MISMATCH", "notification/logical id mismatch")
        if notification["target_lineage_id"] != p["consumer_lineage_id"]:
            raise TeamError("NOT_MEMBER", "notification belongs to another lineage")
        if notification["state"] == "consumed":
            return
        if notification["state"] not in {"queued", "dispatching", "delivered", "ambiguous"}:
            raise TeamError("INVALID_TRANSITION", notification["state"])
        conn.execute(
            """INSERT INTO consumptions VALUES(
               ?,?,?,NULL,?,?,?,?,?,?)""",
            (
                p["consumption_id"],
                event["project_id"],
                notification["id"],
                p["consumer_actor_id"],
                p["consumer_lineage_id"],
                p["logical_id"],
                event["broker_ts"],
                event["idempotency_key"],
                event["seq"],
            ),
        )
        conn.execute(
            """UPDATE notifications SET state='consumed',badge_state='read',origin_seq=?
               WHERE id=?""",
            (event["seq"], notification["id"]),
        )
        conn.execute(
            "UPDATE cards SET status='closed',origin_seq=? WHERE id=? AND status='verified'",
            (event["seq"], notification["subject"]),
        )
        conn.execute(
            """UPDATE waiting_edges SET status='closed',origin_seq=?
               WHERE card_id=? AND status='resolved_verified'""",
            (event["seq"], notification["subject"]),
        )

    def record_notification_attempt(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        notification_id: str,
        idempotency_key: str,
        outcome: str,
        evidence: Mapping[str, Any],
    ) -> Event:
        actor, _ = self.authenticate(actor_id, token, project_id=project_id)
        existing = self._existing_semantic_event(
            project_id=project_id,
            idempotency_key=idempotency_key,
            context_lineage_id=actor["context_lineage_id"],
            kind="notification.attempted",
            subject=notification_id,
            expected_payload={
                "notification_id": notification_id,
                "outcome": outcome,
                "evidence": dict(evidence),
            },
        )
        if existing is not None:
            return existing
        with self._connect(readonly=True) as conn:
            notification = conn.execute(
                "SELECT * FROM notifications WHERE id=? AND project_id=?",
                (notification_id, project_id),
            ).fetchone()
            if not notification:
                raise TeamError("NOTIFICATION_NOT_FOUND", notification_id)
            attempt_no = (
                conn.execute(
                    """SELECT COALESCE(MAX(attempt_no),0)+1 AS n
                       FROM notification_attempts WHERE notification_id=?""",
                    (notification_id,),
                ).fetchone()["n"]
            )
        return self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="notification.attempted",
            subject=notification_id,
            payload={
                "attempt_id": _entity_id(project_id, idempotency_key, "notify-attempt"),
                "notification_id": notification_id,
                "attempt_no": attempt_no,
                "outcome": outcome,
                "evidence": dict(evidence),
            },
        )

    def _apply_notification_attempted(
        self, conn: sqlite3.Connection, event: sqlite3.Row, p: dict[str, Any]
    ) -> None:
        notification = conn.execute(
            "SELECT * FROM notifications WHERE id=?", (p["notification_id"],)
        ).fetchone()
        if not notification or notification["state"] != "queued":
            raise TeamError("INVALID_TRANSITION", "attempt requires queued notification")
        conn.execute(
            "INSERT INTO notification_attempts VALUES(?,?,?,?,?,?,?,?)",
            (
                p["attempt_id"],
                event["project_id"],
                p["notification_id"],
                p["attempt_no"],
                event["broker_ts"],
                p["outcome"],
                canonical_json(p["evidence"]),
                event["seq"],
            ),
        )
        conn.execute(
            "UPDATE notifications SET badge_state='unread',origin_seq=? WHERE id=?",
            (event["seq"], notification["id"]),
        )

    def transition_notification(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        notification_id: str,
        state: str,
        idempotency_key: str,
        evidence: Mapping[str, Any] | None = None,
    ) -> Event:
        if state not in {"dispatching", "delivered", "ambiguous", "canceled"}:
            raise TeamError("INVALID_TRANSITION", f"unsupported target {state}")
        return self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind=f"notification.{state}",
            subject=notification_id,
            payload={
                "notification_id": notification_id,
                "evidence": dict(evidence or {}),
            },
        )

    def _apply_notification_transition(
        self,
        conn: sqlite3.Connection,
        event: sqlite3.Row,
        p: dict[str, Any],
        *,
        target: str,
    ) -> None:
        notification = conn.execute(
            "SELECT * FROM notifications WHERE id=?", (p["notification_id"],)
        ).fetchone()
        if not notification:
            raise TeamError("NOTIFICATION_NOT_FOUND", p["notification_id"])
        allowed = {
            "dispatching": {"queued"},
            "delivered": {"dispatching"},
            "ambiguous": {"dispatching"},
            "canceled": {"queued", "dispatching", "delivered", "ambiguous"},
        }[target]
        if notification["state"] not in allowed:
            raise TeamError(
                "INVALID_TRANSITION",
                f"{notification['state']} -> {target} is not allowed",
            )
        conn.execute(
            "UPDATE notifications SET state=?,origin_seq=? WHERE id=?",
            (target, event["seq"], notification["id"]),
        )

    def _apply_notification_dispatching(self, conn, event, p):
        self._apply_notification_transition(conn, event, p, target="dispatching")

    def _apply_notification_delivered(self, conn, event, p):
        self._apply_notification_transition(conn, event, p, target="delivered")

    def _apply_notification_ambiguous(self, conn, event, p):
        self._apply_notification_transition(conn, event, p, target="ambiguous")

    def _apply_notification_canceled(self, conn, event, p):
        self._apply_notification_transition(conn, event, p, target="canceled")

    def reopen_work(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        card_id: str,
        idempotency_key: str,
        expected_origin_seq: int | None = None,
    ) -> Event:
        return self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="work.reopened",
            subject=card_id,
            payload={"card_id": card_id, "expected_origin_seq": expected_origin_seq},
        )

    def _apply_work_reopened(self, conn, event, p):
        card = conn.execute("SELECT * FROM cards WHERE id=?", (p["card_id"],)).fetchone()
        edge = conn.execute(
            "SELECT * FROM waiting_edges WHERE card_id=?", (p["card_id"],)
        ).fetchone()
        if not card or not edge:
            raise TeamError("CARD_NOT_FOUND", p["card_id"])
        self._require_origin(card, p.get("expected_origin_seq"))
        actor = self._historical_actor(event["project_id"], event["actor_id"], conn)
        if (
            actor["context_lineage_id"] != card["owner_lineage_id"]
            and actor["role"] not in {"owner", "operator"}
        ):
            raise TeamError("INVALID_TRANSITION", "only owner/operator may reopen")
        self._require_state(card, {"verified", "closed"})
        if edge["status"] not in {"resolved_verified", "closed"}:
            raise TeamError("INVALID_TRANSITION", f"edge is {edge['status']}")
        # Apply the two legal adjacent transitions atomically: reopened then active/open.
        conn.execute(
            "UPDATE cards SET status='reopened',origin_seq=? WHERE id=?",
            (event["seq"], card["id"]),
        )
        conn.execute(
            "UPDATE waiting_edges SET status='reopened',origin_seq=? WHERE id=?",
            (event["seq"], edge["id"]),
        )
        conn.execute(
            "UPDATE cards SET status='active' WHERE id=?", (card["id"],)
        )
        conn.execute(
            """UPDATE waiting_edges SET status='open',observed_revision=''
               WHERE id=?""",
            (edge["id"],),
        )

    def cancel_work(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        card_id: str,
        idempotency_key: str,
    ) -> Event:
        return self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="work.canceled",
            subject=card_id,
            payload={"card_id": card_id},
        )

    def _apply_work_canceled(self, conn, event, p):
        card = conn.execute("SELECT * FROM cards WHERE id=?", (p["card_id"],)).fetchone()
        edge = conn.execute(
            "SELECT * FROM waiting_edges WHERE card_id=?", (p["card_id"],)
        ).fetchone()
        if not card or not edge:
            raise TeamError("CARD_NOT_FOUND", p["card_id"])
        actor = self._historical_actor(event["project_id"], event["actor_id"], conn)
        if (
            actor["context_lineage_id"] != card["owner_lineage_id"]
            and actor["role"] not in {"owner", "operator"}
        ):
            raise TeamError("INVALID_TRANSITION", "only owner/operator may cancel")
        self._require_state(card, {"open", "active", "completion_claimed", "verifying"})
        conn.execute(
            "UPDATE cards SET status='canceled',origin_seq=? WHERE id=?",
            (event["seq"], card["id"]),
        )
        if edge["status"] == "open":
            conn.execute(
                "UPDATE waiting_edges SET status='canceled',origin_seq=? WHERE id=?",
                (event["seq"], edge["id"]),
            )

    def declare_state(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        declared_state: str,
        idempotency_key: str,
    ) -> Event:
        actor, _ = self.authenticate(actor_id, token, project_id=project_id)
        declaration_id = _entity_id(project_id, idempotency_key, "declaration")
        existing = self._existing_semantic_event(
            project_id=project_id,
            idempotency_key=idempotency_key,
            context_lineage_id=actor["context_lineage_id"],
            kind="declaration.recorded",
            subject=actor["context_lineage_id"],
            expected_payload={
                "declaration_id": declaration_id,
                "context_lineage_id": actor["context_lineage_id"],
                "declared_state": declared_state,
            },
        )
        if existing is not None:
            return existing
        return self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="declaration.recorded",
            subject=actor["context_lineage_id"],
            payload={
                "declaration_id": declaration_id,
                "actor_id": actor_id,
                "context_lineage_id": actor["context_lineage_id"],
                "declared_state": declared_state,
            },
        )

    def _apply_declaration_recorded(self, conn, event, p):
        conn.execute(
            "INSERT INTO agent_declarations VALUES(?,?,?,?,?,?,?)",
            (
                p["declaration_id"],
                event["project_id"],
                p["actor_id"],
                p["context_lineage_id"],
                event["broker_ts"],
                p["declared_state"],
                event["seq"],
            ),
        )

    def record_observation(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        observed_actor_id: str,
        observed_state: str,
        idempotency_key: str,
    ) -> Event:
        observed = self._active_actor(project_id, observed_actor_id)
        return self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="observation.recorded",
            subject=observed_actor_id,
            payload={
                "observation_id": _entity_id(project_id, idempotency_key, "observation"),
                "agent_id": observed_actor_id,
                "harness": observed["harness"],
                "observed_state": observed_state,
            },
        )

    def _apply_observation_recorded(self, conn, event, p):
        conn.execute(
            "INSERT INTO observations VALUES(?,?,?,?,?,?,?)",
            (
                p["observation_id"],
                event["project_id"],
                p["agent_id"],
                p["harness"],
                p["observed_state"],
                event["broker_ts"],
                event["seq"],
            ),
        )

    def claim_lease(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        resource_identity: str,
        idempotency_key: str,
        ttl_ms: int = 60_000,
        scope: str = "workspace",
        intent: str = "write",
    ) -> dict[str, Any]:
        actor, _ = self.authenticate(actor_id, token, project_id=project_id)
        if ttl_ms <= 0:
            raise TeamError("INVALID_INTENT", "lease ttl must be positive")
        existing = self._existing_semantic_event(
            project_id=project_id,
            idempotency_key=idempotency_key,
            context_lineage_id=actor["context_lineage_id"],
            kind="lease.claimed",
            subject=resource_identity,
            expected_payload={
                "resource_identity": resource_identity,
                "scope": scope,
                "intent": intent,
                "ttl_ms": ttl_ms,
            },
        )
        if existing is not None:
            return {"lease_id": existing.payload["lease_id"], "event": existing}
        with self._connect(readonly=True) as conn:
            held = conn.execute(
                """SELECT * FROM leases WHERE project_id=? AND resource_identity=?
                   AND status='held'""",
                (project_id, resource_identity),
            ).fetchone()
            epoch = conn.execute(
                """SELECT COALESCE(MAX(epoch),0)+1 AS n FROM leases
                   WHERE project_id=? AND resource_identity=?""",
                (project_id, resource_identity),
            ).fetchone()["n"]
        lease_id = held["id"] if held else _entity_id(project_id, idempotency_key, "lease")
        payload = {
            "lease_id": lease_id,
            "claim_id": _entity_id(project_id, idempotency_key, "lease-claim"),
            "owner_actor_id": actor_id,
            "resource_key": resource_identity,
            "resource_identity": resource_identity,
            "scope": scope,
            "epoch": held["epoch"] if held else epoch,
            "expires_at": _now_ms() + ttl_ms,
            "ttl_ms": ttl_ms,
            "intent": intent,
            "existing_holder": held["owner_actor_id"] if held else None,
        }
        event = self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="lease.claimed",
            subject=resource_identity,
            payload=payload,
        )
        return {"lease_id": lease_id, "event": event}

    def _apply_lease_claimed(self, conn, event, p):
        blocking = conn.execute(
            """SELECT status FROM leases WHERE project_id=? AND resource_identity=?
               AND status IN ('contested','escalated')""",
            (event["project_id"], p["resource_identity"]),
        ).fetchone()
        if blocking:
            raise TeamError(
                "INVALID_TRANSITION",
                f"lease is {blocking['status']}; explicit resolution required "
                "before a new writer may hold the resource",
            )
        lease = conn.execute("SELECT * FROM leases WHERE id=?", (p["lease_id"],)).fetchone()
        if lease is None:
            conn.execute(
                "INSERT INTO leases VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    p["lease_id"],
                    event["project_id"],
                    p["owner_actor_id"],
                    p["resource_key"],
                    p["scope"],
                    p["resource_identity"],
                    p["epoch"],
                    p["expires_at"],
                    None,
                    "held",
                    event["seq"],
                ),
            )
            claim_seq = 1
        else:
            if lease["status"] != "held":
                raise TeamError("INVALID_TRANSITION", f"lease is {lease['status']}")
            if lease["owner_actor_id"] == p["owner_actor_id"]:
                raise TeamError("INVALID_TRANSITION", "holder already owns the lease")
            claim_seq = conn.execute(
                "SELECT COALESCE(MAX(claim_seq),0)+1 AS n FROM lease_claims WHERE lease_id=?",
                (lease["id"],),
            ).fetchone()["n"]
            conn.execute(
                "UPDATE leases SET status='contested',origin_seq=? WHERE id=?",
                (event["seq"], lease["id"]),
            )
        conn.execute(
            "INSERT INTO lease_claims VALUES(?,?,?,?,?,?,?,?)",
            (
                p["claim_id"],
                event["project_id"],
                p["lease_id"],
                p["owner_actor_id"],
                claim_seq,
                event["broker_ts"],
                p["intent"],
                event["seq"],
            ),
        )

    def create_checkpoint(
        self,
        *,
        actor_id: str,
        token: str,
        project_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        actor, _ = self.authenticate(actor_id, token, project_id=project_id)
        checkpoint_id = _entity_id(project_id, idempotency_key, "checkpoint")
        existing = self._existing_semantic_event(
            project_id=project_id,
            idempotency_key=idempotency_key,
            context_lineage_id=actor["context_lineage_id"],
            kind="checkpoint.created",
            subject=checkpoint_id,
            expected_payload={"checkpoint_id": checkpoint_id},
        )
        if existing is not None:
            return {
                "checkpoint_id": checkpoint_id,
                "root_hash": existing.payload["root_hash"],
                "event": existing,
            }
        root_hash, depth = self.checkpoint_hash(project_id)
        event = self.append_event(
            actor_id=actor_id,
            token=token,
            project_id=project_id,
            idempotency_key=idempotency_key,
            kind="checkpoint.created",
            subject=checkpoint_id,
            payload={
                "checkpoint_id": checkpoint_id,
                "root_hash": root_hash,
                "depth": depth,
            },
        )
        return {"checkpoint_id": checkpoint_id, "root_hash": root_hash, "event": event}

    def _apply_checkpoint_created(self, conn, event, p):
        conn.execute(
            "INSERT INTO checkpoints VALUES(?,?,?,?,?,?)",
            (
                p["checkpoint_id"],
                event["project_id"],
                p["depth"],
                p["root_hash"],
                event["broker_ts"],
                event["seq"],
            ),
        )

    def checkpoint_hash(self, project_id: str) -> tuple[str, int]:
        tables = (
            "cards",
            "waiting_edges",
            "obligations",
            "decisions",
            "artifact_pins",
            "agent_declarations",
        )
        leaves: list[list[Any]] = []
        with self._connect(readonly=True) as conn:
            for table in tables:
                rows = conn.execute(
                    f"SELECT * FROM {table} WHERE project_id=? ORDER BY id",  # noqa: S608 - fixed allowlist
                    (project_id,),
                ).fetchall()
                leaves.extend([[table, _row_dict(row)] for row in rows])
        leaf_hashes = [sha256_hex(canonical_json(leaf)) for leaf in leaves]
        if not leaf_hashes:
            return sha256_hex(canonical_json(["hc-team-empty-checkpoint-v1"])), 0
        level = leaf_hashes
        while len(level) > 1:
            if len(level) % 2:
                level = level + [level[-1]]
            level = [
                sha256_hex(canonical_json([level[index], level[index + 1]]))
                for index in range(0, len(level), 2)
            ]
        return level[0], len(leaves)

    def events(self, project_id: str | None = None) -> list[Event]:
        query = "SELECT * FROM events"
        args: tuple[Any, ...] = ()
        if project_id is not None:
            query += " WHERE project_id=?"
            args = (project_id,)
        query += " ORDER BY seq"
        with self._connect(readonly=True) as conn:
            return [self._event_from_row(row) for row in conn.execute(query, args)]

    def verify_hash_chains(self) -> dict[str, Any]:
        project_heads: dict[str, tuple[int, str]] = {}
        previous_global = GLOBAL_GENESIS
        count = 0
        with self._connect(readonly=True) as conn:
            for row in conn.execute("SELECT * FROM events ORDER BY seq"):
                if row["seq"] != count + 1:
                    raise TeamError("HASH_CHAIN_INVALID", "global sequence has a gap")
                prior_project_seq, prior_project_hash = project_heads.get(
                    row["project_id"], (0, project_genesis(row["project_id"]))
                )
                if row["project_seq"] != prior_project_seq + 1:
                    raise TeamError("HASH_CHAIN_INVALID", "project sequence has a gap")
                if row["prior_global_hash"] != previous_global:
                    raise TeamError("HASH_CHAIN_INVALID", "global predecessor mismatch")
                if row["prior_project_hash"] != prior_project_hash:
                    raise TeamError("HASH_CHAIN_INVALID", "project predecessor mismatch")
                expected = self._event_hash(
                    seq=row["seq"],
                    project_seq=row["project_seq"],
                    project_id=row["project_id"],
                    idempotency_key=row["idempotency_key"],
                    broker_ts=row["broker_ts"],
                    actor_id=row["actor_id"],
                    context_lineage_id=row["context_lineage_id"],
                    kind=row["kind"],
                    kind_version=row["kind_version"],
                    subject=row["subject"],
                    causal_event_seq=row["causal_event_seq"],
                    payload_json=row["payload_json"],
                    prior_global_hash=row["prior_global_hash"],
                    prior_project_hash=row["prior_project_hash"],
                )
                if row["event_hash"] != expected:
                    raise TeamError("HASH_CHAIN_INVALID", f"event {row['seq']} hash mismatch")
                previous_global = expected
                project_heads[row["project_id"]] = (row["project_seq"], expected)
                count += 1
        return {
            "valid": True,
            "events": count,
            "global_head": previous_global,
            "project_heads": {key: value[1] for key, value in project_heads.items()},
        }

    def _derived_snapshot_from(
        self, conn: sqlite3.Connection, project_id: str | None = None
    ) -> str:
        payload: dict[str, list[dict[str, Any]]] = {}
        for table in _DERIVED_TABLES:
            columns = [
                row["name"]
                for row in conn.execute(f"PRAGMA table_info({table})")  # noqa: S608
            ]
            order = "id" if "id" in columns else ",".join(columns)
            query = f"SELECT * FROM {table}"  # noqa: S608 - fixed allowlist
            args: tuple[Any, ...] = ()
            if project_id is not None and "project_id" in columns:
                query += " WHERE project_id=?"
                args = (project_id,)
            query += f" ORDER BY {order}"  # noqa: S608 - schema-derived names
            payload[table] = [
                _row_dict(row) for row in conn.execute(query, args).fetchall()
            ]
        return canonical_json(payload)

    def derived_snapshot(self, project_id: str | None = None) -> str:
        with self._connect(readonly=True) as conn:
            return self._derived_snapshot_from(conn, project_id)

    def rebuild_derived(self) -> dict[str, Any]:
        """Delete and replay every projection in one transaction."""
        before = self.derived_snapshot()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Delete children before parents; canonical events/auth stay intact.
            for table in _DERIVED_DELETE_ORDER:
                conn.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed allowlist
            for row in conn.execute("SELECT * FROM events ORDER BY seq").fetchall():
                self._apply_event(conn, row)
            after = self._derived_snapshot_from(conn)
            if before != after:
                raise TeamError(
                    "REBUILD_MISMATCH",
                    "replayed projections differ from canonical state",
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return {"rebuilt": True, "byte_identical": True}

    def project_status(self, project_id: str) -> dict[str, Any]:
        with self._connect(readonly=True) as conn:
            project = conn.execute(
                "SELECT * FROM projects WHERE id=?", (project_id,)
            ).fetchone()
            if not project:
                raise TeamError("PROJECT_NOT_FOUND", project_id)
            cards = [
                _row_dict(row)
                for row in conn.execute(
                    """SELECT c.*,w.id AS waiting_edge_id,w.status AS edge_status,
                              w.waiter_lineage_id,w.producer_lineage_id
                       FROM cards c JOIN waiting_edges w ON w.card_id=c.id
                       WHERE c.project_id=? ORDER BY c.origin_seq""",
                    (project_id,),
                )
            ]
            unread = conn.execute(
                """SELECT COUNT(*) AS n FROM notifications WHERE project_id=?
                   AND state IN ('queued','dispatching','delivered','ambiguous')""",
                (project_id,),
            ).fetchone()["n"]
        return {"project": _row_dict(project), "cards": cards, "unread": unread}

    def project_summary(self, project_id: str) -> dict[str, Any]:
        """Return bounded counts for agent context without loading board rows."""
        with self._connect(readonly=True) as conn:
            if not conn.execute(
                "SELECT 1 FROM projects WHERE id=?", (project_id,)
            ).fetchone():
                raise TeamError("PROJECT_NOT_FOUND", project_id)
            open_cards = conn.execute(
                """SELECT COUNT(*) AS n FROM cards WHERE project_id=?
                   AND status NOT IN ('closed','canceled')""",
                (project_id,),
            ).fetchone()["n"]
            open_edges = conn.execute(
                """SELECT COUNT(*) AS n FROM waiting_edges WHERE project_id=?
                   AND status NOT IN ('closed','canceled')""",
                (project_id,),
            ).fetchone()["n"]
            held_leases = conn.execute(
                """SELECT COUNT(*) AS n FROM leases WHERE project_id=?
                   AND status='held'""",
                (project_id,),
            ).fetchone()["n"]
            unread = conn.execute(
                """SELECT COUNT(*) AS n FROM notifications WHERE project_id=?
                   AND state IN ('queued','dispatching','delivered','ambiguous')""",
                (project_id,),
            ).fetchone()["n"]
        return {
            "project_id": project_id,
            "open_cards": open_cards,
            "open_edges": open_edges,
            "held_leases": held_leases,
            "unread_notifications": unread,
        }

    def queued_notifications(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return dispatch candidates with current lineage routing metadata."""
        with self._connect(readonly=True) as conn:
            rows = conn.execute(
                """SELECT n.*,c.title,w.producer_actor_id,
                          producer.agent_name AS producer_name,
                          current_target.agent_name AS target_name,
                          current_target.harness AS target_harness,
                          nds.attempt_count,nds.last_attempt_at
                   FROM notifications n
                   JOIN cards c ON c.id=n.subject
                   JOIN waiting_edges w ON w.card_id=c.id
                   JOIN actor_instances producer ON producer.id=w.producer_actor_id
                   JOIN notification_delivery_summary nds ON nds.id=n.id
                   LEFT JOIN actor_instances current_target ON current_target.id=(
                     SELECT ai.id FROM actor_instances ai
                     JOIN project_memberships pm
                       ON pm.context_lineage_id=ai.context_lineage_id
                     WHERE pm.project_id=n.project_id
                       AND pm.context_lineage_id=n.target_lineage_id
                       AND pm.state='active' AND ai.revoked_at IS NULL
                     ORDER BY ai.created_at DESC LIMIT 1)
                   WHERE n.state='queued'
                   ORDER BY n.event_seq LIMIT ?""",
                (max(1, min(limit, 1000)),),
            ).fetchall()
            return [_row_dict(row) for row in rows]

    def stale_dispatching_notifications(
        self, *, timeout_ms: int = 30_000, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Return notifications stuck in ``dispatching`` past a timeout.

        A crash after ``dispatching`` is committed but before the final
        ``delivered``/``ambiguous`` outcome strands the row (it is neither
        ``queued`` nor reachable by the delivery loop). These are surfaced for
        reconciliation to ``ambiguous`` — never re-injected.
        """
        cutoff = _now_ms() - timeout_ms
        with self._connect(readonly=True) as conn:
            rows = conn.execute(
                """SELECT n.id AS notification_id, n.project_id,
                          e.broker_ts AS dispatched_ms
                   FROM notifications n
                   JOIN events e ON e.seq = n.origin_seq
                   WHERE n.state='dispatching' AND e.broker_ts <= ?
                   ORDER BY e.broker_ts
                   LIMIT ?""",
                (cutoff, max(1, min(limit, 1000))),
            ).fetchall()
            return [_row_dict(row) for row in rows]
