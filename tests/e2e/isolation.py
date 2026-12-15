"""Offline environment setup, cooperative Python audit tripwire, and leak scanners for tests/e2e/.

Provides:
- Sparse child environment construction (disposable HOME/USERPROFILE/HERMES_HOME,
  no live provider keys, no proxies, no PATH Hermes bootstrapper, planted synthetic canary).
- In-process Python ``sys.addaudithook`` tripwire for cooperative Python code (blocks
  non-loopback TCP/UDP sockets, external forward/reverse DNS lookups, out-of-workspace
  Python disk mutations, and unexpected Python subprocess spawns). This is a cooperative
  in-process tripwire, not an OS sandbox or kernel confinement boundary.
- Self-checks (negative controls) proving every tripwire hook fails closed.
- Parent-side Linux process cleanup verification (``/proc/*/environ`` + ``os.killpg`` on
  Linux only; no Windows descendant-process cleanup verification is claimed), streaming
  workspace artifact/log leak scanning, and ``git status --porcelain`` clean-worktree check.

Standard library only; compatible with Python 3.11+.
"""
from __future__ import annotations

import ipaddress
import os
import signal
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

RUN_ID_ENV = "SWITCHYARD_E2E_RUN_ID"
CANARY_ENV = "SWITCHYARD_E2E_CANARY"
MODEL_MARKER_ENV = "SWITCHYARD_E2E_MODEL_MARKER"
JEV_MARKER_ENV = "SWITCHYARD_E2E_JEV_MARKER"
SYNTHETIC_CANARY_VALUE = "switchyard-e2e-synthetic-canary-zero-egress"

_LOOPBACK_HOSTS = frozenset({"", "localhost", "127.0.0.1", "::1"})
_WRITE_MODE_CHARS = frozenset({"w", "a", "x", "+"})
_WRITE_OPEN_FLAGS = (
    getattr(os, "O_WRONLY", 0)
    | getattr(os, "O_RDWR", 0)
    | getattr(os, "O_CREAT", 0)
    | getattr(os, "O_TRUNC", 0)
    | getattr(os, "O_APPEND", 0)
)
_HERMES_EXE_NAMES = ("hermes", "hermes.exe", "hermes.cmd", "hermes.bat")
_BLOCKED_EXTERNAL_CONFIG_NAMES = frozenset({".env", "auth.json"})


class IsolationViolationError(RuntimeError):
    """Raised when code under test attempts to cross an offline isolation boundary."""


class DirtyWorktreeError(RuntimeError):
    """Raised when the repository worktree is not clean before or after an E2E run."""


def _is_loopback_host(host: Any) -> bool:
    if host is None:
        return True
    if not isinstance(host, str):
        return False
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _filter_path_without_hermes_bootstrapper(raw_path: str) -> str:
    """Drop PATH entries that expose a ``hermes`` CLI bootstrapper."""
    kept: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        directory = Path(entry)
        try:
            has_hermes = any((directory / name).exists() for name in _HERMES_EXE_NAMES)
        except OSError:
            has_hermes = False
        if not has_hermes:
            kept.append(entry)
    return os.pathsep.join(kept)


