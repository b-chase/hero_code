"""Packaged hc skills, served over MCP.

A skill is a Markdown instruction set with YAML frontmatter, shipped as package
data under ``skills/<name>/SKILL.md``. Skills are reachable two ways so every
harness can get at them:

- as an MCP *prompt* (``hc-mcp`` exposes one per skill), which is the correct
  primitive for a user-invoked instruction template and surfaces as a slash
  command in clients that support it; and
- as the ``skill`` tool, because prime_agent reaches hc through the
  ``hc-tool`` bridge, which dispatches tools by name and has no prompt surface.

Skills are read from disk on demand rather than cached at import: they are
small, and editing one during development should not require a daemon restart.
"""

from __future__ import annotations

from pathlib import Path

SKILLS_DIR = Path(__file__).parent / "skills"


def available() -> list[str]:
    """Return every packaged skill name, sorted."""
    if not SKILLS_DIR.is_dir():
        return []
    return sorted(
        entry.name
        for entry in SKILLS_DIR.iterdir()
        if entry.is_dir() and (entry / "SKILL.md").is_file()
    )


def describe(name: str) -> str:
    """Return a skill's one-line description from its frontmatter.

    Falls back to the empty string only when the frontmatter genuinely has no
    ``description``; a missing skill raises rather than returning a placeholder.
    """
    body = load(name)
    if not body.startswith("---"):
        return ""
    end = body.find("\n---", 3)
    if end == -1:
        return ""
    for line in body[3:end].splitlines():
        if line.startswith("description:"):
            return line.split(":", 1)[1].strip()
    return ""


def _skill_dir(name: str) -> Path:
    """Resolve a skill directory, refusing any name that escapes SKILLS_DIR."""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise KeyError(f"invalid skill name: {name!r}")
    path = (SKILLS_DIR / name).resolve()
    if path.parent != SKILLS_DIR.resolve():
        raise KeyError(f"invalid skill name: {name!r}")
    return path


def load(name: str, reference: str | None = None) -> str:
    """Return a skill's SKILL.md, or one of its reference documents.

    Raises ``KeyError`` for an unknown skill or reference. Callers get a loud
    failure rather than an empty string, so a typo surfaces immediately instead
    of silently delivering no instructions.
    """
    directory = _skill_dir(name)
    if reference is None:
        target = directory / "SKILL.md"
    else:
        if "/" in reference or "\\" in reference or reference.startswith("."):
            raise KeyError(f"invalid reference: {reference!r}")
        stem = reference[:-3] if reference.endswith(".md") else reference
        target = directory / "references" / f"{stem}.md"
    if not target.is_file():
        known = ", ".join(available()) or "none"
        raise KeyError(
            f"no such skill{'' if reference is None else ' reference'}: "
            f"{name}{'' if reference is None else '/' + reference} "
            f"(available skills: {known})"
        )
    return target.read_text(encoding="utf-8")


def references(name: str) -> list[str]:
    """Return the reference document names bundled with a skill."""
    directory = _skill_dir(name)
    reference_dir = directory / "references"
    if not reference_dir.is_dir():
        return []
    return sorted(path.stem for path in reference_dir.glob("*.md"))
