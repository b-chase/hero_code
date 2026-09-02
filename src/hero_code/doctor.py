"""`hc doctor` diagnostics.

Phase 4 covers the prime_agent integration: the version pin (D8), the four
internal prime-agent behaviors HC depends on, and the end-to-end health of a
session's generated extension plus its hc-tool bridge (D4).

Checks are cheap and side-effect free by design: no model calls, no session
mutation, and nothing that kills or restarts an agent.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, Iterable

from .config import prime_agent_daemon_socket
from .harness import PRIME_AGENT_COMMAND, PRIME_AGENT_PINNED_VERSION
from .prime_agent_ext import REGISTERED_TOOLS, extension_path
from .state import StateStore

OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    detail: str


def _run(argv: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        return 127, f"{argv[0]} not found on PATH"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]} timed out after {timeout}s"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def check_prime_agent_version() -> CheckResult:
    """D8: HC depends on internal behaviors, so the version is pinned."""
    if shutil.which(PRIME_AGENT_COMMAND) is None:
        return CheckResult(
            "prime-agent installed", WARN, "not on PATH; prime_agent sessions cannot launch"
        )
    code, out = _run([PRIME_AGENT_COMMAND, "--version"])
    if code != 0:
        return CheckResult("prime-agent installed", FAIL, out.strip()[:200])
    found = out.strip().splitlines()[0].strip() if out.strip() else "?"
    if found != PRIME_AGENT_PINNED_VERSION:
        return CheckResult(
            "prime-agent version",
            WARN,
            f"found {found}, pinned {PRIME_AGENT_PINNED_VERSION}; "
            "re-verify the four behaviors below before trusting them",
        )
    return CheckResult("prime-agent version", OK, found)


# The launch flags HC emits. Losing any of these silently changes behavior.
_REQUIRED_FLAGS = (
    "--resume",
    "--extension",
    "--daemon-socket",
    "--append-system-prompt",
    "--cwd",
    "--provider",
    "--model",
)


def check_prime_agent_cli_surface() -> CheckResult:
    """Behaviors 1-2: session-path dictation and per-run extension forwarding."""
    if shutil.which(PRIME_AGENT_COMMAND) is None:
        return CheckResult("prime-agent flags", WARN, "prime-agent not installed")
    code, out = _run([PRIME_AGENT_COMMAND, "--help"])
    if code != 0:
        return CheckResult("prime-agent flags", FAIL, out.strip()[:200])
    missing = [flag for flag in _REQUIRED_FLAGS if flag not in out]
    if missing:
        return CheckResult(
            "prime-agent flags", FAIL, f"missing from --help: {', '.join(missing)}"
        )
    return CheckResult("prime-agent flags", OK, f"all {len(_REQUIRED_FLAGS)} present")


# Fields HC reads from `prime-agent list --json` for delivery and idle checks.
_REQUIRED_LIST_FIELDS = ("sessionId", "cwd", "isStreaming", "isCompacting")


def check_prime_agent_list_fields() -> CheckResult:
    """Behaviors 3-4: send/idle classification reads these field names."""
    if shutil.which(PRIME_AGENT_COMMAND) is None:
        return CheckResult("prime-agent list --json", WARN, "prime-agent not installed")
    code, out = _run([PRIME_AGENT_COMMAND, "list", "--json"], timeout=30)
    if code != 0:
        return CheckResult("prime-agent list --json", WARN, out.strip()[:160])
    try:
        # Decode the first JSON value only: prime-agent can append process
        # warnings to stderr, which _run() concatenates after stdout's payload.
        text = out[out.index("{"):] if "{" in out else ""
        payload, _ = json.JSONDecoder().raw_decode(text) if text else ({}, 0)
    except (ValueError, json.JSONDecodeError) as exc:
        return CheckResult("prime-agent list --json", FAIL, f"unparseable: {exc}")
    sessions = payload.get("sessions") or []
    if not sessions:
        return CheckResult(
            "prime-agent list --json", WARN, "no sessions running; field names unverified"
        )
    missing = [f for f in _REQUIRED_LIST_FIELDS if f not in sessions[0]]
    if missing:
        return CheckResult(
            "prime-agent list --json", FAIL, f"missing fields: {', '.join(missing)}"
        )
    return CheckResult("prime-agent list --json", OK, f"{len(sessions)} session(s), fields present")


def check_hc_tool_bridge() -> CheckResult:
    """D4 (corrected target): a loaded extension with a broken bridge fails silently.

    An `-e` extension that cannot parse is fatal and loud, but one that loads
    while `hc-tool` is missing or broken leaves every tool present and every
    call returning an error string. That is the silent failure worth probing.
    """
    if shutil.which("hc-tool") is None:
        return CheckResult(
            "hc-tool bridge", FAIL, "hc-tool not on PATH; every registered tool would fail"
        )
    identity = json.dumps({
        "HC_AGENT_NAME": "hc-doctor",
        "HC_AGENT_NUMBER": "0",
        "HC_AGENT_HARNESS": "prime_agent",
    })
    code, out = _run(["hc-tool", "whoami", "--identity", identity])
    if code != 0:
        return CheckResult("hc-tool bridge", FAIL, out.strip()[:200])
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return CheckResult("hc-tool bridge", FAIL, f"non-JSON output: {out.strip()[:120]}")
    if payload.get("name") != "hc-doctor":
        return CheckResult(
            "hc-tool bridge", FAIL, "identity payload did not reach the tool"
        )
    return CheckResult("hc-tool bridge", OK, f"{len(REGISTERED_TOOLS)} registered tools reachable")


def check_prime_agent_extensions(store: StateStore) -> Iterable[CheckResult]:
    """D4: every live prime_agent session needs an intact, private extension."""
    sessions = [s for s in store.all() if s.harness == "prime_agent"]
    if not sessions:
        yield CheckResult("prime_agent extensions", OK, "no prime_agent sessions")
        return
    for session in sessions:
        path = extension_path(session)
        label = f"prime_agent extension ({session.name})"
        if not path.exists():
            yield CheckResult(label, FAIL, f"missing: {path}; relaunch to regenerate")
            continue
        mode = path.stat().st_mode & 0o777
        if mode != 0o600:
            yield CheckResult(
                label, FAIL, f"mode {oct(mode)}, expected 0o600 (D6: it is executable code)"
            )
            continue
        body = path.read_text()
        if session.name not in body:
            yield CheckResult(label, FAIL, "identity does not match the session; relaunch")
            continue
        # D4: the generated extension is executable TypeScript loaded into
        # prime-agent. A syntax error there is fatal at load; a semantic one
        # only surfaces on call. `node --check` silently skips ESM files (it
        # returns 0 regardless of content when the file has an `import`), so
        # validate by actually stripping TS types — that throws on invalid syntax
        # without executing the module. Only runs when node is available;
        # absence is non-fatal (downgrade to a missing check note).
        if shutil.which("node") is not None:
            code, out = _run(_node_strip_types_cmd(str(path)))
            if code != 0:
                yield CheckResult(
                    f"{label} syntax", FAIL, f"invalid TypeScript extension: {out.strip()[:200]}"
                )
                continue
        yield CheckResult(label, OK, str(path))


_NODE_STRIP_TYPES_SRC = (
    "try{"
    "require('node:module').stripTypeScriptTypes("
    "require('node:fs').readFileSync(process.argv[1],'utf8')"
    ");"
    "}catch(e){console.error(e.message);process.exit(1)}"
)


def _node_strip_types_cmd(path: str) -> list[str]:
    """A node invocation that exits non-zero if `path` has invalid TypeScript.

    Uses module.stripTypeScriptTypes (Node 22.5+) rather than `node --check`,
    which silently no-ops on ESM files — every generated extension begins with
    an `import type` and would pass `--check` regardless of real syntax errors.
    """
    return ["node", "--experimental-strip-types", "-e", _NODE_STRIP_TYPES_SRC, path]


def check_prime_agent_daemon_socket() -> CheckResult:
    """D1: HC owns a daemon separate from the operator's personal one."""
    socket = prime_agent_daemon_socket()
    if not socket.parent.exists():
        return CheckResult(
            "prime-agent HC daemon", OK, f"{socket} (not yet created; starts on first launch)"
        )
    mode = socket.parent.stat().st_mode & 0o777
    if mode & 0o077:
        return CheckResult(
            "prime-agent HC daemon", WARN, f"{socket.parent} is group/other accessible ({oct(mode)})"
        )
    return CheckResult("prime-agent HC daemon", OK, str(socket))


