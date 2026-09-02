from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, get_args


# ``gemini`` remains loadable for historical state/snapshots. New Google
# sessions use Antigravity; a Gemini transcript cannot safely be resumed by a
# different harness, so legacy records are diagnosed instead of repointed.
Harness = Literal[
    "codex",
    "claude",
    "gemini",
    "antigravity",
    "opencode",
    "hermes",
    "local_agent",
    "pi",
    # Prime Agent (`prime-agent`). Distinct from ``pi``, which is the
    # local_brain runner. Unlike every other harness, prime_agent identity is
    # carried in a generated per-session extension file rather than HC_AGENT_*
    # environment variables: its daemon spawns session workers with the
    # daemon's own environment, so ambient env cannot be trusted.
    "prime_agent",
    "crush",
    "shell",
]
_VALID_HARNESSES = frozenset(get_args(Harness))

# Session names are used directly inside the tmux target id
# (`hc_{number}_{name}`), so the canonical form must be restrictive enough
# that target strings can't be hijacked into tmux's `.`-delimited
# session.window.pane syntax or shell-meta territory. Lives here (rather
# than in state.py) so `Session.from_dict` can re-apply it on load without
# importing from state.py, which would be a cycle.
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


class MalformedSession(ValueError):
    """Raised when persisted session state fails integrity checks."""


@dataclass(frozen=True)
class Session:
    number: int
    name: str
    harness: Harness
    directory: str
    tmux_session: str
    status: str = ""
    created_at: str = ""
    updated_at: str = ""
    local_model: str | None = None
    local_agent: str | None = None
    # Hosted harness selection.  Kept separate so OpenCode can reconstruct
    # the exact ``provider/model`` selector without guessing on restore.
    provider: str | None = None
    model: str | None = None
    family_id: str = ""
    parent_session: str = ""
    ephemeral: bool = False
    # Whether the original launch opted into the harness's bypass-permissions
    # mode. Persisted so snapshot restore preserves the operator's choice.
    yolo: bool = False
    # Stable harness conversation identity used to resume this HC session.
    # Empty for harnesses (and legacy records) where it is not known.
    resume_id: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Session":
        try:
            number = int(data["number"])
            name = str(data["name"])
            harness = data["harness"]
            directory = str(data["directory"])
            tmux_session = str(data["tmux_session"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MalformedSession(f"malformed session record: {exc}") from exc

        # Re-apply the create-time name regex. The tmux_session check below
        # only enforces tmux_session == f"hc_{number}_{name}", which is
        # *derived from name* — so without this check, a tampered name like
        # "../evil" would pass through as long as the persisted tmux_session
        # matched. That `name` then flows into tmux target strings where
        # tmux's `.` window/pane separator can redirect the operation.
        if not NAME_RE.fullmatch(name):
            raise MalformedSession(
                f"session name {name!r} fails canonical form "
                f"({NAME_RE.pattern}); refusing to load tampered state"
            )

        if number < 1:
            raise MalformedSession(f"session number must be >= 1, got {number}")

        # Re-derive the canonical tmux_session and refuse to trust persisted
        # values that don't match. The tmux_session is used directly as a
        # tmux target id.
        expected_tmux_session = f"hc_{number}_{name}"
        if tmux_session != expected_tmux_session:
            raise MalformedSession(
                f"tmux_session {tmux_session!r} does not match expected "
                f"{expected_tmux_session!r}; refusing to load tampered state"
            )

        if harness not in _VALID_HARNESSES:
            raise MalformedSession(
                f"invalid harness {harness!r}; expected one of "
                f"{sorted(_VALID_HARNESSES)}"
            )

        # `create` always stores resolved absolute paths. Reject anything
        # else on load — a relative directory would be re-anchored to
        # whatever cwd the consumer happens to have, which is surprising.
        if not Path(directory).is_absolute():
            raise MalformedSession(
                f"directory must be absolute, got {directory!r}"
            )

        local_model = data.get("local_model")
        local_agent = data.get("local_agent")
        family_id = str(data.get("family_id", ""))
        parent_session = str(data.get("parent_session", ""))
        resume_id = str(data.get("resume_id", ""))
        if parent_session and not NAME_RE.fullmatch(parent_session):
            raise MalformedSession(
                f"parent_session {parent_session!r} fails canonical form "
                f"({NAME_RE.pattern}); refusing to load tampered state"
            )
        if resume_id and harness not in {"opencode", "prime_agent"}:
            try:
                uuid.UUID(resume_id)
            except ValueError as exc:
                raise MalformedSession(
                    f"resume_id {resume_id!r} is not a UUID"
                ) from exc
        if resume_id and harness == "opencode" and not resume_id.startswith("ses_"):
            raise MalformedSession(
                f"OpenCode resume_id {resume_id!r} does not use the ses_ form"
            )
        if resume_id and harness == "prime_agent":
            # prime_agent's resume_id is a transcript *path*, not an ID, and it
            # is passed to `prime-agent --resume`. Validate it as strictly as
            # the UUID forms above: a tampered state file must not be able to
            # smuggle shell metacharacters, control characters, or a relative
            # path onto a command line.
            resume_path = Path(resume_id)
            if not resume_path.is_absolute():
                raise MalformedSession(
                    f"prime_agent resume_id {resume_id!r} must be an absolute path"
                )
            if resume_path.suffix != ".jsonl":
                raise MalformedSession(
                    f"prime_agent resume_id {resume_id!r} must name a .jsonl transcript"
                )
            if any(ch in resume_id for ch in "\x00\n\r") or ".." in resume_path.parts:
                raise MalformedSession(
                    f"prime_agent resume_id {resume_id!r} contains an unsafe path segment"
                )
        provider = data.get("provider")
        model = data.get("model")
        return cls(
            number=number,
            name=name,
            harness=harness,
            directory=directory,
            tmux_session=tmux_session,
            status=str(data.get("status", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            local_model=str(local_model) if local_model is not None else None,
            local_agent=str(local_agent) if local_agent is not None else None,
            provider=str(provider) if provider is not None else None,
            model=str(model) if model is not None else None,
            family_id=family_id,
            parent_session=parent_session,
            ephemeral=bool(data.get("ephemeral", False)),
            yolo=bool(data.get("yolo", False)),
            resume_id=resume_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def path(self) -> Path:
        return Path(self.directory)
