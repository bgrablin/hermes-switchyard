"""Offline synthetic tests for scripts/ci/check_pr_changelog.py."""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from scripts.ci import check_pr_changelog as checker

REPO_ROOT = Path(__file__).resolve().parent.parent
PR_TEMPLATE_PATH = REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"

BASE_CHANGELOG = (
    "# Changelog\n\n"
    "## Unreleased\n\n"
    "- Existing unreleased note. (#300)\n\n"
    "## 0.7.0 (2026-12-10)\n\n"
    "- Prior release note. (#299)\n"
)
BASE_PLUGIN_YAML = "name: hermes-switchyard\nversion: 0.7.0\nmanifest_version: 1\n"


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "--quiet", "-b", "main")
    _git(repo, "config", "user.name", "Changelog Fixture")
    _git(repo, "config", "user.email", "changelog-fixture@example.invalid")
    _git(repo, "config", "core.autocrlf", "false")


def _write_files(repo: Path, files: dict[str, str | bytes | None]) -> None:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            if target.exists():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "--no-verify", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "--verify", "HEAD")


def _create_pr_merge_checkout(
    base_dir: Path,
    *,
    base_files: dict[str, str | bytes],
    pr_files: dict[str, str | bytes | None],
    stacked_files: dict[str, str | bytes | None] | None = None,
) -> tuple[Path, str, str, str]:
    """Create a depth-2 detached PR merge checkout with no origin/main ref."""
    origin = base_dir / "origin"
    _init_repo(origin)
    _write_files(origin, base_files)
    _commit(origin, "base")

    if stacked_files is not None:
        _git(origin, "checkout", "-q", "-b", "parent-pr")
        _write_files(origin, pr_files)
        target_base_sha = _commit(origin, "parent-pr")
        target_base_branch = "parent-pr"
        _git(origin, "checkout", "-q", "-b", "child-pr")
        _write_files(origin, stacked_files)
        pr_head_sha = _commit(origin, "child-pr")
    else:
        target_base_sha = _git(origin, "rev-parse", "--verify", "HEAD")
        target_base_branch = "main"
        _git(origin, "checkout", "-q", "-b", "feature")
        _write_files(origin, pr_files)
        pr_head_sha = _commit(origin, "feature")

    _git(origin, "checkout", "-q", target_base_branch)
    _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "merge", pr_head_sha)
    merge_sha = _git(origin, "rev-parse", "--verify", "HEAD")
    _git(origin, "update-ref", "refs/pull/42/merge", merge_sha)

    checkout = base_dir / "checkout"
    checkout.mkdir(parents=True, exist_ok=True)
    _git(checkout, "init", "--quiet")
    _git(checkout, "remote", "add", "origin", origin.as_uri())
    _git(checkout, "fetch", "--no-tags", "--depth=2", "origin", "refs/pull/42/merge")
    _git(checkout, "checkout", "--quiet", "--detach", "FETCH_HEAD")
    return checkout, target_base_sha, pr_head_sha, merge_sha


