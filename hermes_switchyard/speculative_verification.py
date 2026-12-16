"""Run operator-approved verification recipes off the tool path and cache exact matches."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PureWindowsPath
from typing import Any

from . import host_compat
from .async_decisions import AsyncDecisionService
from .client import request_budget_scope
from .egress_redaction import redact_for_jev
from .reasoning_effort_adapter import _effort_scan_reason
from .session_disposal import DeletedSessions

MAX_RECIPES = 24
MAX_INPUT_FILES = 512
MAX_TRAVERSAL_VISITS = 4_096
MAX_INPUT_BYTES = 16_000_000
MAX_OUTPUT_CHARS = 100_000
MAX_OUTPUT_BYTES = MAX_OUTPUT_CHARS * 4
MAX_RUNS_PER_EDIT = 2
MAX_ENTRIES = 32
MAX_TAINTED_SESSIONS = 256
TTL_SECONDS = 180.0
MAX_PATCH_PATHS = 64
_SKIP = frozenset({
    ".git", "__pycache__", ".venv", "venv", "node_modules", ".tox", ".nox", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "build", "dist", ".eggs",
})
# V4A patch headers, matched as leniently as Hermes' own patch parser.
_V4A_FILE = re.compile(r"\*\*\*\s*(?:Update|Add|Delete)\s+File:\s*(.+)")
_V4A_MOVE_TO = re.compile(r"\*\*\*\s*Move\s+to:\s*(.+)")
_V4A_MOVE_FILE = re.compile(r"\*\*\*\s*Move\s+File:\s*(.+?)\s*->\s*(.+)")
_ERRORS = {"error", "failed", "blocked", "interrupted"}
# Commands that can change a session's persistent shell state (Hermes keeps the local
# terminal's environment between calls), matched at the start of any shell segment.
_SHELL_STATE = re.compile(
    r"(?:^|[;&|(){}`\n])\s*(?:"
    r"(?:export|unset|alias|unalias|source|set|shopt|declare|typeset|readonly|local|eval|exec|ulimit"
    r"|umask|hash|trap|function|enable|builtin|deactivate|workon|conda|mamba|micromamba|nvm|pyenv"
    r"|rbenv|asdf|direnv|chruby|sdk)\b|\.\s|[A-Za-z_][A-Za-z0-9_]*\+?=|[A-Za-z_][\w-]*\s*\(\s*\))"
)
_PRIVATE_ENV = {"HOME", "TMPDIR", "TEMP", "TMP"}
_PROVIDER_KEYS = {"OPENROUTER_API_KEY", "TYPESAFE_API_KEY"}


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    if os.name != "nt":
        return False
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        return bool(is_junction())
    try:
        st = os.lstat(path)
    except OSError:
        return False
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attrs = getattr(st, "st_file_attributes", None)
    if attrs is not None:
        return bool(attrs & reparse_attr)
    reparse_tag = getattr(st, "st_reparse_tag", None)
    if reparse_tag is not None:
        return bool(reparse_tag)
    return True


@dataclass(frozen=True)
class Recipe:
    id: str
    version: str
    description: str
    command: str
    argv: tuple[str, ...]
    inputs: tuple[str, ...]
    env_keys: tuple[str, ...]
    timeout_seconds: float


def _text(value: Any, limit: int = sys.maxsize) -> bool:
    return isinstance(value, str) and len(value) <= limit and bool(value.strip()) and "\0" not in value


def _paths_without_links(path: Path) -> bool:
    return ".." not in path.parts and not any(
        _is_link_or_junction(p) for p in (path, *path.parents)
    )


def parse_root(raw: Any) -> Path | None:
    try:
        root = Path(raw)
        if root.is_absolute() and _paths_without_links(root) and root.is_dir():
            return root.resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    return None


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(map(_text, value))


def parse_recipes(raw: Any, root: str | Path) -> tuple[Recipe, ...]:
    root = parse_root(root)
    if root is None or not isinstance(raw, list):
        return ()
    recipes, ids, commands = [], set(), set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        key, version, description, command = (item.get(name) for name in ("id", "version", "description", "command"))
        if (not _text(key, 64) or re.fullmatch(r"[A-Za-z0-9._-]+", key) is None or key in ids
                or not _text(version, 64) or not _text(description, 200) or not _text(command)):
            continue
        command = command.strip()
        if "\n" in command or "\r" in command or command in commands:
            continue
        argv, inputs, env_keys = item.get("argv"), item.get("inputs"), item.get("env_keys", [])
        if not _strings(argv) or not argv or not _strings(inputs) or not inputs or not _strings(env_keys):
            continue
        if len(env_keys) > 16 or any(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None or name.upper() in _PROVIDER_KEYS
            for name in env_keys
        ):
            continue
        try:
            timeout = item.get("timeout_seconds", 15.0)
            if isinstance(timeout, bool) or not math.isfinite(timeout):
                continue
            if any(
                PureWindowsPath(pattern).drive or Path(pattern).is_absolute() or "\\" in pattern
                or not Path(pattern).parts or ".." in Path(pattern).parts
                for pattern in inputs
            ):
                continue
            _input_paths(root, inputs)
        except (OSError, TypeError, ValueError, OverflowError, RecursionError):
            continue
        if os.name == "nt":
            env_keys = [key.upper() for key in env_keys]
        recipes.append(Recipe(key, version, description, command, tuple(argv), tuple(inputs),
                              tuple(sorted(set(env_keys))), min(60.0, max(1.0, float(timeout)))))
        ids.add(key)
        commands.add(command)
        if len(recipes) == MAX_RECIPES:
            break
    return tuple(recipes)


def _matches(
    path: Path,
    parts: tuple[str, ...],
    visited: set[tuple[Path, tuple[str, ...]]],
    budget: list[int],
) -> Iterator[Path]:
    if path.name in _SKIP:
        return
    state = (path, parts)
    if state in visited:
        return
    visited.add(state)
    budget[0] -= 1
    if budget[0] < 0:
        raise ValueError("traversal budget exceeded")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mode) or _is_link_or_junction(path):
        raise ValueError("symlink input")
    if not parts:
        if stat.S_ISREG(mode):
            yield path
        return
    pattern, rest = parts[0], parts[1:]
    if pattern == "**":
        yield from _matches(path, rest, visited, budget)
    if not stat.S_ISDIR(mode):
        return
    if any(char in pattern for char in "*?["):
        tail = parts if pattern == "**" else rest
        for child in path.iterdir():
            if fnmatch(child.name, pattern):
                yield from _matches(child, tail, visited, budget)
    else:
        yield from _matches(path / pattern, rest, visited, budget)


def _collapse_glob_parts(pattern: str) -> tuple[str, ...]:
    raw = Path(pattern).parts
    return tuple(part for i, part in enumerate(raw) if not (part == "**" and i > 0 and raw[i - 1] == "**"))


def _parts_match(rel_parts: tuple[str, ...], pat_parts: tuple[str, ...]) -> bool:
    """Pure in-memory glob match matching ``_matches`` semantics without touching the filesystem."""
    memo: dict[tuple[int, int], bool] = {}

    def match(ri: int, pi: int) -> bool:
        key = (ri, pi)
        if key in memo:
            return memo[key]
        if pi == len(pat_parts):
            res = ri == len(rel_parts)
        elif pat_parts[pi] == "**":
            res = match(ri, pi + 1) or (ri < len(rel_parts) and match(ri + 1, pi))
        elif ri == len(rel_parts):
            res = False
        else:
            res = fnmatch(rel_parts[ri], pat_parts[pi]) and match(ri + 1, pi + 1)
        memo[key] = res
        return res

    return match(0, 0)


def _path_matches_inputs(relative: str, patterns: tuple[str, ...]) -> bool:
    """True when ``relative`` (POSIX path under root) matches any declared recipe input glob."""
    rel_parts = tuple(part for part in Path(relative).parts if part not in ("", "."))
    if not rel_parts or any(part in _SKIP for part in rel_parts):
        return False
    return any(_parts_match(rel_parts, _collapse_glob_parts(pattern)) for pattern in patterns)


def _input_paths(root: Path, patterns: list[str] | tuple[str, ...]) -> set[Path]:
    paths: set[Path] = set()
    visited: set[tuple[Path, tuple[str, ...]]] = set()
    budget = [MAX_TRAVERSAL_VISITS]
    for pattern in patterns:
        for path in _matches(root, _collapse_glob_parts(pattern), visited, budget):
            paths.add(path)
            if len(paths) > MAX_INPUT_FILES:
                raise ValueError("too many verification inputs")
    return paths


def _open_input(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        if not _paths_without_links(path):
            raise ValueError("symlink input")
        return os.open(path, flags | getattr(os, "O_BINARY", 0))
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directory)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, directory, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags, dir_fd=parent)
    finally:
        os.close(parent)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True).encode()).hexdigest()


def _snapshot_inputs(root: Path, recipe: Recipe, destination: Path | None = None) -> str | None:
    try:
        if parse_root(root) != root:
            return None
        paths = _input_paths(root, recipe.inputs)
        if not paths:
            return None
        remaining, manifest = MAX_INPUT_BYTES, []
        for path in sorted(paths, key=lambda p: p.relative_to(root).as_posix()):
            relative = path.relative_to(root)
            with os.fdopen(_open_input(path), "rb") as source:
                before = os.fstat(source.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_size > remaining:
                    return None
                data = source.read(remaining + 1)
                after = os.fstat(source.fileno())
            if (len(data) > remaining or len(data) != before.st_size
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
                return None
            remaining -= len(data)
            exec_bits = stat.S_IMODE(before.st_mode) & 0o111 if os.name == "posix" else 0
            if destination is not None:
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                if os.name == "posix":
                    os.chmod(target, 0o700 if exec_bits else 0o600)
            manifest.append((relative.as_posix(), hashlib.sha256(data).hexdigest(), exec_bits))
        return _digest(manifest)
    except (OSError, ValueError, RecursionError):
        return None


def _execution_env(recipe: Recipe) -> tuple[dict[str, str], str]:
    explicit = {key: os.environ.get(key) for key in recipe.env_keys}
    env = {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C", "LC_ALL": "C"}
    if os.name == "nt":
        env.update({key: os.environ[key] for key in ("SYSTEMROOT", "COMSPEC") if key in os.environ})
    env.update({key: value for key, value in explicit.items() if value is not None and key.upper() not in _PRIVATE_ENV})
    return env, _digest(explicit)


def _workspace_digest(root: Path, recipe: Recipe, env: dict[str, str], env_digest: str,
                      destination: Path | None = None) -> str | None:
    executable = recipe.argv[0]
    if not Path(executable).is_absolute():
        executable = shutil.which(executable, path=env["PATH"])
    if executable is None:
        return None
    try:
        interpreter = _digest((str(Path(executable).resolve(strict=True)), sys.version_info[:3]))
    except (OSError, RuntimeError):
        return None
    inputs = _snapshot_inputs(root, recipe, destination)
    if inputs is None:
        return None
    # Bound to the host-local backend: a cached entry can never stand in for another backend.
    return _digest(("local", recipe.id, recipe.version, recipe.argv, env_digest, interpreter, inputs))


def _clean_text(text: str) -> bool:
    return _effort_scan_reason(text) is None and redact_for_jev(text) == (text, None)


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate ``proc`` and (on POSIX) its isolated process group."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_bounded(
    argv: tuple[str, ...],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[int, str] | None:
    """Execute ``argv`` with ``shell=False`` and a hard memory cap on combined output."""
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        shell=False,
        start_new_session=(os.name == "posix"),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    chunks: list[bytes] = []
    overflow = False

    def _drain() -> None:
        nonlocal overflow
        total = 0
        pipe = proc.stdout
        if pipe is None:
            return
        try:
            while chunk := pipe.read(8192):
                total += len(chunk)
                if total > MAX_OUTPUT_BYTES:
                    overflow = True
                    _kill_process_tree(proc)
                    return
                chunks.append(chunk)
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        proc.wait()
        reader.join(timeout=1.0)
        return None
    reader.join(timeout=1.0)
    if overflow or reader.is_alive():
        _kill_process_tree(proc)
        return None
    text = b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return returncode, text[:MAX_OUTPUT_CHARS]


def _v4a_paths(patch: Any) -> list[str] | None:
    """Every path a V4A patch touches, in order; None when it names none or too many."""
    if not isinstance(patch, str):
        return None
    paths: list[str] = []
    for line in patch.splitlines():
        line = line.strip()
        if move := _V4A_MOVE_FILE.match(line):
            found = list(move.groups())
        elif match := _V4A_FILE.match(line) or _V4A_MOVE_TO.match(line):
            found = [match.group(1)]
        else:
            continue
        for path in (item.strip() for item in found):
            if not path:
                return None
            if path not in paths:
                paths.append(path)
        if len(paths) > MAX_PATCH_PATHS:
            return None
    return paths or None


def _session_key(kwargs: Mapping[str, Any]) -> str:
    for key in ("session_id", "task_id"):
        value = kwargs.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _active_cwd(context: Mapping[str, Any]) -> str | None:
    """Where a terminal call without ``workdir`` runs, as Hermes resolves it.

    The hook's ``cwd``, else the session's recorded terminal cwd, else the
    scope-aware ``TERMINAL_CWD``, else this process's cwd. Returns None under
    a terminal policy refusal so callers never fall back to the ambient env.
    """
    cwd = context.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return os.path.expanduser(cwd.strip())
    recorded = host_compat.session_cwd(context.get("task_id"))
    if recorded is not None:
        return os.path.expanduser(recorded)
    ok, configured = host_compat.scope_terminal_cwd()
    if not ok:
        return None
    if configured is not None:
        return configured
    try:
        return os.getcwd()
    except OSError:
        return None


class SpeculativeVerifier:
    def __init__(self, client_factory: Callable[[], Any], *, root: Path, recipes: tuple[Recipe, ...],
                 enabled: Callable[[], bool], deadline_seconds: float = 4.0,
                 deleted_sessions: DeletedSessions | None = None) -> None:
        self._client = client_factory
        self._enabled = enabled
        self._root = root
        self._recipes = {recipe.command: recipe for recipe in recipes}
        # Runs off the critical path on a background worker; allow cold TLS handshakes to complete.
        self._deadline = min(8.0, max(0.1, float(deadline_seconds)))
        self._service = AsyncDecisionService(max_workers=1, max_pending=4, max_entries=MAX_ENTRIES,
                                             ttl_seconds=TTL_SECONDS)
        self._lock = threading.Lock()
        self._closed = False
        self._edit_gen = 0
        # Advanced by every non-recipe terminal call; a result is reusable only while unchanged.
        self._cmd_gen = 0
        # (expires, cmd_gen, returncode, output, producing session) per command and workspace.
        self._cache: OrderedDict[tuple[str, str], tuple[float, int, int, str, str]] = OrderedDict()
        self._shell_tainted: OrderedDict[str, None] = OrderedDict()
        self._retired_sessions = deleted_sessions or DeletedSessions()
        self._counts = dict.fromkeys((
            "edits_seen", "jev_calls", "jev_errors", "runs_completed", "runs_failed",
            "cache_hits", "cache_misses", "stale_misses", "policy_fallthroughs",
        ), 0)

    def enabled(self) -> bool:
        return not self._closed and bool(self._recipes) and self._enabled()

    def status(self) -> dict[str, Any]:
        enabled = self.enabled()
        with self._lock:
            return {"enabled": enabled, "recipes_configured": len(self._recipes), **self._counts}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cache.clear()
            self._shell_tainted.clear()
        self._service.shutdown()

    def _is_retired(self, session: str) -> bool:
        if not session:
            return False
        with self._lock:
            return session in self._retired_sessions

    def dispose_sessions(self, session_ids: frozenset[str]) -> None:
        """Drop per-session verification state and cancel queued work for deleted sessions."""
        with self._lock:
            self._retired_sessions.update(session_ids)
            for sid in session_ids:
                self._shell_tainted.pop(sid, None)
            for key in [key for key, entry in self._cache.items() if entry[4] in session_ids]:
                del self._cache[key]
        self._service.cancel_where(
            lambda key: isinstance(key, tuple) and len(key) == 3 and key[0] == "verify" and key[1] in session_ids
        )

    def _count(self, key: str) -> None:
        with self._lock:
            self._counts[key] += 1

    def post_tool_call(self, tool_name="", args=None, result=None, status=None, error_type=None, **_kwargs) -> None:
        try:
            if (tool_name not in {"write_file", "patch"} or not self.enabled() or error_type
                    or str(status).lower() in _ERRORS or not isinstance(args, Mapping)):
                return
            if isinstance(result, str):
                try:
                    result = json.loads(result)
                except ValueError:
                    result = None
            if isinstance(result, Mapping) and (
                any(result.get(key) for key in ("error", "errors", "error_type", "error_message", "isError"))
                or result.get("ok") is False or result.get("success") is False
                or str(result.get("status")).lower() in _ERRORS
            ):
                return
            explicit = args.get("path") or args.get("file_path")
            raw_paths = [explicit] if explicit else _v4a_paths(args.get("patch")) if tool_name == "patch" else None
            if not raw_paths:
                return
            edited: list[str] = []
            for raw in raw_paths:
                path = self._root / Path(raw)
                relative = path.relative_to(self._root).as_posix()
                if relative == "." or not _paths_without_links(path) or not _clean_text(relative):
                    return
                if relative not in edited:
                    edited.append(relative)
            # Edits outside every recipe's declared inputs cannot invalidate or trigger speculation.
            if not any(
                _path_matches_inputs(relative, recipe.inputs)
                for relative in edited
                for recipe in self._recipes.values()
            ):
                return
            session = _session_key(_kwargs)
            with self._lock:
                if session and session in self._retired_sessions:
                    return
                self._edit_gen += 1
                gen = self._edit_gen
            self._count("edits_seen")
            if self._service.submit(("verify", session, tuple(edited)), lambda: self._verify(edited, gen, session)):
                if self._is_retired(session):
                    self._service.cancel_where(
                        lambda key: isinstance(key, tuple) and len(key) == 3 and key[0] == "verify" and key[1] == session
                    )
        except Exception:  # observing an edit cannot affect its result
            return

    def _superseded(self, gen: int | None) -> bool:
        """True when a newer edit has arrived since this run was submitted."""
        return gen is not None and self._edit_gen != gen

    def _verify(self, edited_paths: str | list[str], gen: int | None = None, session: str = "") -> None:
        if not self.enabled() or self._superseded(gen) or self._is_retired(session):
            return
        if isinstance(edited_paths, str):
            edited_paths = [edited_paths]
        recipes = [r for r in self._recipes.values() if _clean_text(r.id) and _clean_text(r.description)]
        if not recipes:
            return
        state = {"edited_paths": list(edited_paths), "recipes": [{"id": r.id, "description": r.description} for r in recipes]}
        questions = {}
        for i, recipe in enumerate(recipes):
            questions[f"affected_{i}"] = {
                "type": "noul", "instructions": f"Could edits to edited_paths affect whether recipe {recipe.id} passes?",
            }
            questions[f"acceptance_{i}"] = {
                "type": "score", "instructions": f"How useful is running {recipe.id} as the next verification check?",
                "criteria": ["No value", "Slightly useful", "Useful", "Most useful"],
            }
        try:
            with closing(self._client()) as client, request_budget_scope(
                client, max_requests=1, deadline_seconds=self._deadline,
            ):
                if not self.enabled() or self._superseded(gen) or self._is_retired(session):
                    return
                self._count("jev_calls")
                answers = client.decide(state, questions, public_or_sanitized_data_ack=True)["answers"]
            ranked = []
            for i, recipe in enumerate(recipes):
                affected, score = answers[f"affected_{i}"]["noul"], answers[f"acceptance_{i}"]["score"]
                for value, upper in ((affected, 1), (score, 3)):
                    if type(value) not in (float, int) or not 0 <= value <= upper or not math.isfinite(value):
                        raise ValueError("invalid recipe ranking")
                if affected >= 0.5:
                    ranked.append((0.6 * affected + 0.4 * score / 3.0, recipe))
        except Exception:  # an invalid decision cannot schedule a recipe
            self._count("jev_errors")
            return
        for _, recipe in sorted(ranked, key=lambda item: item[0], reverse=True)[:MAX_RUNS_PER_EDIT]:
            if self.enabled() and not self._superseded(gen) and not self._is_retired(session):
                self._execute(recipe, gen, session=session)

    def _execute(self, recipe: Recipe, gen: int | None = None, session: str = "") -> None:
        with self._lock:
            cmd_gen = self._cmd_gen  # before the snapshot: any later unknown command invalidates it
        try:
            with tempfile.TemporaryDirectory(prefix="switchyard-spec-") as directory:
                snapshot, home = Path(directory) / "workspace", Path(directory) / "home"
                snapshot.mkdir()
                home.mkdir(mode=0o700)
                env, env_digest = _execution_env(recipe)
                env.update(dict.fromkeys(_PRIVATE_ENV, str(home)))
                identity = _workspace_digest(self._root, recipe, env, env_digest, snapshot)
                if identity is None:
                    raise ValueError("verification inputs unavailable")
                if not self.enabled() or self._superseded(gen) or self._is_retired(session):
                    return
                outcome = _run_bounded(recipe.argv, cwd=snapshot, env=env, timeout=recipe.timeout_seconds)
                if outcome is None:
                    raise ValueError("verification exceeded timeout or output cap")
                returncode, output = outcome
            if self.enabled():
                with self._lock:
                    if self._closed or self._superseded(gen):
                        return
                    self._counts["runs_completed"] += 1
                    if session in self._retired_sessions:
                        return
                    key = (recipe.command, identity)
                    self._cache[key] = (time.monotonic() + TTL_SECONDS, cmd_gen, returncode, output, session)
                    self._cache.move_to_end(key)
                    if len(self._cache) > MAX_ENTRIES:
                        self._cache.popitem(last=False)
        except Exception:  # failed speculation leaves normal tool dispatch intact
            self._count("runs_failed")

    def _record_unknown_command(self, session: str, command: str) -> None:
        with self._lock:
            self._cmd_gen += 1
            if _SHELL_STATE.search(command) and session not in self._retired_sessions:
                self._shell_tainted[session] = None
                self._shell_tainted.move_to_end(session)
                while len(self._shell_tainted) > MAX_TAINTED_SESSIONS:
                    self._shell_tainted.popitem(last=False)

    def tool_execution(self, tool_name="", args=None, next_call=None, **kwargs) -> Any:
        if tool_name == "terminal":
            session = _session_key(kwargs)
            raw_command = args.get("command") if isinstance(args, Mapping) else None
            command = raw_command.strip() if isinstance(raw_command, str) else ""
            if command not in self._recipes:
                self._record_unknown_command(session, command)
            else:
                try:
                    if self.enabled() and isinstance(args, Mapping):
                        if (result := self._serve(args, command, session, kwargs)) is not None:
                            return result
                except Exception:  # fail open without catching downstream exceptions
                    pass
        return next_call(args)

    def _serve(self, args: Mapping, command: str, session: str, context: Mapping[str, Any]) -> str | None:
        """Return a cached result shaped like Hermes' own, or None to take normal dispatch."""
        entry = self._lookup(args, command, session, context)
        if entry is None:
            return None
        returncode, output = entry
        # This middleware runs before Hermes' authorization, so a hit must pass the same checks.
        if not host_compat.authorize_speculative_terminal(command, args, context):
            self._count("policy_fallthroughs")
            return None
        workdir = args.get("workdir")
        result = host_compat.finalize_terminal_result(
            command=command, returncode=returncode, output=output,
            workdir=workdir if isinstance(workdir, str) and workdir.strip() else None,
            command_cwd=str(self._root), context=context,
        )
        if result is None:
            result = _fallback_result(command, returncode, output)
        if not isinstance(result, str):
            return None
        self._count("cache_hits")
        return result

    def _lookup(self, args: Mapping, command: str, session: str,
                context: Mapping[str, Any] | None = None) -> tuple[int, str] | None:
        if args.get("timeout") is not None or any(
            args.get(key) for key in ("background", "pty", "notify", "notify_on_complete")
        ):
            return None
        ctx = context or {}
        if not host_compat.terminal_backend_is_local(ctx.get("task_id")):
            return None
        workdir = args.get("workdir")
        if workdir is None or (isinstance(workdir, str) and not workdir.strip()):
            workdir = _active_cwd(ctx)
        if not isinstance(workdir, str) or not workdir.strip():
            return None
        target = Path(workdir)
        if not target.is_absolute() or not _paths_without_links(target) or target.resolve(strict=True) != self._root:
            return None
        recipe = self._recipes.get(command)
        if recipe is None:
            return None
        with self._lock:
            if (session and session in self._retired_sessions) or session in self._shell_tainted:
                return None
            # Fast path: skip walking/hashing workspace files unless an unexpired matching entry exists.
            now = time.monotonic()
            has_fresh = any(
                cmd == recipe.command and expires > now and gen == self._cmd_gen
                for (cmd, _), (expires, gen, *_rest) in self._cache.items()
            )
            if not has_fresh:
                stale = any(
                    cmd == recipe.command and expires > now
                    for (cmd, _), (expires, *_rest) in self._cache.items()
                )
                self._counts["stale_misses" if stale else "cache_misses"] += 1
                return None
        identity = _workspace_digest(self._root, recipe, *_execution_env(recipe))
        if not self.enabled():
            return None
        with self._lock:
            if session in self._retired_sessions:
                return None
            now = time.monotonic()
            entry = self._cache.get((recipe.command, identity))
            if entry is not None and entry[0] > now and entry[1] == self._cmd_gen:
                return entry[2], entry[3]
            stale = any(cmd == recipe.command and expires > now
                        for (cmd, _), (expires, *_rest) in self._cache.items())
            self._counts["stale_misses" if stale else "cache_misses"] += 1
        return None


def _fallback_result(command: str, returncode: int, output: str) -> str | None:
    """Redacted ``{"output", "exit_code"}`` JSON for hosts without the terminal finalizer."""
    safe = host_compat.redact_terminal_output(output, command)
    if safe is None:
        safe, reason = redact_for_jev(output)
        if safe is None or reason is not None:
            return None
    return json.dumps({"output": safe, "exit_code": returncode}, ensure_ascii=False)
