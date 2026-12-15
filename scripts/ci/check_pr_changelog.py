#!/usr/bin/env python3
"""Offline stdlib gate enforcing PR changelog evidence for shipped surfaces.

Reads PR metadata from a local GitHub event JSON file (GITHUB_EVENT_PATH) or
explicit CLI flags, diffs the PR test merge commit against its first parent
after verifying commit identity against the event, and emits closed-set
diagnostics without echoing untrusted filenames, PR bodies, or bullets.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
LEVEL2_HEADING_RE = re.compile(r"^##[ \t]+(.+?)[ \t]*(?:#+[ \t]*)?$")
VERSION_HEADING_RE = re.compile(
    r"^v?([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)(?:[ \t]+\([^)\r\n]+\))?$"
)
PLUGIN_VERSION_RE = re.compile(r"(?m)^\s*version:\s*([^#\r\n]+)")
BULLET_LINE_RE = re.compile(r"^[ \t]*[-*+](?:[ \t]+(.*)|[ \t]*)$")
HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+")
FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
INTERNAL_ONLY_RE = re.compile(
    r"^[ \t]*Changelog:[ \t]*internal-only(?:[ \t]*(?::|--|—|–|-)[ \t]*(.*)|[ \t]*)$",
    re.IGNORECASE,
)
WRAPPER_PLACEHOLDER_RE = re.compile(r"^(?:<[^<>\r\n]+>|\[[^\[\]\r\n]+\])$")

EXACT_TEMPLATE_PLACEHOLDER = "<specific reason user behavior is unchanged>"
STUB_VALUES = frozenset({"tbd", "todo", "wip", "fixme", "n/a", "na", "none", "placeholder"})
RATIONALE_STUBS = STUB_VALUES | frozenset({"internal", "internal-only", "internal only"})

SHIPPED_PREFIXES: tuple[tuple[str, str], ...] = (
    ("hermes_switchyard/skills/", "skills"),
    ("skills/", "skills"),
    ("hermes_switchyard/", "runtime"),
    ("desktop/", "desktop"),
)
SHIPPED_EXACT_FILES: dict[str, str] = {
    "__init__.py": "entrypoint",
    "plugin.yaml": "manifest",
    "after-install.md": "operator_guide",
    "docs/setup.md": "operator_guide",
    "docs/configuration.md": "operator_guide",
    "docs/first-run.md": "operator_guide",
    "docs/automatic-setup.md": "operator_guide",
}

REMEDIATION_HINTS: dict[str, str] = {
    "invalid_event_payload": "Provide a valid pull_request event JSON with 40-char base.sha and head.sha.",
    "checkout_identity_mismatch": "Check out the exact PR test merge commit with fetch-depth: 3 matching event SHAs.",
    "invalid_git_range": "Provide two distinct valid Git commit SHAs for base and head.",
    "missing_changelog_file": "Keep a valid UTF-8 CHANGELOG.md at the repository root.",
    "duplicate_unreleased_heading": "Keep a single '## Unreleased' heading in CHANGELOG.md.",
    "missing_unreleased_heading": "Keep a '## Unreleased' section in CHANGELOG.md.",
    "missing_unreleased_changelog_entry": (
        "Add or update a bullet under '## Unreleased' in CHANGELOG.md, or add one visible "
        f"standalone line in the PR description: 'Changelog: internal-only — {EXACT_TEMPLATE_PLACEHOLDER}'."
    ),
    "changelog_only_outside_unreleased": (
        "Update '## Unreleased' in CHANGELOG.md (or fold '## Unreleased' into a new version heading matching plugin.yaml)."
    ),
    "changelog_whitespace_or_noop_edit": (
        "Add or update a bullet under '## Unreleased' in CHANGELOG.md (whitespace, comments, or deletions alone do not pass)."
    ),
    "changelog_placeholder_entry": "Replace empty or placeholder bullets under '## Unreleased' with a real note.",
    "invalid_internal_only_rationale": (
        f"Use one visible standalone line without placeholders: 'Changelog: internal-only — {EXACT_TEMPLATE_PLACEHOLDER}'."
    ),
}


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    reason: str
    changed_files_count: int = 0
    shipped_files_count: int = 0
    shipped_surfaces: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": "passed" if self.ok else "failed",
            "reason": self.reason,
            "changed_files_count": self.changed_files_count,
            "shipped_files_count": self.shipped_files_count,
            "shipped_surfaces": list(self.shipped_surfaces),
        }


def _normalize_newlines(text: str) -> str:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _strip_html_comments(text: str) -> str:
    out: list[str] = []
    pos = 0
    while pos < len(text):
        start = text.find("<!--", pos)
        if start == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end == -1:
            break
        pos = end + 3
    return "".join(out)


def _normalize_repo_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def classify_shipped_surface(path: str) -> str | None:
    folded = _normalize_repo_path(path).casefold()
    if folded in SHIPPED_EXACT_FILES:
        return SHIPPED_EXACT_FILES[folded]
    for prefix, bucket in SHIPPED_PREFIXES:
        if folded.startswith(prefix):
            return bucket
    return None


def _is_stub_or_placeholder(text: str, *, stubs: frozenset[str]) -> bool:
    normalized = " ".join(text.strip().split())
    if not normalized or not any(ch.isalnum() for ch in normalized):
        return True
    if EXACT_TEMPLATE_PLACEHOLDER in normalized.casefold():
        return True
    if WRAPPER_PLACEHOLDER_RE.fullmatch(normalized):
        return True
    return normalized.strip("`\"' ").rstrip(".:;!?").casefold() in stubs


def _iter_non_fenced_lines(text: str) -> Iterable[tuple[int, str]]:
    """Yield (line_index, line) outside Markdown fenced code blocks."""
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(text.split("\n")):
        match = FENCE_RE.match(line)
        if match is not None:
            marker = match.group(1)
            if not fence_char:
                fence_char, fence_len = marker[0], len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and not line[match.end() :].strip():
                fence_char, fence_len = "", 0
                continue
        if not fence_char:
            yield idx, line


def _parse_level2_sections(text: str) -> list[tuple[str, str]]:
    cleaned = _strip_html_comments(_normalize_newlines(text))
    lines = cleaned.split("\n")
    headings = [
        (idx, m.group(1).strip())
        for idx, line in _iter_non_fenced_lines(cleaned)
        if (m := LEVEL2_HEADING_RE.match(line)) is not None
    ]
    return [
        (title, "\n".join(lines[idx + 1 : headings[i + 1][0] if i + 1 < len(headings) else len(lines)]))
        for i, (idx, title) in enumerate(headings)
    ]


def extract_bullets(section_body: str) -> list[str]:
    bullets: list[str] = []
    current: list[str] | None = None
    cleaned = _strip_html_comments(_normalize_newlines(section_body))
    for _idx, line in _iter_non_fenced_lines(cleaned):
        if not line.strip() or HEADING_RE.match(line):
            if current is not None:
                bullets.append(" ".join(" ".join(current).split()))
                current = None
            continue
        match = BULLET_LINE_RE.match(line)
        if match is not None:
            if current is not None:
                bullets.append(" ".join(" ".join(current).split()))
            item = (match.group(1) or "").strip()
            current = [item] if item else []
        elif current is not None:
            current.append(line.strip())
    if current is not None:
        bullets.append(" ".join(" ".join(current).split()))
    return bullets


def parse_internal_only_rationale(pr_body: str) -> tuple[str, bool]:
    cleaned = _strip_html_comments(_normalize_newlines(pr_body))
    matches = [
        (m.group(1) or "").strip()
        for _idx, line in _iter_non_fenced_lines(cleaned)
        if (m := INTERNAL_ONLY_RE.match(line)) is not None
    ]
    if not matches:
        return "absent", False
    if len(matches) != 1 or _is_stub_or_placeholder(matches[0], stubs=RATIONALE_STUBS):
        return "invalid", False
    return "valid", True


def _extract_plugin_version(plugin_yaml_text: str | None) -> str | None:
    if not plugin_yaml_text:
        return None
    match = PLUGIN_VERSION_RE.search(_normalize_newlines(plugin_yaml_text))
    if match is None:
        return None
    value = match.group(1).strip().strip("'\"")
    return value or None


def _is_release_preparation_fold(
    base_sections: list[tuple[str, str]],
    head_sections: list[tuple[str, str]],
    base_unreleased_bullets: list[str],
    head_unreleased_bullets: list[str],
    head_plugin_version: str | None,
) -> bool:
    if not base_unreleased_bullets or head_unreleased_bullets:
        return False
    unreleased_idx = [i for i, (t, _) in enumerate(head_sections) if t.casefold() == "unreleased"]
    if len(unreleased_idx) != 1 or unreleased_idx[0] + 1 >= len(head_sections):
        return False
    next_title, next_body = head_sections[unreleased_idx[0] + 1]
    version_match = VERSION_HEADING_RE.fullmatch(next_title)
    if version_match is None:
        return False
    new_version = version_match.group(1)
    for title, _ in base_sections:
        existing = VERSION_HEADING_RE.fullmatch(title)
        if title.casefold() == next_title.casefold() or (existing and existing.group(1) == new_version):
            return False
    if head_plugin_version is None or new_version != head_plugin_version:
        return False
    return any(not _is_stub_or_placeholder(b, stubs=STUB_VALUES) for b in extract_bullets(next_body))


def evaluate_pr_changelog(
    changed_files: Iterable[str],
    base_changelog: str | None,
    head_changelog: str | None,
    pr_body: str,
    *,
    head_plugin_yaml: str | None = None,
) -> CheckResult:
    files = [_normalize_repo_path(p) for p in changed_files if p]
    shipped_buckets = {b for f in files if (b := classify_shipped_surface(f)) is not None}
    shipped_count = sum(1 for f in files if classify_shipped_surface(f) is not None)
    changelog_changed = any(f.casefold() == "changelog.md" for f in files)
    surfaces = tuple(sorted(shipped_buckets))

    def _res(ok: bool, reason: str) -> CheckResult:
        return CheckResult(ok, reason, len(files), shipped_count, surfaces)

    if shipped_count == 0:
        return _res(True, "no_shipped_surface_changes")
    if head_changelog is None:
        return _res(False, "missing_changelog_file")

    head_sections = _parse_level2_sections(head_changelog)
    head_unreleased = [body for title, body in head_sections if title.casefold() == "unreleased"]
    if len(head_unreleased) > 1:
        return _res(False, "duplicate_unreleased_heading")
    if not head_unreleased:
        return _res(False, "missing_unreleased_heading")

    base_sections = _parse_level2_sections(base_changelog or "")
    base_unreleased_body = next(
        (body for title, body in base_sections if title.casefold() == "unreleased"), ""
    )
    head_unreleased_body = head_unreleased[0]
    base_bullets = extract_bullets(base_unreleased_body)
    head_bullets = extract_bullets(head_unreleased_body)

    if changelog_changed:
        base_set = {b for b in base_bullets if b}
        added_or_updated = [b for b in head_bullets if b and b not in base_set]
        if added_or_updated:
            if any(_is_stub_or_placeholder(b, stubs=STUB_VALUES) for b in added_or_updated):
                return _res(False, "changelog_placeholder_entry")
            return _res(True, "unreleased_changelog_updated")
        if _is_release_preparation_fold(
            base_sections,
            head_sections,
            base_bullets,
            head_bullets,
            _extract_plugin_version(head_plugin_yaml),
        ):
            return _res(True, "release_preparation_fold")

    rationale_state, rationale_ok = parse_internal_only_rationale(pr_body)
    if rationale_ok:
        return _res(True, "internal_only_rationale")
    if rationale_state == "invalid":
        return _res(False, "invalid_internal_only_rationale")
    if not changelog_changed:
        return _res(False, "missing_unreleased_changelog_entry")

    if (
        _normalize_newlines(base_changelog or "") != _normalize_newlines(head_changelog)
        and _normalize_newlines(base_unreleased_body) == _normalize_newlines(head_unreleased_body)
    ):
        return _res(False, "changelog_only_outside_unreleased")
    return _res(False, "changelog_whitespace_or_noop_edit")


_GIT_REPO_LOCATION_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
    }
)


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_LOCATION_ENV}
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        check=False,
        timeout=30,
        env=env,
    )


def _git_resolve_commit(repo_root: Path, rev: str) -> str | None:
    proc = _run_git(repo_root, "rev-parse", "--verify", f"{rev}^{{commit}}")
    sha = proc.stdout.decode("ascii", errors="replace").strip().lower()
    return sha if proc.returncode == 0 and SHA_RE.fullmatch(sha) else None


def _git_resolve_tree(repo_root: Path, rev: str) -> str | None:
    proc = _run_git(repo_root, "rev-parse", "--verify", f"{rev}^{{tree}}")
    sha = proc.stdout.decode("ascii", errors="replace").strip().lower()
    return sha if proc.returncode == 0 and SHA_RE.fullmatch(sha) else None


def _git_commit_parents(repo_root: Path, commit_sha: str) -> list[str] | None:
    proc = _run_git(repo_root, "rev-list", "--parents", "-n", "1", commit_sha)
    tokens = proc.stdout.decode("ascii", errors="replace").strip().split()
    if proc.returncode != 0 or not tokens or tokens[0] != commit_sha:
        return None
    parents = tokens[1:]
    return parents if all(SHA_RE.fullmatch(p) for p in parents) else None


def _is_stacked_base_merge(repo_root: Path, first_parent: str, event_base_sha: str) -> bool:
    """Accept GitHub's native stacked-PR synthetic base merge commit.

    In a GitHub native PR stack (base PR -> this PR), refs/pull/<N>/merge has
    parents [refs/pull/<base>/merge, this_head] instead of [base_head, this_head].
    Accept only when first_parent is a 2-parent merge whose second parent is the
    exact event_base_sha and whose tree equals event_base_sha's tree, so diffing
    first_parent..HEAD compares strictly this layer.
    """
    base_parents = _git_commit_parents(repo_root, first_parent)
    if base_parents is None or len(base_parents) != 2:
        return False
    if base_parents[1] != event_base_sha or base_parents[0] == event_base_sha:
        return False
    first_parent_tree = _git_resolve_tree(repo_root, first_parent)
    event_base_tree = _git_resolve_tree(repo_root, event_base_sha)
    return (
        first_parent_tree is not None
        and event_base_tree is not None
        and first_parent_tree == event_base_tree
    )


def _git_read_blob_text(repo_root: Path, rev: str, relative_path: str) -> str | None:
    proc = _run_git(repo_root, "show", f"{rev}:{relative_path}")
    if proc.returncode != 0:
        return None
    try:
        return proc.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None


def _load_pull_request_event(event_path: Path) -> tuple[str, str, str] | None:
    try:
        data = json.loads(event_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    pr = data.get("pull_request") if isinstance(data, dict) else None
    if not isinstance(pr, dict):
        return None
    base, head = pr.get("base"), pr.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        return None
    base_sha, head_sha = base.get("sha"), head.get("sha")
    if not isinstance(base_sha, str) or not isinstance(head_sha, str):
        return None
    base_sha, head_sha = base_sha.strip().lower(), head_sha.strip().lower()
    if not SHA_RE.fullmatch(base_sha) or not SHA_RE.fullmatch(head_sha):
        return None
    body = pr.get("body")
    if body is not None and not isinstance(body, str):
        return None
    return base_sha, head_sha, body or ""


def check_from_git_range(
    repo_root: Path, base_rev: str, head_rev: str, pr_body: str = ""
) -> CheckResult:
    base_sha = _git_resolve_commit(repo_root, base_rev)
    head_sha = _git_resolve_commit(repo_root, head_rev)
    if base_sha is None or head_sha is None or base_sha == head_sha:
        return CheckResult(False, "invalid_git_range")
    diff = _run_git(repo_root, "diff", "--no-renames", "--name-only", "-z", base_sha, head_sha, "--")
    if diff.returncode != 0:
        return CheckResult(False, "invalid_git_range")
    changed = [raw.decode("utf-8", errors="surrogateescape") for raw in diff.stdout.split(b"\0") if raw]
    return evaluate_pr_changelog(
        changed_files=changed,
        base_changelog=_git_read_blob_text(repo_root, base_sha, "CHANGELOG.md"),
        head_changelog=_git_read_blob_text(repo_root, head_sha, "CHANGELOG.md"),
        pr_body=pr_body,
        head_plugin_yaml=_git_read_blob_text(repo_root, head_sha, "plugin.yaml"),
    )


def check_from_github_event(
    repo_root: Path, event_path: Path, expected_sha: str | None = None
) -> CheckResult:
    parsed = _load_pull_request_event(event_path)
    if parsed is None:
        return CheckResult(False, "invalid_event_payload")
    event_base_sha, event_head_sha, pr_body = parsed

    checked_out_head = _git_resolve_commit(repo_root, "HEAD")
    if checked_out_head is None:
        return CheckResult(False, "checkout_identity_mismatch")
    if expected_sha is not None:
        norm = expected_sha.strip().lower()
        if not SHA_RE.fullmatch(norm) or checked_out_head != norm:
            return CheckResult(False, "checkout_identity_mismatch")

    parents = _git_commit_parents(repo_root, checked_out_head)
    if parents is None or len(parents) != 2:
        return CheckResult(False, "checkout_identity_mismatch")
    first_parent, second_parent = parents
    if second_parent != event_head_sha:
        return CheckResult(False, "checkout_identity_mismatch")
    if first_parent != event_base_sha and not _is_stacked_base_merge(
        repo_root, first_parent, event_base_sha
    ):
        return CheckResult(False, "checkout_identity_mismatch")

    return check_from_git_range(repo_root, first_parent, checked_out_head, pr_body=pr_body)


def format_result_text(result: CheckResult) -> str:
    surfaces = ",".join(result.shipped_surfaces) if result.shipped_surfaces else "none"
    lines = [
        f"status={'passed' if result.ok else 'failed'} reason={result.reason} "
        f"changed_files={result.changed_files_count} shipped_files={result.shipped_files_count} "
        f"shipped_surfaces={surfaces}"
    ]
    if not result.ok and (hint := REMEDIATION_HINTS.get(result.reason)):
        lines.append(f"guidance: {hint}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify PR changelog evidence.")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--event-path", type=Path, default=None)
    parser.add_argument("--expected-sha", default=None)
    parser.add_argument("--base", default=None)
    parser.add_argument("--head", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()

    if args.base is not None or args.head is not None:
        result = (
            check_from_git_range(repo_root, args.base, args.head)
            if args.base and args.head
            else CheckResult(False, "invalid_git_range")
        )
    else:
        env_event = os.environ.get("GITHUB_EVENT_PATH", "").strip()
        event_path = args.event_path or (Path(env_event) if env_event else None)
        expected_sha = args.expected_sha or os.environ.get("GITHUB_SHA", "").strip() or None
        result = (
            check_from_github_event(repo_root, event_path, expected_sha=expected_sha)
            if event_path is not None
            else CheckResult(False, "invalid_event_payload")
        )

    out = json.dumps(result.to_dict(), sort_keys=True) + "\n" if args.json else format_result_text(result)
    sys.stdout.write(out)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