def _write_event(path: Path, *, base_sha: str, head_sha: str, body: object = "") -> Path:
    payload = {"pull_request": {"base": {"sha": base_sha}, "head": {"sha": head_sha}, "body": body}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class PrChangelogPolicyTests(unittest.TestCase):
    def test_shipped_surface_classification(self):
        cases = (
            ("hermes_switchyard/predictive_projection.py", "runtime"),
            ("hermes_switchyard/new_mod.py", "runtime"),
            ("hermes_switchyard/skills/hermes-switchyard-operations/SKILL.md", "skills"),
            ("skills/new/SKILL.md", "skills"),
            ("desktop/plugin.js", "desktop"),
            ("__init__.py", "entrypoint"),
            ("plugin.yaml", "manifest"),
            ("after-install.md", "operator_guide"),
            ("docs/CONFIGURATION.md", "operator_guide"),
            ("docs/SETUP.md", "operator_guide"),
            ("tests/test_pr_changelog.py", None),
            (".github/workflows/pr-changelog.yml", None),
            ("ruff.toml", None),
            ("scripts/check_portability.py", None),
            ("CONTRIBUTING.md", None),
            ("docs/CI.md", None),
            ("CHANGELOG.md", None),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                self.assertEqual(checker.classify_shipped_surface(path), expected)

    def test_valid_short_and_normal_unreleased_bullets_including_crlf_and_edits(self):
        valid_bullets = (
            "- Preserve CRLF.",
            "- Fix `wow`.",
            "- Parse TODO files cleanly.",
            "- Handle CRLF and `mcp__<server>__<tool>` names in projection.",
            "- \u4fee\u6b63\u6539\u884c\u30b3\u30fc\u30c9\u51e6\u7406\u3002",
        )
        for bullet in valid_bullets:
            with self.subTest(bullet=bullet):
                head = BASE_CHANGELOG.replace("## Unreleased\n\n", f"## Unreleased\n\n{bullet}\n")
                res = checker.evaluate_pr_changelog(
                    ["hermes_switchyard/runtime.py", "CHANGELOG.md"],
                    BASE_CHANGELOG,
                    head,
                    "",
                    head_plugin_yaml=BASE_PLUGIN_YAML,
                )
                self.assertTrue(res.ok)
                self.assertEqual(res.reason, "unreleased_changelog_updated")

        # Windows CRLF + UTF-8 BOM and editing an existing bullet.
        edited = BASE_CHANGELOG.replace(
            "- Existing unreleased note. (#300)\n",
            "- Existing unreleased note with CRLF support. (#300)\n",
        )
        res = checker.evaluate_pr_changelog(
            ["hermes_switchyard/runtime.py", "CHANGELOG.md"],
            "\ufeff" + BASE_CHANGELOG.replace("\n", "\r\n"),
            "\ufeff" + edited.replace("\n", "\r\n"),
            "",
            head_plugin_yaml=BASE_PLUGIN_YAML,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.reason, "unreleased_changelog_updated")

    def test_rejects_missing_old_release_whitespace_stub_and_structural_failures(self):
        cases = (
            ("missing_changelog_edit", ["hermes_switchyard/a.py"], BASE_CHANGELOG, "missing_unreleased_changelog_entry"),
            (
                "old_release_only",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("Prior release note.", "Edited prior release note."),
                "changelog_only_outside_unreleased",
            ),
            (
                "crlf_only",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("\n", "\r\n"),
                "changelog_whitespace_or_noop_edit",
            ),
            (
                "whitespace_and_blank_lines",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("## Unreleased\n\n", "## Unreleased\n\n\n  \n"),
                "changelog_whitespace_or_noop_edit",
            ),
            (
                "comment_wrapped_unreleased",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace(
                    "## Unreleased\n\n- Existing unreleased note. (#300)\n",
                    "<!--\n## Unreleased\n\n- Existing unreleased note. (#300)\n-->\n",
                ),
                "missing_unreleased_heading",
            ),
            (
                "fenced_code_bullet_only",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace(
                    "## Unreleased\n\n",
                    "## Unreleased\n\n```markdown\n- Fixed runtime in example.\n```\n\n",
                ),
                "changelog_whitespace_or_noop_edit",
            ),
            (
                "comment_only",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("## Unreleased\n\n", "## Unreleased\n\n<!-- note -->\n"),
                "changelog_whitespace_or_noop_edit",
            ),
            (
                "line_rewrap_only",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("- Existing unreleased note.", "- Existing\n  unreleased note."),
                "changelog_whitespace_or_noop_edit",
            ),
            (
                "deleted_bullet_only",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("- Existing unreleased note. (#300)\n", ""),
                "changelog_whitespace_or_noop_edit",
            ),
            (
                "empty_bullet",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("## Unreleased\n\n", "## Unreleased\n\n-   \n"),
                "changelog_whitespace_or_noop_edit",
            ),
            (
                "stub_tbd",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("## Unreleased\n\n", "## Unreleased\n\n- TBD\n"),
                "changelog_placeholder_entry",
            ),
            (
                "stub_template_brackets",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("## Unreleased\n\n", "## Unreleased\n\n- <describe change>\n"),
                "changelog_placeholder_entry",
            ),
            (
                "stub_punctuation_only",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG.replace("## Unreleased\n\n", "## Unreleased\n\n- ...\n"),
                "changelog_placeholder_entry",
            ),
            ("deleted_changelog", ["hermes_switchyard/a.py", "CHANGELOG.md"], None, "missing_changelog_file"),
            (
                "missing_unreleased",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                "# Changelog\n\n## 0.7.0 (2026-12-10)\n\n- Prior.\n",
                "missing_unreleased_heading",
            ),
            (
                "duplicate_unreleased",
                ["hermes_switchyard/a.py", "CHANGELOG.md"],
                BASE_CHANGELOG + "\n## Unreleased\n\n- Dup.\n",
                "duplicate_unreleased_heading",
            ),
        )
        for label, files, head_cl, expected_reason in cases:
            with self.subTest(label=label):
                res = checker.evaluate_pr_changelog(
                    files, BASE_CHANGELOG, head_cl, "", head_plugin_yaml=BASE_PLUGIN_YAML
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.reason, expected_reason)

    def test_release_fold_passes_when_matching_plugin_version_and_fails_otherwise(self):
        folded = (
            "# Changelog\n\n## Unreleased\n\n"
            "## 0.7.1 (2026-12-16)\n\n- Existing unreleased note. (#300)\n\n"
            "## 0.7.0 (2026-12-10)\n\n- Prior release note. (#299)\n"
        )
        ok_res = checker.evaluate_pr_changelog(
            ["plugin.yaml", "CHANGELOG.md"],
            BASE_CHANGELOG,
            folded,
            "",
            head_plugin_yaml=BASE_PLUGIN_YAML.replace("0.7.0", "0.7.1"),
        )
        self.assertTrue(ok_res.ok)
        self.assertEqual(ok_res.reason, "release_preparation_fold")

        bad_res = checker.evaluate_pr_changelog(
            ["hermes_switchyard/a.py", "CHANGELOG.md"],
            BASE_CHANGELOG,
            folded,
            "",
            head_plugin_yaml=BASE_PLUGIN_YAML,
        )
        self.assertFalse(bad_res.ok)
        self.assertEqual(bad_res.reason, "changelog_whitespace_or_noop_edit")

        missing_manifest = checker.evaluate_pr_changelog(
            ["plugin.yaml", "CHANGELOG.md"],
            BASE_CHANGELOG,
            folded,
            "",
            head_plugin_yaml=None,
        )
        self.assertFalse(missing_manifest.ok)
        self.assertEqual(missing_manifest.reason, "changelog_whitespace_or_noop_edit")

    def test_internal_only_rationale_and_template_defaults(self):
        template = PR_TEMPLATE_PATH.read_text(encoding="utf-8")
        for label, body, expected in (
            ("template_verbatim", template, ("absent", False)),
            ("template_checked", template.replace("- [ ]", "- [x]"), ("absent", False)),
            ("checkbox_prefix", "- [x] Changelog: internal-only — Rename private helper.", ("absent", False)),
            ("commented", "<!-- Changelog: internal-only — Rename private helper. -->", ("absent", False)),
            ("fenced", "```\nChangelog: internal-only — Rename private helper.\n```", ("absent", False)),
            (
                "nested_four_backtick_fence",
                "````markdown\n```\nChangelog: internal-only — Rename private helper.\n````",
                ("absent", False),
            ),
            ("exact_placeholder", f"Changelog: internal-only — {checker.EXACT_TEMPLATE_PLACEHOLDER}", ("invalid", False)),
            ("stub_tbd", "Changelog: internal-only — TBD", ("invalid", False)),
            ("stub_internal_only", "Changelog: internal-only — internal-only", ("invalid", False)),
            ("empty_reason", "Changelog: internal-only —   ", ("invalid", False)),
            ("duplicate_lines", "Changelog: internal-only — One.\nChangelog: internal-only — Two.", ("invalid", False)),
            ("valid_emdash", "Changelog: internal-only — Rename private helper.", ("valid", True)),
            ("valid_crlf_colon", "Summary\r\nChangelog: internal-only: Fix comment typo.\r\n", ("valid", True)),
        ):
            with self.subTest(label=label):
                self.assertEqual(checker.parse_internal_only_rationale(body), expected)


class PrChangelogGitAndEventTests(unittest.TestCase):
    def test_depth2_merge_checkout_without_origin_main_and_internal_rationale(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            checkout, base_sha, head_sha, merge_sha = _create_pr_merge_checkout(
                tmp_path,
                base_files={"CHANGELOG.md": BASE_CHANGELOG, "plugin.yaml": BASE_PLUGIN_YAML, "hermes_switchyard/a.py": "X = 1\n"},
                pr_files={"hermes_switchyard/a.py": "X = 2\n"},
            )
            self.assertNotEqual(
                subprocess.run(
                    ["git", "-C", str(checkout), "rev-parse", "--verify", "origin/main"],
                    capture_output=True,
                    env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                ).returncode,
                0,
            )
            ev = _write_event(tmp_path / "ev.json", base_sha=base_sha, head_sha=head_sha, body=None)
            self.assertEqual(
                checker.check_from_github_event(checkout, ev, expected_sha=merge_sha).reason,
                "missing_unreleased_changelog_entry",
            )
            _write_event(ev, base_sha=base_sha, head_sha=head_sha, body="Changelog: internal-only — Rename private constant.")
            res = checker.check_from_github_event(checkout, ev, expected_sha=merge_sha)
            self.assertTrue(res.ok)
            self.assertEqual(res.reason, "internal_only_rationale")

    def test_internal_only_pr_and_stacked_pr_diffs(self):
        parent_cl = BASE_CHANGELOG.replace("## Unreleased\n\n", "## Unreleased\n\n- Parent PR change.\n")
        child_cl = parent_cl.replace("- Parent PR change.\n", "- Parent PR change.\n- Child PR change.\n")

        # Tests/CI only needs no changelog entry.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            checkout, base_sha, head_sha, merge_sha = _create_pr_merge_checkout(
                tmp_path,
                base_files={"CHANGELOG.md": BASE_CHANGELOG, "ruff.toml": "x\n", "tests/t.py": "1\n"},
                pr_files={"ruff.toml": "y\n", "tests/t.py": "2\n", ".github/workflows/ci.yml": "z\n"},
            )
            ev = _write_event(tmp_path / "ev.json", base_sha=base_sha, head_sha=head_sha)
            res = checker.check_from_github_event(checkout, ev, expected_sha=merge_sha)
            self.assertTrue(res.ok)
            self.assertEqual(res.reason, "no_shipped_surface_changes")

        # Stacked child PR touching runtime without its own bullet fails despite parent PR's bullet.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            checkout, base_sha, head_sha, merge_sha = _create_pr_merge_checkout(
                tmp_path,
                base_files={"CHANGELOG.md": BASE_CHANGELOG, "hermes_switchyard/a.py": "1\n", "hermes_switchyard/b.py": "1\n"},
                pr_files={"hermes_switchyard/a.py": "2\n", "CHANGELOG.md": parent_cl},
                stacked_files={"hermes_switchyard/b.py": "2\n"},
            )
            ev = _write_event(tmp_path / "ev.json", base_sha=base_sha, head_sha=head_sha)
            res = checker.check_from_github_event(checkout, ev, expected_sha=merge_sha)
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "missing_unreleased_changelog_entry")

        # Stacked child PR with its own bullet passes.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            checkout, base_sha, head_sha, merge_sha = _create_pr_merge_checkout(
                tmp_path,
                base_files={"CHANGELOG.md": BASE_CHANGELOG, "hermes_switchyard/a.py": "1\n", "hermes_switchyard/b.py": "1\n"},
                pr_files={"hermes_switchyard/a.py": "2\n", "CHANGELOG.md": parent_cl},
                stacked_files={"hermes_switchyard/b.py": "2\n", "CHANGELOG.md": child_cl},
            )
            ev = _write_event(tmp_path / "ev.json", base_sha=base_sha, head_sha=head_sha)
            res = checker.check_from_github_event(checkout, ev, expected_sha=merge_sha)
            self.assertTrue(res.ok)
            self.assertEqual(res.reason, "unreleased_changelog_updated")

    def test_incorrect_base_head_empty_event_and_redacted_diagnostics(self):
        wrong_sha = "f" * 40
        canary_file = "hermes_switchyard/canary_file_987.py"
        canary_body = "CANARY_BODY_771"
        canary_bullet = "CANARY_BULLET_993"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            checkout, base_sha, head_sha, merge_sha = _create_pr_merge_checkout(
                tmp_path,
                base_files={"CHANGELOG.md": BASE_CHANGELOG, "plugin.yaml": BASE_PLUGIN_YAML},
                pr_files={canary_file: "X = 1\n", "CHANGELOG.md": BASE_CHANGELOG.replace("## Unreleased\n\n", f"## Unreleased\n\n- <{canary_bullet}>\n")},
            )
            for label, payload in (("missing", None), ("empty", ""), ("empty_obj", "{}"), ("bad_body", json.dumps({"pull_request": {"base": {"sha": base_sha}, "head": {"sha": head_sha}, "body": 123}}))):
                with self.subTest(label=label):
                    ev = tmp_path / f"{label}.json"
                    if payload is not None:
                        ev.write_text(payload, encoding="utf-8")
                    self.assertEqual(
                        checker.check_from_github_event(checkout, ev, expected_sha=merge_sha).reason,
                        "invalid_event_payload",
                    )

            for label, b_sha, h_sha, m_sha in (
                ("wrong_base", wrong_sha, head_sha, merge_sha),
                ("wrong_head", base_sha, wrong_sha, merge_sha),
                ("wrong_merge", base_sha, head_sha, wrong_sha),
            ):
                with self.subTest(label=label):
                    ev = _write_event(tmp_path / f"{label}.json", base_sha=b_sha, head_sha=h_sha)
                    self.assertEqual(
                        checker.check_from_github_event(checkout, ev, expected_sha=m_sha).reason,
                        "checkout_identity_mismatch",
                    )

            # Non-merge checkout and identical CLI range fail closed.
            plain = tmp_path / "plain"
            _init_repo(plain)
            _write_files(plain, {"CHANGELOG.md": BASE_CHANGELOG})
            c1 = _commit(plain, "c1")
            _write_files(plain, {"tests/x.py": "1\n"})
            c2 = _commit(plain, "c2")
            ev_plain = _write_event(tmp_path / "plain.json", base_sha=c1, head_sha=c2)
            self.assertEqual(checker.check_from_github_event(plain, ev_plain, expected_sha=c2).reason, "checkout_identity_mismatch")
            self.assertEqual(checker.check_from_git_range(plain, c2, c2).reason, "invalid_git_range")

            # Diagnostics never echo untrusted filenames, PR bodies, or bullets.
            # Strip only GitHub/Git env overrides so Windows keeps PATH and SystemRoot.
            clean_env = {
                k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "GIT_"))
            }
            ev_canary = _write_event(tmp_path / "canary.json", base_sha=base_sha, head_sha=head_sha, body=canary_body)
            for flag in ([], ["--json"]):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out), redirect_stderr(err):
                    code = checker.main(["--repo-root", str(checkout), "--event-path", str(ev_canary), "--expected-sha", merge_sha, *flag])
                self.assertEqual(code, 1)
                self.assertEqual(err.getvalue(), "")
                stdout_text = out.getvalue()
                if flag == ["--json"]:
                    parsed = json.loads(stdout_text)
                    self.assertFalse(parsed["ok"])
                    self.assertEqual(parsed["reason"], "changelog_placeholder_entry")
                    self.assertEqual(parsed["shipped_surfaces"], ["runtime"])
                else:
                    self.assertIn("status=failed reason=changelog_placeholder_entry ", stdout_text)
                for secret in (canary_file, "canary_file_987", canary_body, canary_bullet):
                    self.assertNotIn(secret, stdout_text)

            out = io.StringIO()
            with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out):
                self.assertEqual(checker.main(["--repo-root", str(plain)]), 1)
            self.assertIn("reason=invalid_event_payload", out.getvalue())

            # Inherited GIT_DIR/GIT_WORK_TREE pointing at another repo must not redirect --repo-root.
            other_env = {
                **clean_env,
                "GIT_DIR": str(plain / ".git"),
                "GIT_WORK_TREE": str(plain),
            }
            with mock.patch.dict(os.environ, other_env, clear=True):
                isolated_res = checker.check_from_git_range(checkout, base_sha, merge_sha)
            self.assertFalse(isolated_res.ok)
            self.assertEqual(isolated_res.reason, "changelog_placeholder_entry")

    @staticmethod
    def _fetch_pr_merge(origin: Path, checkout: Path, ref_name: str, *, depth: int) -> str:
        checkout.mkdir(parents=True, exist_ok=True)
        _git(checkout, "init", "--quiet")
        _git(checkout, "remote", "add", "origin", origin.as_uri())
        _git(checkout, "fetch", "--no-tags", f"--depth={depth}", "origin", ref_name)
        _git(checkout, "checkout", "--quiet", "--detach", "FETCH_HEAD")
        return _git(checkout, "rev-parse", "--verify", "HEAD")

    def test_github_native_nested_stacked_merges_pass_and_enforce_per_layer(self):
        layer1_cl = BASE_CHANGELOG.replace("## Unreleased\n\n", "## Unreleased\n\n- Layer 1 runtime update.\n")
        layer3_cl = layer1_cl.replace("- Layer 1 runtime update.\n", "- Layer 1 runtime update.\n- Layer 3 runtime update.\n")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            origin = tmp_path / "origin"
            _init_repo(origin)
            _write_files(
                origin,
                {
                    "CHANGELOG.md": BASE_CHANGELOG,
                    "plugin.yaml": BASE_PLUGIN_YAML,
                    "hermes_switchyard/a.py": "A = 1\n",
                    "hermes_switchyard/c.py": "C = 1\n",
                    "hermes_switchyard/d.py": "D = 1\n",
                },
            )
            main_sha = _commit(origin, "main")

            # Layer 1 on main (shipped + changelog).
            _git(origin, "checkout", "-q", "-b", "layer1")
            _write_files(origin, {"hermes_switchyard/a.py": "A = 2\n", "CHANGELOG.md": layer1_cl})
            layer1_head = _commit(origin, "layer1")

            # Layer 2 on layer 1 (multi-commit internal-only).
            _git(origin, "checkout", "-q", "-b", "layer2")
            _write_files(origin, {"tests/test_l2_a.py": "assert True\n"})
            _commit(origin, "layer2 commit 1")
            _write_files(origin, {"tests/test_l2_b.py": "assert True\n"})
            layer2_head = _commit(origin, "layer2 commit 2")

            # Layer 3a on layer 2 (shipped + its own changelog bullet).
            _git(origin, "checkout", "-q", "-b", "layer3a")
            _write_files(origin, {"hermes_switchyard/c.py": "C = 2\n", "CHANGELOG.md": layer3_cl})
            layer3a_head = _commit(origin, "layer3a")

            # Layer 3b on layer 2 (shipped WITHOUT its own changelog bullet).
            _git(origin, "checkout", "-q", "-b", "layer3b", layer2_head)
            _write_files(origin, {"hermes_switchyard/d.py": "D = 2\n"})
            layer3b_head = _commit(origin, "layer3b")

            # Build GitHub-style nested synthetic PR merge chain:
            # merge1 = merge(main, layer1_head), merge2 = merge(merge1, layer2_head),
            # merge3a = merge(merge2, layer3a_head), merge3b = merge(merge2, layer3b_head).
            _git(origin, "checkout", "-q", "--detach", main_sha)
            _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "m1", layer1_head)
            merge1 = _git(origin, "rev-parse", "--verify", "HEAD")
            _git(origin, "update-ref", "refs/pull/101/merge", merge1)

            _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "m2", layer2_head)
            merge2 = _git(origin, "rev-parse", "--verify", "HEAD")
            _git(origin, "update-ref", "refs/pull/102/merge", merge2)

            _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "m3a", layer3a_head)
            merge3a = _git(origin, "rev-parse", "--verify", "HEAD")
            _git(origin, "update-ref", "refs/pull/103/merge", merge3a)

            _git(origin, "checkout", "-q", "--detach", merge2)
            _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "m3b", layer3b_head)
            merge3b = _git(origin, "rev-parse", "--verify", "HEAD")
            _git(origin, "update-ref", "refs/pull/104/merge", merge3b)

            # Layer 2 (depth=3): internal-only multi-commit layer passes and diffs only layer 2.
            co2 = tmp_path / "co2"
            head2 = self._fetch_pr_merge(origin, co2, "refs/pull/102/merge", depth=3)
            ev2 = _write_event(tmp_path / "ev2.json", base_sha=layer1_head, head_sha=layer2_head)
            res2 = checker.check_from_github_event(co2, ev2, expected_sha=head2)
            self.assertTrue(res2.ok)
            self.assertEqual(res2.reason, "no_shipped_surface_changes")
            self.assertEqual(res2.changed_files_count, 2)
            self.assertEqual(res2.shipped_files_count, 0)

            # Layer 3a (depth=3): shipped + own changelog bullet passes and diffs only layer 3a.
            co3a = tmp_path / "co3a"
            head3a = self._fetch_pr_merge(origin, co3a, "refs/pull/103/merge", depth=3)
            ev3a = _write_event(tmp_path / "ev3a.json", base_sha=layer2_head, head_sha=layer3a_head)
            res3a = checker.check_from_github_event(co3a, ev3a, expected_sha=head3a)
            self.assertTrue(res3a.ok)
            self.assertEqual(res3a.reason, "unreleased_changelog_updated")
            self.assertEqual(res3a.changed_files_count, 2)
            self.assertEqual(res3a.shipped_files_count, 1)

            # Layer 3b (depth=3): shipped without own changelog bullet fails despite layer 1's bullet.
            co3b = tmp_path / "co3b"
            head3b = self._fetch_pr_merge(origin, co3b, "refs/pull/104/merge", depth=3)
            ev3b = _write_event(tmp_path / "ev3b.json", base_sha=layer2_head, head_sha=layer3b_head)
            res3b = checker.check_from_github_event(co3b, ev3b, expected_sha=head3b)
            self.assertFalse(res3b.ok)
            self.assertEqual(res3b.reason, "missing_unreleased_changelog_entry")
            self.assertEqual(res3b.changed_files_count, 1)
            self.assertEqual(res3b.shipped_files_count, 1)

    def test_nested_stacked_merge_rejects_incomplete_stale_mismatched_and_malformed_parents(self):
        wrong_sha = "e" * 40
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            origin = tmp_path / "origin"
            _init_repo(origin)
            _write_files(origin, {"CHANGELOG.md": BASE_CHANGELOG, "plugin.yaml": BASE_PLUGIN_YAML})
            main_sha = _commit(origin, "main")

            _git(origin, "checkout", "-q", "-b", "layer1")
            _write_files(origin, {"tests/l1.py": "1\n"})
            layer1_head = _commit(origin, "layer1")

            _git(origin, "checkout", "-q", "-b", "layer2")
            _write_files(origin, {"tests/l2.py": "2\n"})
            layer2_head = _commit(origin, "layer2")

            # Valid nested merge ref.
            _git(origin, "checkout", "-q", "--detach", main_sha)
            _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "m1", layer1_head)
            merge1 = _git(origin, "rev-parse", "--verify", "HEAD")
            _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "m2", layer2_head)
            merge2 = _git(origin, "rev-parse", "--verify", "HEAD")
            _git(origin, "update-ref", "refs/pull/202/merge", merge2)

            # 1) Incomplete depth=2 history cannot verify first_parent's parents.
            co_d2 = tmp_path / "co_d2"
            head_d2 = self._fetch_pr_merge(origin, co_d2, "refs/pull/202/merge", depth=2)
            ev_valid = _write_event(tmp_path / "ev_valid.json", base_sha=layer1_head, head_sha=layer2_head)
            self.assertEqual(
                checker.check_from_github_event(co_d2, ev_valid, expected_sha=head_d2).reason,
                "checkout_identity_mismatch",
            )

            # 2) Mismatched base, head, or expected SHA on depth=3 checkout all fail closed.
            co_d3 = tmp_path / "co_d3"
            head_d3 = self._fetch_pr_merge(origin, co_d3, "refs/pull/202/merge", depth=3)
            for label, b_sha, h_sha, exp_sha in (
                ("wrong_base", wrong_sha, layer2_head, head_d3),
                ("wrong_head", layer1_head, wrong_sha, head_d3),
                ("wrong_expected", layer1_head, layer2_head, wrong_sha),
                ("base_is_main_not_layer1", main_sha, layer2_head, head_d3),
            ):
                with self.subTest(label=label):
                    ev = _write_event(tmp_path / f"ev_{label}.json", base_sha=b_sha, head_sha=h_sha)
                    self.assertEqual(
                        checker.check_from_github_event(co_d3, ev, expected_sha=exp_sha).reason,
                        "checkout_identity_mismatch",
                    )

            # 3) Stale base merge where main diverged (tree(first_parent) != tree(event_base_sha)) fails.
            _git(origin, "checkout", "-q", "-b", "main_moved", main_sha)
            _write_files(origin, {"tests/extra_main.py": "moved\n"})
            moved_main = _commit(origin, "main moved")
            _git(origin, "checkout", "-q", "--detach", moved_main)
            _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "stale_m1", layer1_head)
            _git(origin, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-verify", "-m", "stale_m2", layer2_head)
            stale_merge2 = _git(origin, "rev-parse", "--verify", "HEAD")
            _git(origin, "update-ref", "refs/pull/203/merge", stale_merge2)
            co_stale = tmp_path / "co_stale"
            head_stale = self._fetch_pr_merge(origin, co_stale, "refs/pull/203/merge", depth=3)
            self.assertEqual(
                checker.check_from_github_event(co_stale, ev_valid, expected_sha=head_stale).reason,
                "checkout_identity_mismatch",
            )

            # 4) Non-merge 1-parent first_parent (!= event_base_sha) fails closed.
            _git(origin, "checkout", "-q", "--detach", layer1_head)
            non_merge_p1 = _commit(origin, "empty commit on layer1")
            non_merge_outer = _git(
                origin,
                "commit-tree",
                _git(origin, "rev-parse", f"{layer2_head}^{{tree}}"),
                "-p",
                non_merge_p1,
                "-p",
                layer2_head,
                "-m",
                "outer with 1-parent p1",
            )
            _git(origin, "update-ref", "refs/pull/204/merge", non_merge_outer)
            co_nm = tmp_path / "co_nm"
            head_nm = self._fetch_pr_merge(origin, co_nm, "refs/pull/204/merge", depth=3)
            self.assertEqual(
                checker.check_from_github_event(co_nm, ev_valid, expected_sha=head_nm).reason,
                "checkout_identity_mismatch",
            )

            # 5) Malformed 3-parent octopus first_parent fails closed even with matching tree.
            octopus_p1 = _git(
                origin,
                "commit-tree",
                _git(origin, "rev-parse", f"{layer1_head}^{{tree}}"),
                "-p",
                main_sha,
                "-p",
                layer1_head,
                "-p",
                merge1,
                "-m",
                "octopus first parent",
            )
            octopus_outer = _git(
                origin,
                "commit-tree",
                _git(origin, "rev-parse", f"{layer2_head}^{{tree}}"),
                "-p",
                octopus_p1,
                "-p",
                layer2_head,
                "-m",
                "outer with octopus p1",
            )
            _git(origin, "update-ref", "refs/pull/205/merge", octopus_outer)
            co_oct = tmp_path / "co_oct"
            head_oct = self._fetch_pr_merge(origin, co_oct, "refs/pull/205/merge", depth=3)
            self.assertEqual(
                checker.check_from_github_event(co_oct, ev_valid, expected_sha=head_oct).reason,
                "checkout_identity_mismatch",
            )


if __name__ == "__main__":
    unittest.main()
