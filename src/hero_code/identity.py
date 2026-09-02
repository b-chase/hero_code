"""Durable, agent-owned continuity memory keyed by global HC agent name."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from .config import identities_dir
from .models import NAME_RE


MAX_FACTS = 8
MAX_FACT_LENGTH = 300
MAX_PROFILE_SIZE = 2000
MAX_DECISIONS = 6
MAX_DECISION_LENGTH = 300
MAX_OBJECTIVE_LENGTH = 1000
MAX_NEXT_LENGTH = 600
MAX_BLOCKER_LENGTH = 600
MAX_SNAPSHOTS = 10


class IdentityError(RuntimeError):
    pass


class IdentityConflict(IdentityError):
    pass


@dataclass(frozen=True)
class IdentityContext:
    name: str
    profile: dict[str, str]
    capsule: dict[str, Any] | None
    raw_snapshot: dict[str, Any] | None


def identity_dir(name: str) -> Path:
    _validate_name(name)
    return identities_dir() / name


def load_profile(name: str) -> dict[str, str]:
    path = identity_dir(name) / "profile.json"
    if not path.exists():
        return {}
    try:
        data = _read_json(path)
        facts = data.get("facts", {})
        if not isinstance(facts, dict):
            raise TypeError("facts is not an object")
        return {str(key): str(value) for key, value in facts.items()}
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise IdentityError(f"malformed identity profile at {path}: {exc}") from exc


def remember(name: str, key: str, value: str) -> dict[str, Any]:
    """Set one durable keyed fact. Writing the same value is a no-op."""
    clean_key = " ".join(key.split())
    clean_value = " ".join(value.split())
    if not clean_key:
        raise IdentityError("fact key cannot be empty")
    if not clean_value:
        raise IdentityError("fact value cannot be empty")
    if len(clean_key) > MAX_FACT_LENGTH or len(clean_value) > MAX_FACT_LENGTH:
        raise IdentityError(f"fact keys and values must be <= {MAX_FACT_LENGTH} characters")
    root = _ensure_identity(name)
    with _locked(root):
        facts = load_profile(name)
        if facts.get(clean_key) == clean_value:
            return {"changed": False, "facts": facts}
        if clean_key not in facts and len(facts) >= MAX_FACTS:
            raise IdentityError(f"profile may contain at most {MAX_FACTS} facts")
        updated = dict(facts)
        updated[clean_key] = clean_value
        if sum(len(k) + len(v) for k, v in updated.items()) > MAX_PROFILE_SIZE:
            raise IdentityError(f"profile content must total <= {MAX_PROFILE_SIZE} characters")
        _write_json_atomic(
            root / "profile.json",
            {"version": 1, "facts": updated, "updated_at": utc_now()},
        )
        return {"changed": True, "facts": updated}


def forget(name: str, key: str) -> dict[str, Any]:
    root = _ensure_identity(name)
    clean_key = " ".join(key.split())
    with _locked(root):
        facts = load_profile(name)
        if clean_key not in facts:
            return {"changed": False, "facts": facts}
        updated = dict(facts)
        del updated[clean_key]
        _write_json_atomic(
            root / "profile.json",
            {"version": 1, "facts": updated, "updated_at": utc_now()},
        )
        return {"changed": True, "facts": updated}


def load_capsule(name: str) -> dict[str, Any] | None:
    path = identity_dir(name) / "capsule.json"
    if not path.exists():
        return None
    try:
        data = _read_json(path)
        decisions = data.get("decisions", [])
        if not isinstance(decisions, list):
            raise TypeError("decisions is not an array")
        return {
            "version": 1,
            "objective": str(data.get("objective", "")),
            "decisions": [str(item) for item in decisions],
            "next": str(data.get("next", "")),
            "blocker": str(data.get("blocker", "")),
            "cwd": str(data.get("cwd", "")),
            "harness": str(data.get("harness", "")),
            "session_id": str(data.get("session_id", "")),
            "updated_at": str(data.get("updated_at", "")),
        }
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise IdentityError(f"malformed identity capsule at {path}: {exc}") from exc


def checkpoint(
    name: str,
    *,
    objective: str,
    decisions: list[str] | tuple[str, ...] | None = None,
    next_step: str = "",
    blocker: str = "",
    cwd: str = "",
    harness: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    clean_objective = _clean_limited(
        objective, "objective", MAX_OBJECTIVE_LENGTH, required=True
    )
    clean_decisions = [
        _clean_limited(item, "decision", MAX_DECISION_LENGTH, required=True)
        for item in (decisions or [])
    ]
    if len(clean_decisions) > MAX_DECISIONS:
        raise IdentityError(f"capsule may contain at most {MAX_DECISIONS} decisions")
    payload = {
        "version": 1,
        "objective": clean_objective,
        "decisions": clean_decisions,
        "next": _clean_limited(next_step, "next", MAX_NEXT_LENGTH),
        "blocker": _clean_limited(blocker, "blocker", MAX_BLOCKER_LENGTH),
        "cwd": str(Path(cwd).expanduser().resolve()) if cwd else "",
        "harness": " ".join(harness.split()),
        "session_id": " ".join(session_id.split()),
        "updated_at": utc_now(),
    }
    root = _ensure_identity(name)
    with _locked(root):
        _write_json_atomic(root / "capsule.json", payload)
    return payload


def save_raw_snapshot(
    name: str,
    *,
    compact_summary: str,
    session_id: str = "",
    harness: str = "",
    cwd: str = "",
    trigger: str = "compact",
) -> dict[str, Any] | None:
    """Save raw harness compaction output separately from curated memory."""
    summary = compact_summary.strip()
    if not summary:
        return None
    root = _ensure_identity(name)
    snapshots = root / "snapshots"
    with _locked(root):
        snapshots.mkdir(mode=0o700, exist_ok=True)
        os.chmod(snapshots, 0o700)
        now = utc_now()
        payload = {
            "version": 1,
            "summary": summary,
            "session_id": " ".join(session_id.split()),
            "harness": " ".join(harness.split()),
            "cwd": str(Path(cwd).expanduser().resolve()) if cwd else "",
            "trigger": " ".join(trigger.split()),
            "created_at": now,
        }
        safe_ts = re.sub(r"[^0-9A-Za-z]", "", now)
        _write_json_atomic(snapshots / f"{safe_ts}-{uuid.uuid4().hex[:8]}.json", payload)
        existing = sorted(snapshots.glob("*.json"), reverse=True)
        for stale in existing[MAX_SNAPSHOTS:]:
            stale.unlink(missing_ok=True)
    return payload


def list_snapshots(name: str) -> list[dict[str, Any]]:
    directory = identity_dir(name) / "snapshots"
    if not directory.exists():
        return []
    out = []
    for path in sorted(directory.glob("*.json"), reverse=True):
        try:
            out.append(_read_json(path))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def latest_snapshot(name: str) -> dict[str, Any] | None:
    snapshots = list_snapshots(name)
    return snapshots[0] if snapshots else None


def context(
    name: str,
    *,
    current_session_id: str = "",
    current_harness: str = "",
) -> IdentityContext:
    """Load durable context, adding raw compaction only for a continuity gap."""
    profile = load_profile(name)
    capsule = load_capsule(name)
    snapshot = latest_snapshot(name)
    include_snapshot = False
    if snapshot and snapshot.get("session_id") != current_session_id:
        include_snapshot = bool(
            snapshot.get("harness") != current_harness
            or capsule is None
            or str(snapshot.get("created_at", "")) > str(capsule.get("updated_at", ""))
        )
    return IdentityContext(
        name=name,
        profile=profile,
        capsule=capsule,
        raw_snapshot=snapshot if include_snapshot else None,
    )


def clear(name: str, *, part: str) -> bool:
    root = identity_dir(name)
    if part == "all":
        if not root.exists():
            return False
        shutil.rmtree(root)
        return True
    targets = {
        "profile": root / "profile.json",
        "capsule": root / "capsule.json",
        "snapshots": root / "snapshots",
    }
    if part not in targets:
        raise IdentityError("part must be profile, capsule, snapshots, or all")
    target = targets[part]
    if target.is_dir():
        shutil.rmtree(target)
        return True
    if target.exists():
        target.unlink()
        return True
    return False


def ensure_rename_available(old_name: str, new_name: str) -> None:
    new = identity_dir(new_name)
    if old_name != new_name and new.exists():
        raise IdentityConflict(
            f"identity {new_name!r} already exists; refusing to merge durable memory"
        )


def rename(old_name: str, new_name: str) -> bool:
    ensure_rename_available(old_name, new_name)
    old = identity_dir(old_name)
    if not old.exists():
        return False
    new = identity_dir(new_name)
    new.parent.mkdir(parents=True, exist_ok=True)
    try:
        old.replace(new)
    except OSError as exc:
        raise IdentityError(
            f"could not move identity {old_name!r} to {new_name!r}: {exc}"
        ) from exc
    return True


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_name(name: str) -> None:
    if not NAME_RE.fullmatch(name):
        raise IdentityError(f"invalid HC agent name {name!r}")


def _ensure_identity(name: str) -> Path:
    root = identity_dir(name)
    root.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(root.parent.parent, 0o700)
    os.chmod(root.parent, 0o700)
    root.mkdir(mode=0o700, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def _clean_limited(
    value: str, label: str, limit: int, *, required: bool = False
) -> str:
    clean = " ".join(value.split())
    if required and not clean:
        raise IdentityError(f"{label} cannot be empty")
    if len(clean) > limit:
        raise IdentityError(f"{label} must be <= {limit} characters")
    return clean


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    fd = os.open(root / ".lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
