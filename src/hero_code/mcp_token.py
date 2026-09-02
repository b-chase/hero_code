"""Per-session bearer tokens for the shared hc-mcp HTTP transport.

This is a **lookup key, not a credential system**. A token carries no claims
and no authority of its own: it says only "I am session N", and everything
else about that session is read back from `StateStore`, which is HC's own
authoritative record. A caller proves *which* session it is; it never asserts
*what* that session's attributes are.

That inversion is the whole point. The `--identity` payload it replaces asked
the caller "who are you?" and believed the answer (`cmd_prime_tool.py`), and
the stdio transport before it relied on the process boundary — fine while every
agent had a private server, meaningless once one listener fronts them all.

Deliberately absent: roles, scopes, expiry negotiation, refresh, a revocation
protocol. The session's existence in `StateStore` is the lifetime. Do not grow
this into a second credential system — HC Team already has one, and coupling to
it was rejected because team provisioning is allowed to fail while identity is
not.

Conventions here mirror `team_broker.write_credential_file`: 0700 directory,
0600 file, atomic replace. Mirrored rather than imported — `team_broker.py` is
off-limits — but they must not drift apart.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
from hashlib import sha256
from pathlib import Path
from typing import Any

from .caller import Caller
from .config import state_home, team_session_credentials_dir
from .models import Session
from .state import StateStore

# 32 bytes of urandom, urlsafe-encoded. Long enough that the registry lookup
# is the only feasible attack and short enough to sit in an env var.
_TOKEN_BYTES = 32


class TokenError(RuntimeError):
    """Raised when a bearer token cannot be resolved to a live session."""


def registry_path() -> Path:
    return state_home() / "mcp-tokens.json"


def _hash(token: str) -> str:
    """Hash a token for storage.

    The registry stores hashes so that the file is an index, not a second
    copy of every live credential. A plain sha256 with no salt or stretching
    is correct here and not an oversight: the input is 32 bytes of urandom,
    so there is no guessable preimage to protect against.
    """
    return sha256(token.encode("utf-8")).hexdigest()


def _load() -> dict[str, Any]:
    path = registry_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        # No silent reset. A corrupt registry means every agent silently
        # loses its identity, which must be loud enough to fix.
        raise TokenError(f"mcp token registry is unreadable: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TokenError(f"mcp token registry is not a JSON object: {path}")
    return data


def _store(data: dict[str, Any]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, separators=(",", ":"), sort_keys=True))
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def issue(session: Session, *, spawned_by: str = "") -> str:
    """Mint a token for `session`, replacing any token it already held.

    `spawned_by` is recorded because it is the one identity field that is not
    derivable from the persisted `Session` — it describes the launching
    process, not the session itself. Everything else is read from `StateStore`
    at resolve time so it cannot go stale.
    """
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    data = _load()
    # Drop any prior token for this session so `revoke` has one thing to
    # remove and a relaunch cannot leave an orphan key behind.
    data = {
        digest: record
        for digest, record in data.items()
        if record.get("session") != session.number
    }
    data[_hash(token)] = {"session": session.number, "spawned_by": spawned_by}
    _store(data)
    return token


def lookup(token: str) -> int | None:
    """Return the session number for `token`, or None."""
    if not token:
        return None
    digest = _hash(token)
    for candidate, record in _load().items():
        # compare_digest over the hashes rather than a dict lookup: the dict
        # would short-circuit on the first differing character.
        if hmac.compare_digest(candidate, digest):
            number = record.get("session")
            return int(number) if isinstance(number, int) else None
    return None


def revoke(session_number: int) -> bool:
    """Drop `session_number`'s token. Returns whether anything was removed."""
    data = _load()
    remaining = {
        digest: record
        for digest, record in data.items()
        if record.get("session") != session_number
    }
    if len(remaining) == len(data):
        return False
    _store(remaining)
    return True


def _team_identity(session: Session) -> tuple[str, str, str]:
    """Recover the session's team fields from its credential file.

    `(project_id, context_lineage_id, credential_path)`, all empty when the
    session was never provisioned — which is normal, since team provisioning
    is allowed to fail without blocking a launch. The path is a pure function
    of the session number (`cmd_team.session_credential_path`), so nothing
    here depends on the caller telling us where its credential lives.
    """
    path = team_session_credentials_dir() / f"hc-{session.number}.json"
    if not path.exists():
        return "", "", ""
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        # A damaged team credential must not take identity resolution down
        # with it; the agent simply has no team scope. This is a degraded
        # team, not a degraded identity, and `_team_client` raises loudly on
        # its own when a caller actually tries to use team tools.
        return "", "", str(path)
    return (
        str(value.get("project_id", "")),
        str(value.get("context_lineage_id", "")),
        str(path),
    )


class TokenCaller:
    """Resolves a `Caller` from a bearer token via `StateStore`.

    Never falls back to the environment. An unknown, revoked, or malformed
    token raises: a silent downgrade to `EnvCaller` under the HTTP transport
    would hand the caller whichever identity the *server* process happens to
    carry, reintroducing exactly the forgeability this replaces.
    """

    def __init__(self, token: str, store: StateStore | None = None) -> None:
        self._token = token
        self._store = store

    def resolve(self) -> Caller:
        number = lookup(self._token)
        if number is None:
            raise TokenError("unknown or revoked hc-mcp token")
        store = self._store or StateStore()
        session = store.get_optional(number)
        if session is None:
            # The token outlived its session — the one durable risk in this
            # design. Refuse, and let `revoke` on teardown be the fix.
            raise TokenError(
                f"hc-mcp token names session {number}, which no longer exists"
            )
        record = _load().get(_hash(self._token), {})
        project_id, lineage_id, credential_file = _team_identity(session)
        return Caller(
            name=session.name,
            number=str(session.number),
            harness=session.harness,
            directory=session.directory,
            tmux_session=session.tmux_session,
            spawned_by=str(record.get("spawned_by", "")),
            family_id=session.family_id,
            parent_session=session.parent_session,
            ephemeral=session.ephemeral,
            resume_id=session.resume_id,
            context_lineage_id=lineage_id,
            team_project_id=project_id,
            team_credential_file=credential_file,
        )
