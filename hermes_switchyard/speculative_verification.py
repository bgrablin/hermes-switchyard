"""Run operator-approved verification recipes off the tool path and cache exact matches."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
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

from .async_decisions import AsyncDecisionService
from .client import request_budget_scope
from .egress_redaction import redact_for_jev
from .reasoning_effort_adapter import _effort_scan_reason

MAX_RECIPES = 24
MAX_INPUT_FILES = 512
MAX_INPUT_BYTES = 16_000_000
MAX_OUTPUT_CHARS = 100_000
MAX_RUNS_PER_EDIT = 2
MAX_ENTRIES = 32
TTL_SECONDS = 180.0
_SKIP = {".git", "__pycache__"}
_ERRORS = {"error", "failed", "blocked", "interrupted"}
_PRIVATE_ENV = {"HOME", "TMPDIR", "TEMP", "TMP"}
_PROVIDER_KEYS = {"OPENROUTER_API_KEY", "TYPESAFE_API_KEY"}
_is_junction = getattr(Path, "is_junction", lambda _: False)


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
        p.is_symlink() or _is_junction(p) for p in (path, *path.parents)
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
        command = " ".join(command.split())
        if command in commands:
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


def _matches(path: Path, parts: tuple[str, ...]) -> Iterator[Path]:
    if path.name in _SKIP:
        return
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mode) or (os.name == "nt" and _is_junction(path)):
        raise ValueError("symlink input")
    if not parts:
        if stat.S_ISREG(mode):
            yield path
        return
    pattern, rest = parts[0], parts[1:]
    if pattern == "**":
        yield from _matches(path, rest)
    if not stat.S_ISDIR(mode):
        return
    if any(char in pattern for char in "*?["):
        tail = parts if pattern == "**" else rest
        for child in path.iterdir():
            if fnmatch(child.name, pattern):
                yield from _matches(child, tail)
    else:
        yield from _matches(path / pattern, rest)


def _input_paths(root: Path, patterns: list[str] | tuple[str, ...]) -> set[Path]:
    paths = set()
    for pattern in patterns:
        for path in _matches(root, Path(pattern).parts):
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
            if destination is not None:
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            manifest.append((relative.as_posix(), hashlib.sha256(data).hexdigest()))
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
    return _digest((recipe.id, recipe.version, recipe.argv, env_digest, interpreter, inputs))


def _clean_text(text: str) -> bool:
    return _effort_scan_reason(text) is None and redact_for_jev(text) == (text, None)


class SpeculativeVerifier:
    def __init__(self, client_factory: Callable[[], Any], *, root: Path, recipes: tuple[Recipe, ...],
                 enabled: Callable[[], bool], deadline_seconds: float = 0.8,
                 cwd_provider: Callable[[], Path] = Path.cwd) -> None:
        self._client = client_factory
        self._enabled = enabled
        self._root = root
        self._cwd = cwd_provider
        self._recipes = {recipe.command: recipe for recipe in recipes}
        self._deadline = min(2.0, max(0.1, deadline_seconds))
        self._service = AsyncDecisionService(max_workers=1, max_pending=4, max_entries=MAX_ENTRIES,
                                             ttl_seconds=TTL_SECONDS)
        self._lock = threading.Lock()
        self._closed = False
        self._cache: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
        self._counts = dict.fromkeys((
            "edits_seen", "jev_calls", "jev_errors", "runs_completed", "runs_failed",
            "cache_hits", "cache_misses", "stale_misses",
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
        self._service.shutdown()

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
            path = self._root / Path(args.get("path") or args.get("file_path"))
            relative = path.relative_to(self._root).as_posix()
            if relative == "." or not _paths_without_links(path):
                return
            if _clean_text(relative):
                self._count("edits_seen")
                self._service.submit(relative, lambda: self._verify(relative))
        except Exception:  # noqa: BLE001 -- observing an edit cannot affect its result
            return

    def _verify(self, relative: str) -> None:
        if not self.enabled():
            return
        recipes = [r for r in self._recipes.values() if _clean_text(r.id) and _clean_text(r.description)]
        if not recipes:
            return
        state = {"edited_paths": [relative], "recipes": [{"id": r.id, "description": r.description} for r in recipes]}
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
                if not self.enabled():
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
        except Exception:  # noqa: BLE001 -- an invalid decision cannot schedule a recipe
            self._count("jev_errors")
            return
        for _, recipe in sorted(ranked, key=lambda item: item[0], reverse=True)[:MAX_RUNS_PER_EDIT]:
            if self.enabled():
                self._execute(recipe)

    def _execute(self, recipe: Recipe) -> None:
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
                if not self.enabled():
                    return
                run = subprocess.run(recipe.argv, cwd=snapshot, env=env, shell=False, capture_output=True,
                                     text=True, timeout=recipe.timeout_seconds, check=False)
                output = (run.stdout + run.stderr)[:MAX_OUTPUT_CHARS]
            result = json.dumps({"output": output, "exit_code": run.returncode}, ensure_ascii=False)
            if self.enabled():
                with self._lock:
                    if not self._closed:
                        key = (recipe.command, identity)
                        self._cache[key] = (time.monotonic() + TTL_SECONDS, result)
                        self._cache.move_to_end(key)
                        if len(self._cache) > MAX_ENTRIES:
                            self._cache.popitem(last=False)
                        self._counts["runs_completed"] += 1
        except Exception:  # noqa: BLE001 -- failed speculation leaves normal tool dispatch intact
            self._count("runs_failed")

    def tool_execution(self, tool_name="", args=None, next_call=None, **_kwargs) -> Any:
        try:
            if tool_name == "terminal" and self.enabled() and isinstance(args, Mapping):
                if (result := self._lookup(args)) is not None:
                    return result
        except Exception:  # noqa: BLE001 -- fail open without catching downstream exceptions
            pass
        return next_call(args)

    def _lookup(self, args: Mapping) -> str | None:
        if args.get("timeout") is not None or any(
            args.get(key) for key in ("background", "pty", "notify", "notify_on_complete")
        ):
            return None
        workdir = args.get("workdir")
        if workdir in (None, ""):
            if self._cwd().resolve(strict=True) != self._root:
                return None
        else:
            if not isinstance(workdir, str):
                return None
            target = self._root / Path(workdir)
            if not _paths_without_links(target) or target.resolve(strict=True) != self._root:
                return None
        recipe = self._recipes.get(" ".join(str(args.get("command") or "").split()))
        if recipe is None:
            return None
        identity = _workspace_digest(self._root, recipe, *_execution_env(recipe))
        if not self.enabled():
            return None
        with self._lock:
            now = time.monotonic()
            result = self._cache.get((recipe.command, identity))
            if result is not None and result[0] > now:
                self._counts["cache_hits"] += 1
                return result[1]
            stale = any(command == recipe.command and expires > now
                        for (command, _), (expires, _) in self._cache.items())
            self._counts["stale_misses" if stale else "cache_misses"] += 1
        return None
