"""Phase 4: hc doctor diagnostics for the prime_agent integration."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

import pytest

from hero_code import doctor
from hero_code.state import StateStore


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))


def _by_name(results, name):
    return {r.name: r for r in results}[name]


def test_every_check_has_a_valid_status(tmp_path: Path) -> None:
    results = doctor.run_checks(StateStore(tmp_path / "state"))
    assert results
    assert all(r.status in {doctor.OK, doctor.WARN, doctor.FAIL} for r in results)


def test_version_mismatch_is_a_warning_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        doctor, "_run", lambda argv, timeout=20: (0, "9.9.9") if "--version" in argv else (0, "{}")
    )
    result = doctor.check_prime_agent_version()
    assert result.status == doctor.WARN
    assert "9.9.9" in result.detail and doctor.PRIME_AGENT_PINNED_VERSION in result.detail


def test_missing_flag_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(doctor, "_run", lambda argv, timeout=20: (0, "--resume --cwd"))
    result = doctor.check_prime_agent_cli_surface()
    assert result.status == doctor.FAIL
    assert "--daemon-socket" in result.detail


def test_list_fields_missing_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    payload = '{"sessions": [{"id": "x", "cwd": "/tmp"}]}'
    monkeypatch.setattr(doctor, "_run", lambda argv, timeout=20: (0, payload))
    result = doctor.check_prime_agent_list_fields()
    assert result.status == doctor.FAIL
    assert "isStreaming" in result.detail


def test_list_fields_survive_trailing_process_noise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run concatenates stderr onto stdout; a node warning must not break parsing."""
    monkeypatch.setattr(doctor.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    payload = (
        '{"sessions": [{"sessionId": "a", "cwd": "/t", "isStreaming": true,'
        ' "isCompacting": false}]}'
        + chr(10)
        + "Warning: node noise"
        + chr(10)
    )
    monkeypatch.setattr(doctor, "_run", lambda argv, timeout=20: (0, payload))
    assert doctor.check_prime_agent_list_fields().status == doctor.OK


def test_missing_bridge_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda cmd: None if cmd == "hc-tool" else f"/usr/bin/{cmd}")
    assert doctor.check_hc_tool_bridge().status == doctor.FAIL


def test_extension_checks_report_each_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = StateStore(tmp_path / "state")
    session = store.create("hecate", "prime_agent", tmp_path)
    results = list(doctor.check_prime_agent_extensions(store))
    assert results[0].status == doctor.FAIL  # extension not yet generated

    from hero_code.prime_agent_ext import write_extension

    write_extension(session, {"HC_AGENT_NAME": "hecate", "HC_AGENT_NUMBER": "1"})
    results = list(doctor.check_prime_agent_extensions(store))
    assert results[0].status == doctor.OK

    os.chmod(results[0].detail, 0o644)  # group/other-readable executable code
    results = list(doctor.check_prime_agent_extensions(store))
    assert results[0].status == doctor.FAIL
    assert "0o600" in results[0].detail