# Matches the `hc-mcp` console-script basename in /proc/<pid>/cmdline.
_HC_MCP_CMDLINE_RE = re.compile(r"(^|/)hc-mcp$")

# Matches a `Pss:` line in smaps_rollup: "Pss:\t2322 kB"
_PSS_LINE_RE = re.compile(r"^Pss:\s*(\d+)\s*kB", re.MULTILINE)


def _iter_pids(proc_root: str) -> list[str]:
    """Integer-named entries in <proc_root>, sorted for deterministic order."""
    try:
        entries = os.listdir(proc_root)
    except FileNotFoundError:
        return []
    return sorted(e for e in entries if e.isdigit())


def _read_pid_cmdline(proc_root: str, pid: str) -> bytes:
    try:
        with open(os.path.join(proc_root, pid, "cmdline"), "rb") as handle:
            return handle.read()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return b""


def _read_pid_ppid(proc_root: str, pid: str) -> int | None:
    """Return the parent pid from /proc/<pid>/status, or None if unreadable."""
    try:
        with open(os.path.join(proc_root, pid, "status"), "r") as handle:
            for line in handle:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return None


def _read_pid_pss_kb(proc_root: str, pid: str) -> int | None:
    """Return Pss in kB from /proc/<pid>/smaps_rollup, or None if unreadable."""
    try:
        with open(os.path.join(proc_root, pid, "smaps_rollup"), "r") as handle:
            text = handle.read()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    match = _PSS_LINE_RE.search(text)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def check_duplicate_hc_mcp_servers(proc_root: str = "/proc") -> CheckResult:
    """Report duplicate `hc-mcp` stdio servers per parent client.

    Reports only — does not kill, reap, or add an idle timeout. The staleness
    is an upstream client (codex) fd leak, not a hero_code bug. See
    wiki/mcp-identity-chunk1-2026-08-07.md.

    Scans <proc_root>/<pid>/cmdline for the `hc-mcp` console script, groups
    by parent pid (PPid from status), and WARNs when any parent has more than
    one child. PSS is attributed to the *excess duplicate* processes only (for
    each parent, everything beyond the first child) — the legitimate single
    child per parent is not part of the leak. Total PSS of the duplicates is
    rendered in MB; if any duplicate pid's smaps_rollup is unreadable, the
    number is still reported but annotated explicitly.
    """
    if not os.path.isdir(proc_root):
        return CheckResult(
            "duplicate hc-mcp servers",
            OK,
            f"proc root {proc_root} not accessible; skipping (non-Linux?)",
        )

    # parent_pid -> list of (child_pid, pss_kb or None)
    by_parent: dict[int, list[tuple[str, int | None]]] = {}

    for pid in _iter_pids(proc_root):
        try:
            cmdline = _read_pid_cmdline(proc_root, pid)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue  # pid exited between listing and reading
        args = [arg.decode("utf-8", "replace") for arg in cmdline.split(b"\x00") if arg]
        if not any(_HC_MCP_CMDLINE_RE.search(arg) for arg in args):
            continue
        # The shared HTTP listener is the same console script but is not a
        # per-client stdio server: exactly one is expected, and counting it
        # would report a duplicate for the transport meant to remove them.
        if "streamable-http" in args:
            continue

        ppid = _read_pid_ppid(proc_root, pid)
        if ppid is None:
            continue  # vanished between cmdline and status reads

        pss = _read_pid_pss_kb(proc_root, pid)
        by_parent.setdefault(ppid, []).append((pid, pss))

    total_servers = sum(len(children) for children in by_parent.values())
    if total_servers == 0:
        return CheckResult(
            "duplicate hc-mcp servers", OK, "no hc-mcp processes found"
        )

    # Excess duplicates: for each parent, every child beyond the first is a
    # duplicate. PSS is attributed to the duplicates only, not the legitimate
    # single child per parent.
    duplicate_pid_pss: list[tuple[str, int | None]] = []
    for children in by_parent.values():
        if len(children) > 1:
            duplicate_pid_pss.extend(children[1:])

    duplicates = len(duplicate_pid_pss)
    if duplicates == 0:
        return CheckResult(
            "duplicate hc-mcp servers", OK, f"{total_servers} hc-mcp server(s), no duplicates"
        )

    # Worst offender: parent with the most children.
    worst_parent, worst_children = max(by_parent.items(), key=lambda kv: len(kv[1]))

    # PSS of the duplicates only, in MB. If any is unreadable, annotate it.
    dup_pss_kb: list[int] = [pss for _, pss in duplicate_pid_pss if pss is not None]
    unreadable_dups = sum(1 for _, pss in duplicate_pid_pss if pss is None)
    if dup_pss_kb:
        pss_mb = sum(dup_pss_kb) / 1024.0
        if unreadable_dups:
            pss_part = f" (~{pss_mb:.1f} MB PSS; {unreadable_dups} of {duplicates} duplicate pids unreadable)"
        else:
            pss_part = f" (~{pss_mb:.1f} MB PSS)"
    else:
        pss_part = " (PSS unreadable for all duplicates)"

    clients_with_duplicates = sum(1 for children in by_parent.values() if len(children) > 1)

    return CheckResult(
        "duplicate hc-mcp servers",
        WARN,
        f"{duplicates} duplicate hc-mcp servers across {clients_with_duplicates} "
        f"client(s), worst parent {worst_parent} has {len(worst_children)}{pss_part}; "
        "upstream client fd leak, not hero_code",
    )


def run_checks(store: StateStore, proc_root: str = "/proc") -> list[CheckResult]:
    results: list[CheckResult] = []
    simple: tuple[Callable[[], CheckResult], ...] = (
        check_prime_agent_version,
        check_prime_agent_cli_surface,
        check_prime_agent_list_fields,
        check_hc_tool_bridge,
        check_prime_agent_daemon_socket,
        lambda: check_duplicate_hc_mcp_servers(proc_root),
    )
    for check in simple:
        results.append(check())
    results.extend(check_prime_agent_extensions(store))
    return results


def format_results(results: list[CheckResult]) -> str:
    symbol = {OK: "ok  ", WARN: "warn", FAIL: "FAIL"}
    width = max((len(r.name) for r in results), default=0)
    lines = [
        f"[{symbol.get(r.status, r.status)}] {r.name.ljust(width)}  {r.detail}"
        for r in results
    ]
    return "\n".join(lines)