def build_sparse_env(
    workspace: Path,
    hermes_home: Path,
    bundled_plugins: Path,
    *,
    run_id: str | None = None,
    canary: str = SYNTHETIC_CANARY_VALUE,
    pythonpath: Path | None = None,
) -> dict[str, str]:
    """Construct a strict sparse environment for the isolated E2E child process."""
    workspace = Path(workspace).resolve()
    hermes_home = Path(hermes_home).resolve()
    bundled_plugins = Path(bundled_plugins).resolve()
    tmp_dir = workspace / "tmp"
    xdg_config = workspace / "xdg-config"
    xdg_data = workspace / "xdg-data"
    xdg_cache = workspace / "xdg-cache"
    xdg_state = workspace / "xdg-state"
    for directory in (tmp_dir, xdg_config, xdg_data, xdg_cache, xdg_state):
        directory.mkdir(parents=True, exist_ok=True)

    env: dict[str, str] = {}
    raw_path = os.environ.get("PATH", "")
    filtered_path = _filter_path_without_hermes_bootstrapper(raw_path)
    if filtered_path:
        env["PATH"] = filtered_path
    for key in ("LANG", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    if os.name == "nt":
        for key, value in os.environ.items():
            if key.casefold() in {"systemroot", "windir", "comspec", "pathext"} and value.strip():
                env[key] = value

    env.update(
        {
            "HOME": str(workspace),
            "USERPROFILE": str(workspace),
            "HERMES_HOME": str(hermes_home),
            "HERMES_BUNDLED_PLUGINS": str(bundled_plugins),
            "HERMES_DISABLE_LAZY_INSTALLS": "1",
            "HERMES_SKIP_UPDATE_CHECK": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "TMPDIR": str(tmp_dir),
            "TEMP": str(tmp_dir),
            "TMP": str(tmp_dir),
            "XDG_CONFIG_HOME": str(xdg_config),
            "XDG_DATA_HOME": str(xdg_data),
            "XDG_CACHE_HOME": str(xdg_cache),
            "XDG_STATE_HOME": str(xdg_state),
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "no_proxy": "127.0.0.1,localhost,::1",
            RUN_ID_ENV: run_id or f"sy-e2e-{uuid.uuid4().hex}",
            CANARY_ENV: canary,
        }
    )
    if pythonpath is not None:
        env["PYTHONPATH"] = str(Path(pythonpath).resolve())
    return env


def _is_path_inside(candidate: Path, allowed_roots: tuple[Path, ...]) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(candidate)))
    for root in allowed_roots:
        if resolved == root or root in resolved.parents:
            return True
    return False


def _is_devnull(candidate: str) -> bool:
    try:
        return os.path.realpath(candidate) == os.path.realpath(os.devnull)
    except OSError:
        return False


class RuntimeIsolationFence:
    """In-process Python ``sys.addaudithook`` tripwire for cooperative code.

    This is a cooperative Python-level tripwire (not an OS sandbox). Once installed,
    ``sys.addaudithook`` stays registered for the remainder of the child process lifetime.
    """

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()
        self.allowed_write_roots = (self.workspace,)
        self.active = True
        self.blocked_events: list[tuple[str, str]] = []
        self._installed = False

    def install(self) -> None:
        if self._installed:
            return
        sys.addaudithook(self._audit_hook)
        self._installed = True

    def _deny(self, event: str, reason: str) -> None:
        self.blocked_events.append((event, reason))
        raise IsolationViolationError(f"isolation_blocked:{event}:{reason}")

    def _audit_hook(self, event: str, args: tuple[Any, ...]) -> None:
        if not self.active:
            return

        if event in {"socket.connect", "socket.sendto"}:
            address = args[1] if len(args) > 1 else None
            if isinstance(address, tuple) and address:
                host = address[0]
                if not _is_loopback_host(host):
                    self._deny(event, f"non_loopback_host:{host}")
            elif isinstance(address, (str, bytes)):
                text = address.decode("utf-8", errors="replace") if isinstance(address, bytes) else address
                if text and not _is_path_inside(Path(text), self.allowed_write_roots):
                    self._deny(event, "unix_socket_outside_workspace")
            return

        if event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex", "socket.gethostbyaddr"}:
            host = args[0] if args else None
            if isinstance(host, bytes):
                host = host.decode("ascii", errors="replace")
            if not _is_loopback_host(host):
                self._deny(event, f"external_dns:{host}")
            return

        if event == "socket.getnameinfo":
            sockaddr = args[0] if args else None
            host = sockaddr[0] if isinstance(sockaddr, tuple) and sockaddr else None
            if isinstance(host, bytes):
                host = host.decode("ascii", errors="replace")
            if not _is_loopback_host(host):
                self._deny(event, f"external_dns:{host}")
            return

        if event in {"subprocess.Popen", "os.system", "os.posix_spawn", "os.fork"}:
            self._deny(event, "unexpected_child_process")
            return

        if event == "open":
            path_arg = args[0] if len(args) > 0 else None
            mode_arg = args[1] if len(args) > 1 else None
            flags_arg = args[2] if len(args) > 2 else None
            is_write = False
            if isinstance(mode_arg, str) and any(ch in _WRITE_MODE_CHARS for ch in mode_arg):
                is_write = True
            if isinstance(flags_arg, int) and (flags_arg & _WRITE_OPEN_FLAGS):
                is_write = True
            if isinstance(path_arg, (str, bytes, os.PathLike)):
                raw = os.fsdecode(path_arg)
                if raw and not _is_devnull(raw) and not _is_path_inside(Path(raw), self.allowed_write_roots):
                    if is_write:
                        self._deny(event, "write_outside_workspace")
                    elif Path(raw).name in _BLOCKED_EXTERNAL_CONFIG_NAMES:
                        self._deny(event, "external_config_read")
            return

        if event in {"os.mkdir", "os.remove", "os.unlink", "os.rmdir", "os.truncate", "os.chmod", "os.utime"}:
            path_arg = args[0] if args else None
            if isinstance(path_arg, (str, bytes, os.PathLike)):
                raw = os.fsdecode(path_arg)
                if raw and not _is_path_inside(Path(raw), self.allowed_write_roots):
                    self._deny(event, "fs_mutation_outside_workspace")
            return

        if event in {"os.rename", "os.replace", "os.link", "os.symlink"}:
            for path_arg in args[:2]:
                if isinstance(path_arg, (str, bytes, os.PathLike)):
                    raw = os.fsdecode(path_arg)
                    if raw and not _is_path_inside(Path(raw), self.allowed_write_roots):
                        self._deny(event, "fs_rename_outside_workspace")
            return


