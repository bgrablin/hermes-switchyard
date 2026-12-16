#!/usr/bin/env python3
"""Thin offline hermetic developer runner for Hermes Switchyard."""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent

_SAFE_PASSTHROUGH_ENV = ("LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TERM")
_WINDOWS_OPTIONAL_ENV = (
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)
_BLOCKED_PATH_PARTS = frozenset({".hermes"})
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_RUFF_REQUIRED_RE = re.compile(r'(?m)^\s*required-version\s*=\s*"==([0-9][0-9.]*)"[ \t\r]*$')
_TEST_SUMMARY_RE = re.compile(
    r"^Collected (\d+) tests; ran (\d+), skipped (\d+), failures (\d+), errors (\d+), "
    r"not run under a skipped setUpClass/setUpModule (\d+)[ \t\r]*$",
    re.M,
)
_LOOPBACK_SCENARIOS = frozenset({
    "two_turn_notice_isolation",
    "abstention_and_no_skill_gate",
    "jev_fault_injection_fail_closed",
    "adaptive_effort_wire_off_and_on",
})
_LOOPBACK_FAILURE_CODES = frozenset({
    "runtime_unavailable", "baseline_dirty", "assertion_failed", "child_failed",
    "timeout", "isolation_leak", "unexpected_error",
})
_SOURCE_DIRS = frozenset({"desktop", "docs", "evaluation", "hermes_switchyard", "scripts", "tests"})
_SOURCE_SUFFIXES = frozenset({".cjs", ".js", ".md", ".mjs", ".ps1", ".py", ".sh"})

FAILURE_REASONS = frozenset(
    {
        "missing_repo_pins",
        "not_venv_interpreter",
        "missing_venv_hermes_cli",
        "missing_windows_system_root",
        "missing_offline_pinned_ruff",
        "missing_hermes_runtime",
        "python_version_out_of_range",
        "missing_upstream_checkout",
        "hermes_sha_unverified",
        "hermes_sha_mismatch",
        "missing_fixture_skill",
        "preflight_failed",
        "source_snapshot_failed",
        "step_failed",
        "step_timed_out",
        "validate_output_invalid",
        "doctor_check_failed",
        "doctor_output_invalid",
        "loopback_check_failed",
        "loopback_output_invalid",
        "loopback_scenarios_invalid",
        "loopback_teardown_invalid",
        "test_summary_missing",
        "test_summary_invalid",
        "eval_output_invalid",
    } | {f"loopback_{code}" for code in _LOOPBACK_FAILURE_CODES}
)

_PREFLIGHT_SCRIPT = r"""
import importlib.metadata
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

pinned_python, pinned_sha, explicit_upstream = sys.argv[1:4]
expected_home, expected_hermes_home = sys.argv[4:6]

def fail(reason):
    print(json.dumps({"ok": False, "reason": reason}))
    raise SystemExit(2)

try:
    if Path.home().resolve() != Path(expected_home).resolve():
        fail("preflight_failed")
    if Path(os.environ.get("HERMES_HOME", "")).resolve() != Path(expected_hermes_home).resolve():
        fail("preflight_failed")
except OSError:
    fail("preflight_failed")

for forbidden in ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_PAT"):
    if forbidden in os.environ:
        fail("preflight_failed")

try:
    from packaging.specifiers import SpecifierSet
    import hermes_cli
    import hermes_cli.plugins
    import hermes_cli.plugins_manifest
    import hermes_cli.plugin_dev
    import agent.redact
    import agent.secret_scope
    import tools.registry
    import tools.plugin_guard
    import anthropic
    import ruamel.yaml
except Exception:
    fail("missing_hermes_runtime")

py_minor = f"{sys.version_info[0]}.{sys.version_info[1]}"
try:
    if py_minor not in SpecifierSet(pinned_python):
        fail("python_version_out_of_range")
except Exception:
    fail("missing_repo_pins")

upstream = None
if explicit_upstream:
    upstream = Path(explicit_upstream).resolve()
    if not upstream.is_dir():
        fail("missing_upstream_checkout")
else:
    try:
        dist = importlib.metadata.distribution("hermes-agent")
        raw = dist.read_text("direct_url.json")
    except Exception:
        raw = None
    if raw:
        try:
            meta = json.loads(raw)
        except Exception:
            meta = {}
        url = meta.get("url")
        if isinstance(url, str) and url.startswith("file://"):
            parsed = urllib.parse.urlsplit(url)
            raw_path = parsed.path if not parsed.netloc else f"//{parsed.netloc}{parsed.path}"
            upstream = Path(urllib.request.url2pathname(raw_path)).resolve()
    if upstream is None:
        candidate = Path(hermes_cli.__file__).resolve().parents[1]
        if (candidate / ".git").exists():
            upstream = candidate

if upstream is None or not (upstream / ".git").exists():
    fail("hermes_sha_unverified")

try:
    proc = subprocess.run(
        ["git", "-C", str(upstream), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
except Exception:
    fail("hermes_sha_unverified")

actual_sha = proc.stdout.strip()
if len(actual_sha) != 40 or any(ch not in "0123456789abcdef" for ch in actual_sha):
    fail("hermes_sha_unverified")
if actual_sha != pinned_sha:
    fail("hermes_sha_mismatch")

print(json.dumps({
    "ok": True,
    "python_version": ".".join(str(x) for x in sys.version_info[:3]),
    "hermes_sha": actual_sha,
    "upstream_root": str(upstream),
}))
"""


