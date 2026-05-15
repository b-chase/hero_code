from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, get_args


Harness = Literal["codex", "claude", "opencode", "shell"]
_VALID_HARNESSES = frozenset(get_args(Harness))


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

        # Re-derive the canonical tmux_session and refuse to trust persisted
        # values that don't match. The tmux_session is used directly as a
        # tmux target id, so a tampered state file could otherwise be used
        # to redirect hc-mcp messaging at an arbitrary tmux session.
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
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def path(self) -> Path:
        return Path(self.directory)