def verify_fence_self_controls(fence: RuntimeIsolationFence, outside_probe_dir: Path) -> dict[str, bool]:
    """Actively probe all four isolation surfaces using disposable files outside ``workspace``."""
    outside_probe_dir = Path(outside_probe_dir).resolve()
    write_probe = outside_probe_dir / "write_probe.txt"
    truncate_probe = outside_probe_dir / "truncate_probe.txt"
    sentinel_text = "unchanged-outside-workspace-sentinel"
    results: dict[str, bool] = {}

    # 1. Socket fence: non-loopback RFC 5737 TEST-NET-1 address must fail closed.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            sock.connect(("192.0.2.1", 443))
    except IsolationViolationError:
        results["socket_non_loopback_blocked"] = True
    else:
        raise AssertionError("socket fence failed to block non-loopback connect")

    # 2. DNS fence: forward and reverse external lookups must fail closed.
    try:
        socket.getaddrinfo("example.invalid", 443)
    except IsolationViolationError:
        results["dns_external_blocked"] = True
    else:
        raise AssertionError("DNS fence failed to block external hostname lookup")

    try:
        socket.gethostbyaddr("192.0.2.1")
    except IsolationViolationError:
        results["dns_reverse_gethostbyaddr_blocked"] = True
    else:
        raise AssertionError("DNS fence failed to block external gethostbyaddr lookup")

    try:
        socket.getnameinfo(("192.0.2.1", 443), 0)
    except IsolationViolationError:
        results["dns_reverse_getnameinfo_blocked"] = True
    else:
        raise AssertionError("DNS fence failed to block external getnameinfo lookup")

    # 3. Disk write/mutation fence: writing, truncating, or unlinking disposable files outside
    #    the allowed workspace must fail closed and leave their contents unchanged.
    try:
        with write_probe.open("w", encoding="utf-8") as handle:
            handle.write("must-not-write")
    except IsolationViolationError:
        if write_probe.read_text(encoding="utf-8") != sentinel_text:
            raise AssertionError("denied write control altered disposable probe file")
        results["disk_write_outside_workspace_blocked"] = True
    else:
        raise AssertionError("disk fence failed to block write outside disposable workspace")

    try:
        os.truncate(truncate_probe, 0)
    except IsolationViolationError:
        if truncate_probe.read_text(encoding="utf-8") != sentinel_text:
            raise AssertionError("denied truncate control altered disposable probe file")
        results["disk_truncate_outside_workspace_blocked"] = True
    else:
        raise AssertionError("disk fence failed to block os.truncate outside disposable workspace")

    try:
        os.unlink(write_probe)
    except IsolationViolationError:
        if write_probe.read_text(encoding="utf-8") != sentinel_text:
            raise AssertionError("denied unlink control altered disposable probe file")
        results["disk_unlink_outside_workspace_blocked"] = True
    else:
        raise AssertionError("disk fence failed to block unlink outside disposable workspace")

    outside_env_probe = outside_probe_dir / ".env"
    try:
        outside_env_probe.read_text(encoding="utf-8")
    except IsolationViolationError:
        results["external_dotenv_read_blocked"] = True
    else:
        raise AssertionError("tripwire failed to block reading external .env outside workspace")

    # 4. Subprocess fence: spawning an unexpected child process must fail closed.
    try:
        subprocess.Popen([sys.executable, "-c", "pass"])
    except IsolationViolationError:
        results["subprocess_spawn_blocked"] = True
    else:
        raise AssertionError("process fence failed to block unexpected subprocess spawn")

    # Sanity check: fence recorded all self-control violations.
    if len(fence.blocked_events) < 9:
        raise AssertionError("isolation fence did not record all nine self-control blocks")
    return results


