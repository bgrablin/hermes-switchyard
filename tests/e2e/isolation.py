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
import stat
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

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


_SAFE_GIT_PASSTHROUGH_ENV = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")


def _isolated_git_env(
    scratch_home: Path,
    *,
    optional_locks: bool = False,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal Git environment ignoring caller GIT_*, global/system/XDG config, and keys."""
    xdg_dir = scratch_home / "xdg"
    tmp_dir = scratch_home / "tmp"
    scratch_home.mkdir(parents=True, exist_ok=True)
    xdg_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {}
    for key in _SAFE_GIT_PASSTHROUGH_ENV:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.update(
        {
            "HOME": str(scratch_home),
            "USERPROFILE": str(scratch_home),
            "XDG_CONFIG_HOME": str(xdg_dir),
            "TMPDIR": str(tmp_dir),
            "TEMP": str(tmp_dir),
            "TMP": str(tmp_dir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    if not optional_locks:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    if extra:
        env.update(extra)
    return env


def _run_isolated_git(
    repo_root: Path,
    git_args: list[str],
    *,
    scratch_home: Path,
    optional_locks: bool = False,
    disable_signing: bool = False,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``git`` in ``repo_root`` without caller GIT_* overrides, host hooks, or templates."""
    empty_hooks = scratch_home / "empty-hooks"
    empty_template = scratch_home / "empty-template"
    empty_hooks.mkdir(parents=True, exist_ok=True)
    empty_template.mkdir(parents=True, exist_ok=True)
    cmd = [
        "git",
        "-C",
        str(repo_root),
        "-c",
        f"core.hooksPath={empty_hooks}",
        "-c",
        f"init.templateDir={empty_template}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
    ]
    if disable_signing:
        cmd.extend(["-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"])
    cmd.extend(git_args)
    return subprocess.run(
        cmd,
        env=_isolated_git_env(scratch_home, optional_locks=optional_locks, extra=extra_env),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _init_synthetic_git_fixture(repo: Path, scratch_home: Path) -> Path:
    """Create a minimal disposable Git repo with one unsigned commit via write-tree/commit-tree."""
    repo.mkdir(parents=True, exist_ok=True)
    empty_template = scratch_home / "empty-template"
    empty_template.mkdir(parents=True, exist_ok=True)

    init_res = _run_isolated_git(
        repo,
        ["init", "-q", f"--template={empty_template}"],
        scratch_home=scratch_home,
        optional_locks=True,
        disable_signing=True,
    )
    if init_res.returncode != 0:
        raise RuntimeError(f"synthetic git init failed (exit {init_res.returncode})")

    tracked = repo / "tracked-probe.txt"
    tracked.write_text("v0\n", encoding="utf-8")

    add_res = _run_isolated_git(
        repo,
        ["add", "tracked-probe.txt"],
        scratch_home=scratch_home,
        optional_locks=True,
        disable_signing=True,
    )
    if add_res.returncode != 0:
        raise RuntimeError(f"synthetic git add failed (exit {add_res.returncode})")

    tree_res = _run_isolated_git(
        repo,
        ["write-tree"],
        scratch_home=scratch_home,
        optional_locks=True,
        disable_signing=True,
    )
    if tree_res.returncode != 0 or not tree_res.stdout.strip():
        raise RuntimeError(f"synthetic git write-tree failed (exit {tree_res.returncode})")
    tree_sha = tree_res.stdout.strip()

    commit_env = {
        "GIT_AUTHOR_NAME": "Synthetic",
        "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
        "GIT_AUTHOR_DATE": "1700000000 +0000",
        "GIT_COMMITTER_NAME": "Synthetic",
        "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
        "GIT_COMMITTER_DATE": "1700000000 +0000",
    }
    commit_res = _run_isolated_git(
        repo,
        ["commit-tree", tree_sha, "-m", "init"],
        scratch_home=scratch_home,
        optional_locks=True,
        disable_signing=True,
        extra_env=commit_env,
    )
    if commit_res.returncode != 0 or not commit_res.stdout.strip():
        raise RuntimeError(f"synthetic git commit-tree failed (exit {commit_res.returncode})")
    commit_sha = commit_res.stdout.strip()

    ref_res = _run_isolated_git(
        repo,
        ["update-ref", "HEAD", commit_sha],
        scratch_home=scratch_home,
        optional_locks=True,
        disable_signing=True,
    )
    if ref_res.returncode != 0:
        raise RuntimeError(f"synthetic git update-ref failed (exit {ref_res.returncode})")
    return tracked


def git_status_porcelain(repo_root: Path) -> str:
    """Return exact ``git status --porcelain --untracked-files=all`` snapshot hermetically.

    Disregards caller ``GIT_*`` overrides, global/system/XDG config, hooks, and optional
    index locks so real worktree status checks stay read-only and failures remain redacted.
    """
    with tempfile.TemporaryDirectory(prefix="switchyard-e2e-git-status-") as scratch:
        result = _run_isolated_git(
            repo_root,
            ["status", "--porcelain", "--untracked-files=all"],
            scratch_home=Path(scratch).resolve(),
            optional_locks=False,
        )
    if result.returncode != 0:
        raise RuntimeError(f"git status check failed (exit {result.returncode})")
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
    """Disposable Git control proving clean/dirty handling and isolation from caller Git settings."""
    results: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="switchyard-e2e-git-ctrl-") as scratch:
        root = Path(scratch).resolve()
        git_home = root / "isolated-git-home"

        # Synthetic decoy environment: sentinel hook, template hook, fake failing signer,
        # decoy dirty/clean repos, and decoy index (never real user config or keys).
        decoy_home = root / "decoy-home"
        decoy_xdg_git = decoy_home / "xdg" / "git"
        decoy_hooks = root / "decoy-hooks"
        decoy_template_hooks = root / "decoy-template" / "hooks"
        decoy_home.mkdir(parents=True, exist_ok=True)
        decoy_xdg_git.mkdir(parents=True, exist_ok=True)
        decoy_hooks.mkdir(parents=True, exist_ok=True)
        decoy_template_hooks.mkdir(parents=True, exist_ok=True)

        hook_sentinel = root / "hook-sentinel.txt"
        template_sentinel = root / "template-hook-sentinel.txt"
        signer_sentinel = root / "signer-sentinel.txt"

        hook_script = decoy_hooks / "pre-commit"
        hook_script.write_text(f"#!/bin/sh\necho triggered > '{hook_sentinel}'\nexit 1\n", encoding="utf-8")
        template_hook = decoy_template_hooks / "pre-commit"
        template_hook.write_text(f"#!/bin/sh\necho triggered > '{template_sentinel}'\nexit 1\n", encoding="utf-8")
        fake_signer = root / "fake-signer.sh"
        fake_signer.write_text(f"#!/bin/sh\necho triggered > '{signer_sentinel}'\nexit 1\n", encoding="utf-8")
        if os.name == "posix":
            os.chmod(hook_script, 0o755)
            os.chmod(template_hook, 0o755)
            os.chmod(fake_signer, 0o755)

        decoy_gitconfig = (
            f"[core]\n"
            f"    hooksPath = {decoy_hooks.as_posix()}\n"
            f"[init]\n"
            f"    templateDir = {(root / 'decoy-template').as_posix()}\n"
            f"[commit]\n"
            f"    gpgsign = true\n"
            f"[gpg]\n"
            f"    program = {fake_signer.as_posix()}\n"
        )
        (decoy_home / ".gitconfig").write_text(decoy_gitconfig, encoding="utf-8")
        (decoy_xdg_git / "config").write_text(decoy_gitconfig, encoding="utf-8")

        decoy_dirty = root / "decoy-dirty"
        _init_synthetic_git_fixture(decoy_dirty, git_home)
        (decoy_dirty / "decoy-untracked.txt").write_text("decoy-dirty\n", encoding="utf-8")

        decoy_clean = root / "decoy-clean"
        _init_synthetic_git_fixture(decoy_clean, git_home)

        decoy_index = root / "decoy-broken-index"
        decoy_index.write_bytes(b"NOT_A_VALID_GIT_INDEX")

        poisoned_dirty_env = {
            "HOME": str(decoy_home),
            "USERPROFILE": str(decoy_home),
            "XDG_CONFIG_HOME": str(decoy_home / "xdg"),
            "GIT_DIR": str(decoy_dirty / ".git"),
            "GIT_WORK_TREE": str(decoy_dirty),
            "GIT_INDEX_FILE": str(decoy_index),
            "GIT_CONFIG_GLOBAL": str(decoy_home / ".gitconfig"),
            "GIT_CONFIG_SYSTEM": str(decoy_home / ".gitconfig"),
            "GIT_CONFIG_PARAMETERS": (
                f"'commit.gpgsign=true' 'core.hooksPath={decoy_hooks.as_posix()}' "
                f"'gpg.program={fake_signer.as_posix()}'"
            ),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "commit.gpgsign",
            "GIT_CONFIG_VALUE_0": "true",
            "GIT_TEMPLATE_DIR": str(root / "decoy-template"),
        }

        repo = root / "repo"
        with mock.patch.dict(os.environ, poisoned_dirty_env, clear=False):
            tracked = _init_synthetic_git_fixture(repo, git_home)
            assert_clean_worktree(repo, phase="baseline")
            results["clean_baseline_accepted"] = True
            results["git_env_redirect_ignored"] = True

        poisoned_clean_env = {
            **poisoned_dirty_env,
            "GIT_DIR": str(decoy_clean / ".git"),
            "GIT_WORK_TREE": str(decoy_clean),
        }
        with mock.patch.dict(os.environ, poisoned_clean_env, clear=False):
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

        if hook_sentinel.exists() or template_sentinel.exists() or signer_sentinel.exists():
            raise AssertionError(
                "isolated Git control triggered synthetic external hook or signing program"
            )
        results["external_hooks_and_signer_not_executed"] = True

        not_a_repo = root / "not-a-git-repo-probe"
        not_a_repo.mkdir(parents=True, exist_ok=True)
        try:
            git_status_porcelain(not_a_repo)
        except RuntimeError as exc:
            err_text = str(exc)
            if "not-a-git-repo-probe" in err_text or str(root) in err_text:
                raise AssertionError("git status failure disclosed repository path") from exc
            results["git_status_failure_redacted"] = True
        else:
            raise AssertionError("git_status_porcelain did not fail closed on non-repo directory")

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
    on any inaccessible directory, ``lstat`` error, or unreadable regular file, and never
    traverses symlinks or opens special files.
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
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)

    try:
        root_stat = os.lstat(workspace)
    except OSError as exc:
        raise RuntimeError(
            f"failed to stat workspace directory for leaks: . ({type(exc).__name__})"
        ) from None
    if not stat.S_ISDIR(root_stat.st_mode):
        raise RuntimeError("failed to scan workspace directory for leaks: . (NotADirectoryError)")

    dirs_to_scan: list[Path] = [workspace]
    while dirs_to_scan:
        current_dir = dirs_to_scan.pop()
        rel_dir = (
            "."
            if current_dir == workspace
            else _redact_path_markers(current_dir.relative_to(workspace).as_posix(), needles)
        )
        try:
            with os.scandir(current_dir) as iterator:
                entries = sorted(iterator, key=lambda item: item.name)
        except OSError as exc:
            raise RuntimeError(
                f"failed to scan workspace directory for leaks: {rel_dir} ({type(exc).__name__})"
            ) from None

        subdirs: list[Path] = []
        for entry in entries:
            entry_path = Path(entry.path)
            rel = _redact_path_markers(entry_path.relative_to(workspace).as_posix(), needles)
            try:
                st = os.lstat(entry_path)
            except OSError as exc:
                raise RuntimeError(
                    f"failed to stat workspace artifact for leaks: {rel} ({type(exc).__name__})"
                ) from None

            mode = st.st_mode
            if stat.S_ISLNK(mode):
                continue
            if stat.S_ISDIR(mode):
                subdirs.append(entry_path)
                continue
            if not stat.S_ISREG(mode):
                continue

            remaining = list(encoded)
            fd: int | None = None
            try:
                fd = os.open(entry_path, open_flags)
                fstat_res = os.fstat(fd)
                if not stat.S_ISREG(fstat_res.st_mode):
                    os.close(fd)
                    fd = None
                    continue
                tail = b""
                with os.fdopen(fd, "rb") as handle:
                    fd = None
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
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise RuntimeError(
                    f"failed to scan workspace artifact for leaks: {rel} ({type(exc).__name__})"
                ) from None

        for subdir in reversed(subdirs):
            dirs_to_scan.append(subdir)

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

    Covers chunk-boundary straddles, marker-bearing filename redaction, clean workspaces,
    symlink non-traversal, and root-safe synthetic ``OSError`` fail-closed checks on
    inaccessible directories and ``lstat`` errors.
    """
    results: dict[str, bool] = {}
    marker_pairs = [(label, value) for label, value in probe_markers.items() if isinstance(value, str) and value]
    raw_values = [value for _, value in marker_pairs]
    with tempfile.TemporaryDirectory(prefix="switchyard-e2e-scan-ctrl-") as scratch:
        root = Path(scratch).resolve()
        for index, (label, marker_text) in enumerate(marker_pairs):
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

        # Clean workspace control: benign regular file returns zero hits.
        clean_dir = root / "clean_case"
        clean_dir.mkdir(parents=True, exist_ok=True)
        (clean_dir / "benign.log").write_text("clean synthetic output\n", encoding="utf-8")
        if scan_workspace_for_needles(clean_dir, probe_markers, chunk_bytes=chunk_bytes):
            raise AssertionError("workspace leak scanner reported false positive on clean directory")
        results["clean_workspace_no_hits"] = True

        if marker_pairs:
            first_label, first_marker = marker_pairs[0]

            # Deterministic root-safe control: inaccessible intermediate directory fails closed.
            blocked_root = root / "inaccessible_dir_case"
            blocked_sub = blocked_root / f"blocked-{first_marker}"
            blocked_sub.mkdir(parents=True, exist_ok=True)
            (blocked_sub / "nested.log").write_text("benign\n", encoding="utf-8")
            real_scandir = os.scandir

            def _failing_scandir(path: Any = ".") -> Any:
                if Path(path).resolve() == blocked_sub:
                    raise PermissionError(13, "synthetic permission denied")
                return real_scandir(path)

            with mock.patch("os.scandir", side_effect=_failing_scandir):
                try:
                    scan_workspace_for_needles(blocked_root, probe_markers, chunk_bytes=chunk_bytes)
                except RuntimeError as exc:
                    err_text = str(exc)
                    if f"blocked-[REDACTED:{first_label}]" not in err_text:
                        raise AssertionError(
                            "inaccessible-directory error did not include expected redacted path"
                        ) from exc
                    for raw in raw_values:
                        if raw in err_text:
                            raise AssertionError("inaccessible-directory error leaked raw marker value") from exc
                    results["inaccessible_dir_fails_closed"] = True
                else:
                    raise AssertionError("workspace leak scanner did not fail closed on inaccessible directory")

            # Deterministic root-safe control: lstat error fails closed with redacted path.
            stat_root = root / "stat_error_case"
            stat_root.mkdir(parents=True, exist_ok=True)
            stat_target = stat_root / f"statfail-{first_marker}.log"
            stat_target.write_text("benign\n", encoding="utf-8")
            real_lstat = os.lstat

            def _failing_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if Path(path) == stat_target:
                    raise OSError(5, "synthetic stat failure")
                return real_lstat(path, *args, **kwargs)

            with mock.patch("os.lstat", side_effect=_failing_lstat):
                try:
                    scan_workspace_for_needles(stat_root, probe_markers, chunk_bytes=chunk_bytes)
                except RuntimeError as exc:
                    err_text = str(exc)
                    if f"statfail-[REDACTED:{first_label}].log" not in err_text:
                        raise AssertionError("lstat error did not include expected redacted path") from exc
                    for raw in raw_values:
                        if raw in err_text:
                            raise AssertionError("lstat error leaked raw marker value") from exc
                    results["stat_error_fails_closed"] = True
                else:
                    raise AssertionError("workspace leak scanner did not fail closed on lstat error")

            # Symlink non-traversal control: symlinked outside file/dir are never followed or read.
            outside_dir = root / "symlink_outside"
            outside_dir.mkdir(parents=True, exist_ok=True)
            outside_file = outside_dir / "outside.log"
            outside_file.write_text(f"outside {first_marker}\n", encoding="utf-8")
            sym_root = root / "symlink_case"
            sym_root.mkdir(parents=True, exist_ok=True)
            try:
                (sym_root / "link-file.log").symlink_to(outside_file)
                (sym_root / "link-dir").symlink_to(outside_dir, target_is_directory=True)
                sym_hits = scan_workspace_for_needles(sym_root, probe_markers, chunk_bytes=chunk_bytes)
            except OSError:
                if os.name == "posix":
                    raise
                # Windows environments without symlink privileges: exercise S_IFLNK via lstat mock.
                synthetic_link = sym_root / "synthetic-link.log"
                synthetic_link.write_text(f"should-not-read {first_marker}\n", encoding="utf-8")
                real_stat_result = os.lstat(synthetic_link)
                fake_lnk_mode = stat.S_IFLNK | 0o777
                fake_stat = os.stat_result((fake_lnk_mode,) + tuple(real_stat_result)[1:])

                def _symlink_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
                    if Path(path) == synthetic_link:
                        return fake_stat
                    return real_lstat(path, *args, **kwargs)

                with mock.patch("os.lstat", side_effect=_symlink_lstat):
                    sym_hits = scan_workspace_for_needles(sym_root, probe_markers, chunk_bytes=chunk_bytes)
            if sym_hits:
                raise AssertionError("workspace leak scanner traversed or read a symlink target")
            results["symlinks_not_traversed"] = True

    return results
