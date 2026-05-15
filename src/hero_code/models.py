from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal


Harness = Literal["codex", "claude", "opencode", "shell"]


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
        local_model = data.get("local_model")
        local_agent = data.get("local_agent")
        return cls(
            number=int(data["number"]),
            name=str(data["name"]),
            harness=data["harness"],
            directory=str(data["directory"]),
            tmux_session=str(data["tmux_session"]),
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