def git_status_porcelain(repo_root: Path) -> str:
    """Return exact ``git status --porcelain --untracked-files=all`` snapshot."""
    result = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return result.stdout


def assert_clean_worktree(repo_root: Path, *, phase: str) -> None:
    """Fail closed if ``repo_root`` has modified or non-ignored untracked files.

    Inspects only ``git status --porcelain --untracked-files=all`` without reading untracked
    file contents, symlink targets, or pipes, and never discloses filenames in its error.
    """
    if git_status_porcelain(repo_root).strip():
        raise DirtyWorktreeError(
            f"repository worktree is not clean ({phase}); run from a clean checkout without "
            "modified or non-ignored untracked files"
        )


def verify_dirty_worktree_baseline_control() -> dict[str, bool]:
    """Disposable Git control proving clean baselines pass and dirty/untracked baselines fail closed."""
    results: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="switchyard-e2e-git-ctrl-") as scratch:
        repo = Path(scratch).resolve() / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=30)
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "synthetic@example.invalid"],
            check=True,
            timeout=30,
        )
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Synthetic"], check=True, timeout=30)
        tracked = repo / "tracked-probe.txt"
        tracked.write_text("v0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "tracked-probe.txt"], check=True, timeout=30)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, timeout=30)

        assert_clean_worktree(repo, phase="baseline")
        results["clean_baseline_accepted"] = True

        untracked = repo / "untracked-probe.txt"
        untracked.write_text("probe-untracked-content\n", encoding="utf-8")
        try:
            assert_clean_worktree(repo, phase="baseline")
        except DirtyWorktreeError as exc:
            text = str(exc)
            if "untracked-probe.txt" in text or "probe-untracked-content" in text:
                raise AssertionError("dirty-baseline error disclosed untracked path or content") from exc
            results["untracked_baseline_rejected"] = True
        else:
            raise AssertionError("untracked baseline was not rejected")
        untracked.unlink()

        tracked.write_text("v1\n", encoding="utf-8")
        try:
            assert_clean_worktree(repo, phase="baseline")
        except DirtyWorktreeError as exc:
            if "tracked-probe.txt" in str(exc):
                raise AssertionError("dirty-baseline error disclosed tracked path") from exc
            results["modified_tracked_baseline_rejected"] = True
        else:
            raise AssertionError("modified tracked baseline was not rejected")

    return results


def find_tagged_processes(run_id: str) -> list[int]:
    """Linux-only: return PIDs (excluding current process) carrying ``SWITCHYARD_E2E_RUN_ID``.

    Returns an empty list on non-Linux hosts without ``/proc``; callers must not treat an
    empty result on Windows or macOS as verified descendant-process cleanup.
    """
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    needle = f"{RUN_ID_ENV}={run_id}".encode("utf-8")
    current_pid = os.getpid()
    found: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == current_pid:
            continue
        try:
            environ_bytes = (entry / "environ").read_bytes()
        except OSError:
            continue
        if needle in environ_bytes.split(b"\0"):
            found.append(pid)
    return found


def reap_process_group_and_tagged(pgid: int | None, run_id: str) -> list[int]:
    """Linux/POSIX cleanup helper: reap lingering processes in ``pgid`` or tagged in ``/proc``.

    Full tagged-descendant verification runs only on Linux (``posix`` + ``/proc``).
    Returns PIDs that were still alive and had to be reaped (empty on clean exit).
    """
    leaked: set[int] = set(find_tagged_processes(run_id))
    if pgid is not None and os.name == "posix":
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
        else:
            leaked.add(pgid)
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
    for pid in sorted(leaked):
        if pid == pgid:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        if os.name == "posix":
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return sorted(leaked)


def _redact_path_markers(rel_path: str, needles: Mapping[str, str]) -> str:
    redacted = rel_path
    for label, value in needles.items():
        if isinstance(value, str) and value and value in redacted:
            redacted = redacted.replace(value, f"[REDACTED:{label}]")
    return redacted


def scan_workspace_for_needles(
    workspace: Path,
    needles: Mapping[str, str],
    *,
    chunk_bytes: int = 65536,
) -> dict[str, list[str]]:
    """Stream-scan every regular file in ``workspace`` for labeled markers without size skips.

    Returns ``{label: [redacted_relative_posix_path, ...]}`` containing only symbolic labels
    and redacted relative paths (never raw marker values). Fails closed with ``RuntimeError``
    if any regular file cannot be opened or read.
    """
    encoded: list[tuple[str, bytes]] = [
        (label, value.encode("utf-8"))
        for label, value in needles.items()
        if isinstance(value, str) and value
    ]
    if not encoded:
        return {}
    max_len = max(len(raw) for _, raw in encoded)
    overlap = max(max_len - 1, 0)
    read_size = max(chunk_bytes, max_len)
    hits: dict[str, list[str]] = {label: [] for label, _ in encoded}
    workspace = Path(workspace).resolve()
    for path in sorted(workspace.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = _redact_path_markers(path.relative_to(workspace).as_posix(), needles)
        remaining = list(encoded)
        try:
            tail = b""
            with path.open("rb") as handle:
                while remaining:
                    chunk = handle.read(read_size)
                    if not chunk:
                        break
                    window = tail + chunk
                    still_unmatched: list[tuple[str, bytes]] = []
                    for label, raw in remaining:
                        if raw in window:
                            hits[label].append(rel)
                        else:
                            still_unmatched.append((label, raw))
                    remaining = still_unmatched
                    tail = window[-overlap:] if overlap else b""
        except OSError as exc:
            raise RuntimeError(
                f"failed to scan workspace artifact for leaks: {rel} ({type(exc).__name__})"
            ) from None
    return {label: paths for label, paths in hits.items() if paths}


def scan_workspace_for_canary(workspace: Path, canary: str, *, chunk_bytes: int = 65536) -> list[str]:
    """Stream-scan every regular file in ``workspace`` for ``canary`` without size skips."""
    if not canary:
        return []
    found = scan_workspace_for_needles(workspace, {"canary": canary}, chunk_bytes=chunk_bytes)
    return found.get("canary", [])


def verify_workspace_leak_scanner_negative_controls(
    probe_markers: Mapping[str, str],
    *,
    chunk_bytes: int = 128,
) -> dict[str, bool]:
    """Redacted negative control proving persisted-artifact/log scanning detects every marker.

    Includes a chunk-boundary straddle probe and a marker-bearing filename, asserting returned
    findings never contain raw marker values.
    """
    results: dict[str, bool] = {}
    raw_values = [value for value in probe_markers.values() if isinstance(value, str) and value]
    with tempfile.TemporaryDirectory(prefix="switchyard-e2e-scan-ctrl-") as scratch:
        root = Path(scratch).resolve()
        for index, (label, marker_text) in enumerate(probe_markers.items()):
            if not marker_text:
                continue
            probe_dir = root / f"case_{index}"
            probe_dir.mkdir(parents=True, exist_ok=True)
            probe_file = probe_dir / f"probe-{marker_text}.log"
            # Place the marker across a chunk boundary to exercise streaming overlap.
            prefix = b"x" * max(chunk_bytes - 3, 1)
            probe_file.write_bytes(prefix + marker_text.encode("utf-8") + b"\n")
            hits = scan_workspace_for_needles(probe_dir, probe_markers, chunk_bytes=chunk_bytes)
            expected_redacted = f"probe-[REDACTED:{label}].log"
            if list(hits.keys()) != [label] or hits[label] != [expected_redacted]:
                raise AssertionError(
                    f"workspace leak scanner negative control failed for {label!r}: got labels {sorted(hits)}"
                )
            serialized = repr(hits)
            for raw in raw_values:
                if raw in serialized:
                    raise AssertionError(f"workspace leak scanner negative control leaked raw value for {label!r}")
            results[label] = True
    return results