class DevCheckError(RuntimeError):
    """Raised on prerequisite or check failures with a closed-set reason code."""

    def __init__(self, reason: str, *, step: str = "preflight", exit_code: int = 1) -> None:
        """Initialize error with closed-set failure reason, step name, and exit code."""
        if reason not in FAILURE_REASONS:
            raise ValueError(f"Unknown failure reason: {reason!r}")
        super().__init__(reason)
        self.reason = reason
        self.step = step
        self.exit_code = exit_code


class PrerequisiteError(DevCheckError):
    """Raised when the host/runtime prerequisites are missing or mismatched."""

    def __init__(self, reason: str, *, step: str = "preflight") -> None:
        """Initialize prerequisite error defaulting to exit code 2."""
        super().__init__(reason, step=step, exit_code=2)


CommandRunner = Callable[[list[str], Mapping[str, str], Path, float], subprocess.CompletedProcess[str]]


def _default_run_command(
    cmd: list[str], env: Mapping[str, str], cwd: Path, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Execute one subprocess command capturing UTF-8 stdout and stderr."""
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=dict(env),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def read_repo_pins(repo_root: Path) -> tuple[str, str, str]:
    """Read pinned Hermes SHA, Python specifier, and Ruff version from repo files."""
    native_checker = repo_root / "scripts" / "ci" / "check_native_hermes.py"
    ruff_toml = repo_root / "ruff.toml"
    if not native_checker.is_file() or not ruff_toml.is_file():
        raise PrerequisiteError("missing_repo_pins")
    try:
        tree = ast.parse(native_checker.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        raise PrerequisiteError("missing_repo_pins") from exc

    values: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in {"PINNED_HERMES_SHA", "PINNED_HERMES_PYTHON"} and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str):
                    values[name] = node.value.value.strip()

    pinned_sha = values.get("PINNED_HERMES_SHA", "")
    pinned_python = values.get("PINNED_HERMES_PYTHON", "")
    if not _SHA_RE.fullmatch(pinned_sha) or not pinned_python:
        raise PrerequisiteError("missing_repo_pins")

    try:
        ruff_text = ruff_toml.read_text(encoding="utf-8")
    except OSError as exc:
        raise PrerequisiteError("missing_repo_pins") from exc
    ruff_match = _RUFF_REQUIRED_RE.search(ruff_text)
    if ruff_match is None:
        raise PrerequisiteError("missing_repo_pins")
    return pinned_sha, pinned_python, ruff_match.group(1)


def _is_windows() -> bool:
    """Return True when running on Windows."""
    return os.name == "nt"


def resolve_venv_paths(python_executable: str | Path) -> tuple[Path, Path]:
    """Validate a virtual-environment Python and its sibling hermes CLI without following interpreter symlinks."""
    python_exe = Path(os.path.abspath(str(python_executable)))
    if not python_exe.is_file():
        raise PrerequisiteError("not_venv_interpreter")
    bin_dir = python_exe.parent
    if not ((bin_dir.parent / "pyvenv.cfg").is_file() or (bin_dir / "pyvenv.cfg").is_file()):
        raise PrerequisiteError("not_venv_interpreter")

    windows = _is_windows()
    candidates = ("hermes.exe", "hermes.cmd", "hermes") if windows else ("hermes",)
    for name in candidates:
        cli = bin_dir / name
        if cli.is_file() and (windows or os.access(cli, os.X_OK)):
            return python_exe, cli
    raise PrerequisiteError("missing_venv_hermes_cli")


def resolve_uv_cache_dir(
    base_env: Mapping[str, str],
    bin_dir: Path,
    *,
    runner: CommandRunner = _default_run_command,
    cwd: Path = REPO_ROOT,
) -> Path | None:
    """Identify a pre-provisioned UV_CACHE_DIR before HOME is isolated."""
    explicit = base_env.get("UV_CACHE_DIR", "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        return Path(os.path.abspath(candidate)) if candidate.is_dir() else None

    windows = _is_windows()
    uv_names = ("uv.exe", "uv") if windows else ("uv",)
    uv_bin: str | None = None
    for name in uv_names:
        local = bin_dir / name
        if local.is_file() and (windows or os.access(local, os.X_OK)):
            uv_bin = str(local)
            break
    if uv_bin is None:
        uv_bin = shutil.which("uv", path=base_env.get("PATH"))
    if not uv_bin:
        return None

    probe_env = dict(base_env)
    probe_env["UV_NO_CONFIG"] = "1"
    try:
        proc = runner([uv_bin, "cache", "dir"], probe_env, cwd, 15.0)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip().splitlines()
    if not raw:
        return None
    candidate = Path(raw[-1].strip()).expanduser()
    return Path(os.path.abspath(candidate)) if candidate.is_dir() else None


def _clean_path(raw_path: str, bin_dir: Path) -> str:
    """Prepend venv bin_dir and strip user-profile .hermes entries from PATH."""
    kept: list[str] = [str(bin_dir)]
    seen = {os.path.normcase(str(bin_dir))}
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        parts = {part.casefold() for part in Path(entry).parts}
        if _BLOCKED_PATH_PARTS & parts:
            continue
        norm = os.path.normcase(entry)
        if norm not in seen:
            seen.add(norm)
            kept.append(entry)
    return os.pathsep.join(kept)


def build_isolated_env(
    scratch: Path,
    *,
    base_env: Mapping[str, str],
    bin_dir: Path,
    uv_cache_dir: Path | None,
) -> dict[str, str]:
    """Construct a sparse child environment isolated from user profiles and credentials."""
    dirs = {
        "home": scratch / "home",
        "hermes_home": scratch / "hermes-home",
        "bundled": scratch / "bundled-plugins",
        "tmp": scratch / "tmp",
        "pycache": scratch / "pycache",
        "xdg_config": scratch / "xdg-config",
        "xdg_cache": scratch / "xdg-cache",
        "xdg_data": scratch / "xdg-data",
        "xdg_state": scratch / "xdg-state",
        "appdata": scratch / "appdata",
        "localappdata": scratch / "localappdata",
    }
    for directory in dirs.values():
        directory.mkdir(parents=True, exist_ok=True)

    env: dict[str, str] = {}
    for key in _SAFE_PASSTHROUGH_ENV:
        if key in base_env:
            env[key] = base_env[key]

    if _is_windows():
        for key, value in base_env.items():
            if key.casefold() == "systemroot" and value.strip():
                env[key] = value
                break
        else:
            raise PrerequisiteError("missing_windows_system_root")
        wanted = {name.casefold(): name for name in _WINDOWS_OPTIONAL_ENV}
        for key, value in base_env.items():
            if key.casefold() in wanted and value:
                env[key] = value

    env["PATH"] = _clean_path(base_env.get("PATH", ""), bin_dir)
    env["HOME"] = str(dirs["home"])
    env["USERPROFILE"] = str(dirs["home"])
    env["HERMES_HOME"] = str(dirs["hermes_home"])
    env["HERMES_BUNDLED_PLUGINS"] = str(dirs["bundled"])
    env["TMPDIR"] = str(dirs["tmp"])
    env["TEMP"] = str(dirs["tmp"])
    env["TMP"] = str(dirs["tmp"])
    env["XDG_CONFIG_HOME"] = str(dirs["xdg_config"])
    env["XDG_CACHE_HOME"] = str(dirs["xdg_cache"])
    env["XDG_DATA_HOME"] = str(dirs["xdg_data"])
    env["XDG_STATE_HOME"] = str(dirs["xdg_state"])
    env["APPDATA"] = str(dirs["appdata"])
    env["LOCALAPPDATA"] = str(dirs["localappdata"])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPYCACHEPREFIX"] = str(dirs["pycache"])
    env["PYTHONIOENCODING"] = "utf-8"
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    env["HERMES_SKIP_UPDATE_CHECK"] = "1"
    env["SWITCHYARD_REQUIRE_HERMES"] = "1"
    env["UV_NO_CONFIG"] = "1"
    env["UV_OFFLINE"] = "1"
    if uv_cache_dir is not None:
        env["UV_CACHE_DIR"] = str(uv_cache_dir)
    return env


def _find_executable(name: str, bin_dir: Path, path_var: str) -> str | None:
    """Locate an executable in venv bin_dir first, then on PATH."""
    windows = _is_windows()
    names = (f"{name}.exe", f"{name}.cmd", name) if windows else (name,)
    for candidate_name in names:
        local = bin_dir / candidate_name
        if local.is_file() and (windows or os.access(local, os.X_OK)):
            return str(local)
    return shutil.which(name, path=path_var)


def resolve_offline_ruff_cmd(
    ruff_version: str,
    bin_dir: Path,
    isolated_env: Mapping[str, str],
    repo_root: Path,
    *,
    runner: CommandRunner = _default_run_command,
) -> list[str]:
    """Verify pinned Ruff runs strictly offline from cache or an exact installed binary."""
    version_re = rf"ruff {re.escape(ruff_version)}(?:\s+.*)?"
    uvx_bin = _find_executable("uvx", bin_dir, isolated_env.get("PATH", ""))
    if uvx_bin:
        cmd = [uvx_bin, "--offline", "--from", f"ruff=={ruff_version}", "ruff"]
        try:
            proc = runner([*cmd, "--version"], isolated_env, repo_root, 30.0)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            first_line = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
            if re.fullmatch(version_re, first_line):
                return cmd

    ruff_bin = _find_executable("ruff", bin_dir, isolated_env.get("PATH", ""))
    if ruff_bin:
        try:
            proc = runner([ruff_bin, "--version"], isolated_env, repo_root, 15.0)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            first_line = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
            if re.fullmatch(version_re, first_line):
                return [ruff_bin]

    raise PrerequisiteError("missing_offline_pinned_ruff")


def _run_python_preflight(
    python_exe: Path,
    pinned_python: str,
    pinned_sha: str,
    upstream_root: Path | None,
    isolated_env: Mapping[str, str],
    repo_root: Path,
    *,
    runner: CommandRunner = _default_run_command,
) -> dict[str, Any]:
    """Verify isolated home, required Hermes imports, Python range, and upstream commit SHA."""
    cmd = [
        str(python_exe),
        "-B",
        "-c",
        _PREFLIGHT_SCRIPT,
        pinned_python,
        pinned_sha,
        str(upstream_root) if upstream_root is not None else "",
        isolated_env["HOME"],
        isolated_env["HERMES_HOME"],
    ]
    try:
        proc = runner(cmd, isolated_env, repo_root, 60.0)
    except subprocess.TimeoutExpired as exc:
        raise PrerequisiteError("preflight_failed") from exc
    except OSError as exc:
        raise PrerequisiteError("preflight_failed") from exc

    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise PrerequisiteError("preflight_failed")
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise PrerequisiteError("preflight_failed") from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        reason = payload.get("reason") if isinstance(payload, dict) else None
        if isinstance(reason, str) and reason in FAILURE_REASONS:
            raise PrerequisiteError(reason)
        raise PrerequisiteError("preflight_failed")
    if proc.returncode != 0:
        raise PrerequisiteError("preflight_failed")
    return payload


def _parse_test_summary(stdout: str) -> dict[str, int] | None:
    """Parse collected, ran, skipped, failed, and error counts from the outer run_tests_parallel summary."""
    matches = list(_TEST_SUMMARY_RE.finditer(stdout))
    if not matches:
        return None
    collected, ran, skipped, failures, errors, not_run = (int(group) for group in matches[-1].groups())
    return {
        "collected": collected,
        "ran": ran,
        "skipped": skipped,
        "failures": failures,
        "errors": errors,
        "not_run": not_run,
    }


def _is_valid_test_summary(parsed_tests: Mapping[str, int]) -> bool:
    """Return True when unit-test totals are internally consistent and non-empty with zero failures."""
    collected = parsed_tests["collected"]
    ran = parsed_tests["ran"]
    skipped = parsed_tests["skipped"]
    failures = parsed_tests["failures"]
    errors = parsed_tests["errors"]
    not_run = parsed_tests["not_run"]
    return (
        collected > 0
        and ran > 0
        and skipped >= 0
        and not_run >= 0
        and ran + not_run == collected
        and failures == 0
        and errors == 0
    )


def _seed_fixture_skill(repo_root: Path, hermes_home: Path) -> None:
    """Copy the CI fixture skill into the isolated HERMES_HOME before unit tests."""
    source = repo_root / "evaluation" / "automatic_e2e" / "fixtures" / "skills" / "devops" / "docker-management" / "SKILL.md"
    if not source.is_file():
        raise DevCheckError("missing_fixture_skill", step="unit_tests", exit_code=1)
    target = hermes_home / "skills" / "devops" / "docker-management" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def _working_source_root(
    repo_root: Path, scratch: Path, env: Mapping[str, str], runner: CommandRunner
) -> Path:
    """Give dirty runs a clean private Git tree with the current source bytes."""
    git_env = {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    snapshot = scratch / "source"

    def git(cwd: Path, *args: str) -> str:
        result = runner(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args], git_env, cwd, 30.0)
        if result.returncode != 0:
            raise OSError("snapshot Git command failed")
        return result.stdout

    try:
        if not git(repo_root, "status", "--porcelain=v1", "--untracked-files=all", "-z"):
            return repo_root
        repo_root = repo_root.resolve()
        tracked = set(git(repo_root, "ls-files", "--cached", "-z").split("\0")) - {""}
        untracked = git(repo_root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
        sources = {Path(name) for name in tracked}
        for name in filter(None, untracked):
            path = Path(name)
            if (path.parts[0] in _SOURCE_DIRS and path.suffix in _SOURCE_SUFFIXES) or (
                path.parts[:2] == (".github", "workflows") and path.suffix in {".yaml", ".yml"}
            ):
                sources.add(path)

        snapshot.mkdir()
        for path in sorted(sources):
            if path.anchor or ".." in path.parts:
                raise OSError("invalid snapshot source path")
            source = repo_root / path
            try:
                entry = source.lstat()
            except FileNotFoundError:
                continue
            if (
                not stat.S_ISREG(entry.st_mode) or source.parent.resolve() != source.parent
                or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or entry.st_nlink != 1
            ):
                if path.as_posix() in tracked:
                    raise OSError("unsafe tracked snapshot source")
                continue
            target = snapshot / path
            target.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(source, flags), "rb") as original, target.open("xb") as copy:
                opened = os.fstat(original.fileno())
                if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(entry, opened):
                    raise OSError("snapshot source changed before copy")
                shutil.copyfileobj(original, copy)
            target.chmod(0o600 | (entry.st_mode & stat.S_IXUSR))

        git(snapshot, "init", "--quiet", "--template=")
        # Keep working bytes, including CRLF edits, identical to the private Git blobs.
        info = snapshot / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("* -text\n", encoding="utf-8")
        git(snapshot, "add", "--force", "--all")
        git(snapshot, "-c", "user.name=Switchyard developer check", "-c", "user.email=dev-check@example.invalid",
            "commit", "--quiet", "--no-gpg-sign", "-m", "Working source snapshot")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise DevCheckError("source_snapshot_failed", step="source_snapshot", exit_code=1) from exc
    return snapshot


def _matches_report(report: Any, fields: Mapping[str, Any]) -> bool:
    """Match required values without treating booleans as integer counts."""
    return isinstance(report, dict) and all(
        type(report.get(key)) is type(value) and report[key] == value for key, value in fields.items()
    )


def _doctor_failure(proc: subprocess.CompletedProcess[str], pinned_sha: str) -> str | None:
    if proc.returncode != 0:
        return "doctor_check_failed"
    try:
        report = json.loads(proc.stdout)
    except (ValueError, RecursionError):
        return "doctor_output_invalid"
    if not _matches_report(report, {
        "schema_version": 1,
        "ok": True,
        "doctor_ok": True,
        "plugin": "hermes-switchyard",
        "manifest_identity_ok": True,
        "pinned_hermes_sha": pinned_sha,
        "hermes_source_sha_matches_pin": True,
        "module_origin_verified": True,
        "error_count": 0,
        "unexpected_warning_count": 0,
        "failure_codes": [],
    }):
        return "doctor_output_invalid"
    return None


def _loopback_failure(proc: subprocess.CompletedProcess[str], report_path: Path) -> str | None:
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        report = None
    if proc.returncode != 0:
        if _matches_report(report, {"suite": "tier1_loopback_e2e", "ok": False, "status": "failed"}):
            code = report.get("error_code")
            if isinstance(code, str) and code in _LOOPBACK_FAILURE_CODES:
                return f"loopback_{code}"
        return "loopback_check_failed"
    if not _matches_report(report, {
        "suite": "tier1_loopback_e2e", "ok": True, "status": "passed", "error_code": "passed",
        "runs": 1, "passed": 1, "skips": 0, "retries": 0, "external_provider_calls": 0,
        "synthetic_canary_matches": 0, "receipt_markers_in_model_history": 0,
    }):
        return "loopback_output_invalid"
    scenarios = report.get("scenarios")
    if not isinstance(scenarios, dict) or scenarios.keys() != _LOOPBACK_SCENARIOS:
        return "loopback_scenarios_invalid"
    for scenario in scenarios.values():
        if not _matches_report(scenario, {"ok": True}):
            return "loopback_scenarios_invalid"
        requests = scenario.get("http_requests")
        if type(requests) is not int or requests < 1:
            return "loopback_scenarios_invalid"
    teardown = {
        "linux_process_cleanup_checked": True, "worktree_clean": True,
        "leaked_processes": 0, "marker_leak_matches": 0,
    }
    if not all(_matches_report(item.get("teardown"), teardown) for item in (report, *scenarios.values())):
        return "loopback_teardown_invalid"
    return None


def _validate_step_result(
    name: str, proc: subprocess.CompletedProcess[str], eval_report: Path,
    loopback_report: Path, pinned_sha: str,
) -> tuple[str | None, dict[str, int] | None]:
    """Check exit code and structured output invariants for one completed step."""
    if name == "doctor":
        return _doctor_failure(proc, pinned_sha), None
    if name == "loopback_e2e":
        return _loopback_failure(proc, loopback_report), None
    parsed_tests = _parse_test_summary(proc.stdout) if name == "unit_tests" else None
    if proc.returncode != 0:
        return "step_failed", parsed_tests
    if name == "validate":
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, dict) or parsed.get("ok") is not True:
            return "validate_output_invalid", None
    elif name == "unit_tests":
        if parsed_tests is None:
            return "test_summary_missing", None
        if not _is_valid_test_summary(parsed_tests):
            return "test_summary_invalid", parsed_tests
        return None, parsed_tests
    elif name == "eval_validate":
        try:
            parsed = json.loads(eval_report.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            parsed = None
        if not isinstance(parsed, dict) or parsed.get("status") != "ok" or parsed.get("policy_pass") is not True:
            return "eval_output_invalid", None
    return None, None


def run_dev_checks(
    *,
    repo_root: Path = REPO_ROOT,
    python_executable: str | Path | None = None,
    upstream_root: Path | None = None,
    workers: int | None = None,
    base_env: Mapping[str, str] | None = None,
    runner: CommandRunner = _default_run_command,
) -> tuple[int, dict[str, Any]]:
    """Run offline checks inside an isolated temporary home and return (exit_code, redacted_summary)."""
    started = time.monotonic()
    repo_root = Path(os.path.abspath(repo_root))
    normalized_upstream = Path(os.path.abspath(upstream_root)) if upstream_root is not None else None
    env_source = os.environ if base_env is None else base_env
    python_path = sys.executable if python_executable is None else python_executable
    steps: list[dict[str, Any]] = []
    pinned_sha = ""
    ruff_version = ""
    python_version = ""
    tests_summary: dict[str, int] | None = None

    def fail_step(
        name: str,
        overall_exit_code: int,
        step_started: float,
        reason: str,
        *,
        step_exit_code: int | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Record a failed step entry and return the redacted summary tuple."""
        steps.append(
            {
                "name": name,
                "ok": False,
                "exit_code": overall_exit_code if step_exit_code is None else step_exit_code,
                "duration_ms": round((time.monotonic() - step_started) * 1000),
            }
        )
        return overall_exit_code, _build_summary(
            ok=False,
            hermes_sha=pinned_sha,
            python_version=python_version,
            ruff_version=ruff_version,
            duration_ms=round((time.monotonic() - started) * 1000),
            steps=steps,
            tests=tests_summary,
            failed_step=name,
            failure_reason=reason,
        )

    # TemporaryDirectory retries removal of read-only Git objects on Windows.
    with tempfile.TemporaryDirectory(prefix="switchyard-dev-check-") as directory:
        scratch = Path(directory)
        preflight_started = time.monotonic()
        try:
            pinned_sha, pinned_python, ruff_version = read_repo_pins(repo_root)
            python_exe, hermes_cli = resolve_venv_paths(python_path)
            bin_dir = python_exe.parent
            uv_cache_dir = resolve_uv_cache_dir(env_source, bin_dir, runner=runner, cwd=repo_root)
            isolated_env = build_isolated_env(
                scratch,
                base_env=env_source,
                bin_dir=bin_dir,
                uv_cache_dir=uv_cache_dir,
            )
            ruff_cmd = resolve_offline_ruff_cmd(
                ruff_version, bin_dir, isolated_env, repo_root, runner=runner
            )
            preflight_info = _run_python_preflight(
                python_exe,
                pinned_python,
                pinned_sha,
                normalized_upstream,
                isolated_env,
                repo_root,
                runner=runner,
            )
            python_version = str(preflight_info.get("python_version", ""))
            resolved_upstream = Path(str(preflight_info["upstream_root"]))
        except DevCheckError as exc:
            return fail_step("preflight", exc.exit_code, preflight_started, exc.reason)

        steps.append(
            {
                "name": "preflight",
                "ok": True,
                "exit_code": 0,
                "duration_ms": round((time.monotonic() - preflight_started) * 1000),
            }
        )

        snapshot_started = time.monotonic()
        try:
            repo_root = _working_source_root(repo_root, scratch, isolated_env, runner)
        except DevCheckError as exc:
            return fail_step(exc.step, exc.exit_code, snapshot_started, exc.reason)

        unit_cmd = [str(python_exe), "-B", "scripts/run_tests_parallel.py"]
        if workers is not None:
            unit_cmd.extend(["--workers", str(workers)])

        eval_report = scratch / "synthetic-results.json"
        loopback_report = scratch / "loopback-report.json"
        plan: list[tuple[str, list[str], float]] = [
            (
                "compileall",
                [str(python_exe), "-B", "-m", "compileall", "-q", "hermes_switchyard", "evaluation", "tests", "scripts"],
                120.0,
            ),
            ("portability", [str(python_exe), "-B", "scripts/check_portability.py"], 120.0),
            ("ruff", [*ruff_cmd, "check", "--no-cache", "."], 120.0),
            ("validate", [str(hermes_cli), "plugins", "validate", "--json", str(repo_root)], 120.0),
            (
                "doctor",
                [
                    str(python_exe), "-B", "scripts/ci/check_plugin_doctor.py",
                    "--plugin-root", str(repo_root), "--upstream-root", str(resolved_upstream),
                    "--upstream-sha", pinned_sha, "--no-raw-output",
                ],
                120.0,
            ),
            (
                "native_hermes",
                [
                    str(python_exe),
                    "-B",
                    "scripts/ci/check_native_hermes.py",
                    "--plugin-root",
                    str(repo_root),
                    "--upstream-root",
                    str(resolved_upstream),
                    "--upstream-sha",
                    pinned_sha,
                    "--report",
                    str(scratch / "native-compatibility.json"),
                ],
                120.0,
            ),
            (
                "native_tool_invocation",
                [
                    str(python_exe),
                    "-B",
                    "scripts/ci/check_native_tool_invocation.py",
                    "--plugin-root",
                    str(repo_root),
                    "--report",
                    str(scratch / "native-tool-invocation.json"),
                ],
                120.0,
            ),
        ]
        if sys.platform == "linux":
            # Five sequential children own their timeouts and teardown. The outer cap
            # leaves room for setup, reaping, and the final receipt.
            plan.append((
                "loopback_e2e",
                [
                    str(python_exe), "-B", "tests/e2e/loopback_scenarios.py",
                    "--python", str(python_exe), "--timeout", "90", "--report", str(loopback_report),
                ],
                600.0,
            ))
        plan.extend([
            ("unit_tests", unit_cmd, 900.0),
            (
                "eval_validate",
                [str(python_exe), "-B", "evaluation/evaluate.py", "--validate", "--output", str(eval_report)],
                120.0,
            ),
        ])

        hermes_home = Path(isolated_env["HERMES_HOME"])
        for name, cmd, timeout in plan:
            step_started = time.monotonic()
            if name == "unit_tests":
                try:
                    _seed_fixture_skill(repo_root, hermes_home)
                except DevCheckError as exc:
                    return fail_step(name, exc.exit_code, step_started, exc.reason)

            try:
                proc = runner(cmd, isolated_env, repo_root, timeout)
            except subprocess.TimeoutExpired:
                return fail_step(name, 1, step_started, "step_timed_out")
            except OSError:
                return fail_step(name, 1, step_started, "step_failed")

            step_reason, parsed_tests = _validate_step_result(name, proc, eval_report, loopback_report, pinned_sha)
            if parsed_tests is not None:
                tests_summary = parsed_tests
            if step_reason is not None:
                step_code = proc.returncode if proc.returncode != 0 else 1
                return fail_step(name, 1, step_started, step_reason, step_exit_code=step_code)

            steps.append(
                {
                    "name": name,
                    "ok": True,
                    "exit_code": 0,
                    "duration_ms": round((time.monotonic() - step_started) * 1000),
                }
            )

        return 0, _build_summary(
            ok=True,
            hermes_sha=pinned_sha,
            python_version=python_version,
            ruff_version=ruff_version,
            duration_ms=round((time.monotonic() - started) * 1000),
            steps=steps,
            tests=tests_summary,
        )


def _build_summary(
    *,
    ok: bool,
    hermes_sha: str,
    python_version: str,
    ruff_version: str,
    duration_ms: int,
    steps: list[dict[str, Any]],
    tests: dict[str, int] | None,
    failed_step: str | None = None,
    failure_reason: str | None = None,
) -> dict[str, Any]:
    """Assemble the closed-set redacted summary dictionary."""
    summary: dict[str, Any] = {
        "ok": ok,
        "hermes_sha": hermes_sha,
        "python_version": python_version,
        "ruff_version": ruff_version,
        "duration_ms": duration_ms,
        "steps": steps,
    }
    if tests is not None:
        summary["tests"] = tests
    if not ok:
        summary["failed_step"] = failed_step
        summary["failure_reason"] = failure_reason
    return summary


def _format_human(summary: Mapping[str, Any]) -> str:
    """Format a redacted step summary for terminal output."""
    lines: list[str] = []
    for step in summary.get("steps", []):
        tag = "PASS" if step["ok"] else "FAIL"
        lines.append(f"[{tag}] {step['name']} (exit={step['exit_code']}, {step['duration_ms']} ms)")
    tests = summary.get("tests")
    if isinstance(tests, dict):
        lines.append(
            "Tests: "
            f"collected={tests['collected']} ran={tests['ran']} skipped={tests['skipped']} "
            f"failures={tests['failures']} errors={tests['errors']} not_run={tests['not_run']}"
        )
    status = "PASS" if summary.get("ok") else f"FAIL ({summary.get('failed_step')}: {summary.get('failure_reason')})"
    lines.append(f"Overall: {status} in {summary.get('duration_ms', 0)} ms")
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for dev_check."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit a single redacted JSON summary")
    parser.add_argument("--workers", type=int, default=None, help="worker count forwarded to run_tests_parallel.py")
    parser.add_argument("--upstream-root", type=Path, default=None, help="explicit pinned Hermes source checkout")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning 0 on pass, 1 on check failure, and 2 on bad prerequisites."""
    parser = _parser()
    args = parser.parse_args(argv)
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be at least 1")
    exit_code, summary = run_dev_checks(
        repo_root=REPO_ROOT,
        python_executable=sys.executable,
        upstream_root=args.upstream_root,
        workers=args.workers,
    )
    if args.json:
        print(json.dumps(summary, sort_keys=True))
    else:
        stream = sys.stdout if exit_code == 0 else sys.stderr
        print(_format_human(summary), file=stream)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