def test_runtime_dir_is_created_private(tmp_path: Path) -> None:
    from hero_code.config import prime_agent_runtime_dir

    path = prime_agent_runtime_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_run_checks_exit_signal(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    store.create("dave", "prime_agent", tmp_path)  # no extension -> FAIL
    results = doctor.run_checks(store)
    assert any(r.status == doctor.FAIL for r in results)


def test_corrupted_extension_fails_node_syntax_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A broken extension must FAIL the syntax check — not silently pass.

    Regression guard for the node --check no-op bug: `node --check` silently
    skips ESM files (anything with an `import`), returning 0 even on invalid
    syntax. The doctor now strips TS types instead, which throws on bad syntax.
    """
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    store = StateStore(tmp_path / "state")
    session = store.create("hecate", "prime_agent", tmp_path)
    from hero_code.prime_agent_ext import write_extension, extension_path

    path = write_extension(session, {"HC_AGENT_NAME": "hecate", "HC_AGENT_NUMBER": "1"})
    body = path.read_text()
    # Corrupt the syntax: break a TypeBox call so the parser must reject it.
    corrupted = body.replace("Type.Object({})", "Type.Object({}")
    if corrupted == body:
        # Fallback: append an unparseable fragment.
        corrupted = body + "\nfunction oops(a: string {\n"
    path.write_text(corrupted)
    results = list(doctor.check_prime_agent_extensions(store))
    ext_result = next(r for r in results if "extension" in r.name.lower())
    assert ext_result.status == doctor.FAIL
    assert "syntax" in ext_result.name.lower() or "invalid" in ext_result.detail.lower()


# --- Chunk 1: duplicate hc-mcp stdio server detection ---
#
# Tests drive the scan against a fake proc tree (a tmp_path directory with
# per-pid subdirs). The check takes an injectable proc_root so tests never
# shell out to ps or touch the real /proc.
#
# Pid ranges are deliberately DISJOINT: parents live in 1000+, children in
# 2000+. This prevents a child pid from being mistaken for a parent pid —
# the bug helga found where worst[0] returned a child instead of a parent.

_PARENTS_START = 1000
_CHILDREN_START = 2000


def _write_proc_entry(root: Path, pid: str, *, cmdline, ppid: int, pss_kb=None) -> Path:
    """Create a fake /proc/<pid> directory with cmdline, status, smaps_rollup."""
    proc = root / pid
    proc.mkdir(exist_ok=True)
    (proc / "cmdline").write_bytes(cmdline)
    status = f"Name:\thc-mcp\nPPid:\t{ppid}\n"
    (proc / "status").write_text(status)
    if pss_kb is not None:
        (proc / "smaps_rollup").write_text(f"Pss:\t{pss_kb} kB\n")
    return proc


def test_duplicate_hc_mcp_no_instances_is_ok(tmp_path: Path) -> None:
    """No hc-mcp processes at all -> OK, empty tree."""
    result = doctor.check_duplicate_hc_mcp_servers(proc_root=str(tmp_path))
    assert result.status == doctor.OK
    assert "no hc-mcp" in result.detail


def test_duplicate_hc_mcp_one_per_parent_is_ok(tmp_path: Path) -> None:
    """Each parent has exactly one hc-mcp -> OK."""
    # Two different parents (1000, 1001), one child each.
    _write_proc_entry(
        tmp_path, "2000",
        cmdline=b"/venv/bin/python\x00/venv/bin/hc-mcp\x00",
        ppid=1000, pss_kb=1024,
    )
    _write_proc_entry(
        tmp_path, "2001",
        cmdline=b"/venv/bin/python\x00/venv/bin/hc-mcp\x00",
        ppid=1001, pss_kb=1024,
    )
    result = doctor.check_duplicate_hc_mcp_servers(proc_root=str(tmp_path))
    assert result.status == doctor.OK
    assert "no duplicates" in result.detail


def test_duplicate_hc_mcp_ignores_the_shared_http_listener(tmp_path: Path) -> None:
    """The HTTP listener runs the same console script but is not a stdio server.

    Counting it would make the transport whose whole point is collapsing N
    servers into one report itself as a duplicate.
    """
    _write_proc_entry(
        tmp_path, "2000",
        cmdline=b"/venv/bin/python\x00/venv/bin/hc-mcp\x00",
        ppid=1000, pss_kb=1024,
    )
    _write_proc_entry(
        tmp_path, "2001",
        cmdline=b"/venv/bin/python\x00/venv/bin/hc-mcp\x00--transport\x00streamable-http\x00",
        ppid=1000, pss_kb=4096,
    )
    result = doctor.check_duplicate_hc_mcp_servers(proc_root=str(tmp_path))
    assert result.status == doctor.OK
    assert "1 hc-mcp server(s), no duplicates" in result.detail


def test_duplicate_hc_mcp_detects_parent_with_three(tmp_path: Path) -> None:
    """One parent with three hc-mcp children -> WARN with correct count.

    PSS is attributed to duplicates only (2 excess), not all 3 servers.
    """
    parent = 1000
    for pid in ("2000", "2001", "2002"):
        _write_proc_entry(
            tmp_path, pid,
            cmdline=b"/venv/bin/python\x00/venv/bin/hc-mcp\x00",
            ppid=parent, pss_kb=3400,
        )
    result = doctor.check_duplicate_hc_mcp_servers(proc_root=str(tmp_path))
    assert result.status == doctor.WARN
    assert "2 duplicate" in result.detail  # 3 children - 1 expected = 2 duplicates
    assert "6.6" in result.detail  # 2 excess * 3400 kB = 6800 kB = 6.6 MB
    # The total (3 * 3400 = 10200 kB = 9.9 MB) must NOT appear — PSS is for
    # duplicates only, not all servers.
    assert "9.9" not in result.detail


def test_duplicate_hc_mcp_worst_parent_is_a_parent_not_child(tmp_path: Path) -> None:
    """The reported worst parent must be the PPid, not a child pid."""
    parent = 1000
    for pid in ("2000", "2001", "2002"):
        _write_proc_entry(
            tmp_path, pid,
            cmdline=b"/venv/bin/hc-mcp\x00",
            ppid=parent, pss_kb=1000,
        )
    result = doctor.check_duplicate_hc_mcp_servers(proc_root=str(tmp_path))
    assert result.status == doctor.WARN
    assert f"worst parent {parent}" in result.detail
    # No child pid should be reported as the parent.
    assert "worst parent 2000" not in result.detail
    assert "worst parent 2001" not in result.detail
    assert "worst parent 2002" not in result.detail


def test_duplicate_hc_mcp_mixed_pss_attributed_to_excess_only(tmp_path: Path) -> None:
    """Excess-duplicate PSS only; total-of-all must not appear in the detail.

    Fixture: parent 1000 has 3 children (Pss 2048/2048/2048 kB), parents
    1001 and 1002 each have 1 (Pss 1024 kB). Only the 2 excess children
    under 1000 are duplicates (4096 kB = 4.0 MB). The 3 single children
    (1024 kB each, total 3072 kB = 3.0 MB) must NOT contribute.
    """
    # Parent with duplicates.
    for pid in ("2000", "2001", "2002"):
        _write_proc_entry(
            tmp_path, pid,
            cmdline=b"/venv/bin/hc-mcp\x00",
            ppid=1000, pss_kb=2048,
        )
    # Two legitimate single-child parents.
    _write_proc_entry(
        tmp_path, "2003",
        cmdline=b"/venv/bin/hc-mcp\x00",
        ppid=1001, pss_kb=1024,
    )
    _write_proc_entry(
        tmp_path, "2004",
        cmdline=b"/venv/bin/hc-mcp\x00",
        ppid=1002, pss_kb=1024,
    )
    result = doctor.check_duplicate_hc_mcp_servers(proc_root=str(tmp_path))
    assert result.status == doctor.WARN
    assert "2 duplicate" in result.detail  # only 2 excess under parent 1000
    assert "4.0" in result.detail  # 2 * 2048 kB = 4096 kB = 4.0 MB
    # Total of all servers: (3*2048 + 2*1024) kB = 8192 kB = 8.0 MB.
    assert "8.0" not in result.detail
    assert "3.0" not in result.detail
    assert f"worst parent 1000" in result.detail
    assert "1 client" in result.detail  # only parent 1000 has duplicates


def test_duplicate_hc_mcp_skips_pid_that_disappears_mid_scan(tmp_path: Path) -> None:
    """A pid dir removed between listing and reading is skipped, not an error."""
    parent = 1000
    _write_proc_entry(
        tmp_path, "2000",
        cmdline=b"/venv/bin/hc-mcp\x00",
        ppid=parent, pss_kb=1000,
    )
    # This pid's directory exists in the listing but has no cmdline — simulates
    # a process exiting between listing and reading.
    vanished = tmp_path / "2001"
    vanished.mkdir()
    (vanished / "status").write_text("PPid:\t1000\n")
    result = doctor.check_duplicate_hc_mcp_servers(proc_root=str(tmp_path))
    assert result.status == doctor.OK  # only one live hc-mcp, no duplicates


def test_duplicate_hc_mcp_omits_pss_when_smaps_unreadable(tmp_path: Path) -> None:
    """A partially-unreadable duplicate set reports the readable figure + annotation.

    Parent 1000 has 3 children: the first is legitimate, the next two are
    duplicates. One duplicate has PSS (2048 kB), the other has no
    smaps_rollup. The reported figure should be the readable duplicate's PSS
    (2.0 MB) with an explicit '(1 of 2 duplicate pids unreadable)' annotation.
    """
    parent = 1000
    _write_proc_entry(
        tmp_path, "2000",
        cmdline=b"/venv/bin/hc-mcp\x00",
        ppid=parent, pss_kb=1000,  # legitimate first child
    )
    # Duplicate 1: readable.
    _write_proc_entry(
        tmp_path, "2001",
        cmdline=b"/venv/bin/hc-mcp\x00",
        ppid=parent, pss_kb=2048,
    )
    # Duplicate 2: unreadable (no smaps_rollup).
    proc = tmp_path / "2002"
    proc.mkdir()
    (proc / "cmdline").write_bytes(b"/venv/bin/hc-mcp\x00")
    (proc / "status").write_text("PPid:\t1000\n")
    result = doctor.check_duplicate_hc_mcp_servers(proc_root=str(tmp_path))
    assert result.status == doctor.WARN
    assert "2 duplicate" in result.detail
    assert "unreadable" in result.detail
    # 2048 kB = 2.0 MB — the readable duplicate's PSS, not the legitimate child's.
    assert "2.0" in result.detail
    assert "1 of 2 duplicate pids unreadable" in result.detail
