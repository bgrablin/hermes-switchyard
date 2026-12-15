"""Behavior checks for the deterministic release archive boundary."""
from __future__ import annotations

import hashlib
import ast
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import unquote, urlsplit

from scripts.build_release import (
    RELEASE_FILES,
    ReleaseError,
    ReleaseVerificationError,
    MAX_ARCHIVE_UNCOMPRESSED_BYTES,
    MAX_MEMBER_UNCOMPRESSED_BYTES,
    _has_register_binding,
    _read_blobs,
    _source_files_from_git,
    build_release,
    verify_archive,
)


ROOT = Path(__file__).resolve().parent.parent
SOURCE_MANIFEST_NAME = "SOURCE-MANIFEST.json"
CHECKSUMS_NAME = "SHA256SUMS"


def _manifest_version(root: Path = ROOT) -> str:
    text = (root / "plugin.yaml").read_text(encoding="utf-8")
    match = re.search(r"(?m)^version:\s*(\S+)", text)
    assert match is not None, "plugin.yaml declares no version"
    return match.group(1)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        text=True,
        capture_output=True,
    )


def _commit_fixture(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--no-verify",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "--verify", "HEAD").stdout.strip()


def _fixture_repo(base: Path) -> tuple[Path, str]:
    repo = base / "repo"
    for relative in RELEASE_FILES:
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.name", "Release Fixture")
    _git(repo, "config", "user.email", "release-fixture@example.invalid")
    return repo, _commit_fixture(repo, "fixture")


def _rewrite_archive(path: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(members):
            archive.writestr(name, members[name])


def _recompute_checksums(members: dict[str, bytes]) -> None:
    names = [*sorted(RELEASE_FILES), SOURCE_MANIFEST_NAME]
    members[CHECKSUMS_NAME] = (
        "\n".join(
            f"{hashlib.sha256(members[name]).hexdigest()}  {name}" for name in names
        )
        + "\n"
    ).encode("utf-8")


class ReleaseArchiveTests(unittest.TestCase):
    _shared_base: Path
    _shared_repo: Path
    _shared_source_sha: str
    _shared_archive: Path

    @classmethod
    def setUpClass(cls):
        # One baseline archive built from an unmodified fixture commit serves every test that
        # only reads or verifies it. Tests that change the fixture repository or check
        # build_release itself still build their own archive.
        scratch = tempfile.TemporaryDirectory(prefix="switchyard-release-")
        cls.addClassCleanup(scratch.cleanup)
        cls._shared_base = Path(scratch.name)
        cls._shared_repo, cls._shared_source_sha = _fixture_repo(cls._shared_base)
        cls._shared_archive = build_release(cls._shared_repo, cls._shared_base / "dist", cls._shared_source_sha)

    def test_release_allowlist_covers_all_package_python_modules(self):
        package_modules = {path.relative_to(ROOT).as_posix() for path in (ROOT / "hermes_switchyard").glob("*.py")}
        packaged_modules = {path for path in RELEASE_FILES if path.startswith("hermes_switchyard/") and path.endswith(".py")}
        self.assertEqual(packaged_modules, package_modules)

    def test_register_ast_check_accepts_reexports_and_rejects_text_mentions(self):
        self.assertTrue(_has_register_binding(ast.parse("from .hermes_switchyard import register")))
        self.assertTrue(_has_register_binding(ast.parse("def register(ctx):\n    return None\n")))
        self.assertFalse(_has_register_binding(ast.parse("# register\nvalue = 'register'\n")))
        self.assertFalse(_has_register_binding(ast.parse("register = object()\n")))

    def test_batched_blob_read_matches_single_blob_reads_and_fails_closed(self):
        repo, sha = self._shared_repo, self._shared_source_sha
        contents = _source_files_from_git(repo, sha)
        self.assertEqual(list(contents), sorted(RELEASE_FILES))
        for relative in sorted(RELEASE_FILES)[:3]:
            single = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "blob", f"{sha}:{relative}"],
                check=True, capture_output=True,
            ).stdout
            self.assertEqual(contents[relative], single)
        blob = _git(repo, "rev-parse", f"{sha}:plugin.yaml").stdout.strip()
        other = _git(repo, "rev-parse", f"{sha}:__init__.py").stdout.strip()
        tree = _git(repo, "rev-parse", f"{sha}^{{tree}}").stdout.strip()
        absent = "0" * 39 + "1"
        self.assertEqual(_read_blobs([blob, other, blob], repo), [contents["plugin.yaml"], contents["__init__.py"], contents["plugin.yaml"]])
        for object_id, message in ((tree, "unexpected record"), (absent, "missing")):
            with self.assertRaisesRegex(ReleaseError, message):
                _read_blobs([blob, object_id], repo)
        payload = contents["plugin.yaml"]
        header = f"{blob} blob {len(payload)}\n".encode()
        record = header + payload + b"\n"
        tampered = {
            "wrong id": f"{other} blob {len(payload)}\n".encode() + payload + b"\n",
            "short body": header + payload[:-1] + b"\n",
            "no terminator": header + payload + b"X",
            "no terminator at end": header + payload,
            "trailing bytes": record + b"extra",
            "empty": b"",
        }
        for label, stream in tampered.items():
            with self.subTest(label), mock.patch("scripts.build_release._git_output", return_value=stream):
                with self.assertRaises(ReleaseError):
                    _read_blobs([blob], repo)

    def test_archive_member_size_limit_is_checked_before_read(self):
        class FakeInfo:
            filename = "payload.bin"
            file_size = MAX_MEMBER_UNCOMPRESSED_BYTES + 1

        class FakeArchive:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def infolist(self):
                return [FakeInfo()]

            def read(self, _name):
                raise AssertionError("oversized member was read")

        with mock.patch("scripts.build_release.zipfile.ZipFile", return_value=FakeArchive()):
            with self.assertRaises(ReleaseVerificationError):
                verify_archive(Path("not-a-real-archive.zip"))

    def test_archive_cumulative_size_limit_is_checked_before_read(self):
        class FakeInfo:
            def __init__(self, name, size):
                self.filename = name
                self.file_size = size

        class FakeArchive:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def infolist(self):
                half = MAX_ARCHIVE_UNCOMPRESSED_BYTES // 2 + 1
                return [FakeInfo("first.bin", half), FakeInfo("second.bin", half)]

            def read(self, _name):
                raise AssertionError("cumulative oversized member was read")

        with mock.patch("scripts.build_release.zipfile.ZipFile", return_value=FakeArchive()):
            with self.assertRaises(ReleaseVerificationError):
                verify_archive(Path("not-a-real-archive.zip"))

    def test_same_commit_inputs_produce_same_archive_bytes_when_worktree_is_dirty(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            repo, source_sha = _fixture_repo(base)
            first = build_release(repo, base / "first", source_sha)
            (repo / "README.md").write_bytes(b"dirty worktree bytes\n")
            second = build_release(repo, base / "second", source_sha)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            result = verify_archive(
                second,
                source_root=repo,
                expected_source_sha=source_sha,
                expected_version=_manifest_version(repo),
            )
            self.assertTrue(result["integrity_verified"])
            self.assertTrue(result["source_verified"])
            self.assertEqual(result["verification"], "source-verified")
            self.assertEqual(result["source_sha"], source_sha)

    def test_allowlist_excludes_forbidden_tree_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            mirror, source_sha = _fixture_repo(base)
            (mirror / ".env").write_text(
                "OPENROUTER_API_KEY=fixture-key-value\n", encoding="utf-8"
            )
            result_file = mirror / "evaluation" / "results.json"
            result_file.parent.mkdir(parents=True)
            result_file.write_text("{}\n", encoding="utf-8")
            handoff = mirror / "local-evidence" / "RELEASE-HANDOFF.md"
            handoff.parent.mkdir(parents=True)
            handoff.write_text("not a release file\n", encoding="utf-8")

            archive = build_release(mirror, base / "dist", source_sha)
            with zipfile.ZipFile(archive) as opened:
                names = set(opened.namelist())
            self.assertNotIn(".env", names)
            self.assertNotIn("evaluation/results.json", names)
            self.assertNotIn("local-evidence/RELEASE-HANDOFF.md", names)
            self.assertIn("plugin.yaml", names)
            self.assertIn("__init__.py", names)
            self.assertIn("hermes_switchyard/_win_acl.py", names)
            self.assertIn("hermes_switchyard/outcome_labels.py", names)
            self.assertIn("docs/SETUP.md", names)
            self.assertIn("docs/OUTCOME-LABELS.md", names)
            self.assertIn("docs/AUTOMATIC-SETUP.md", names)
            self.assertIn("docs/AUTOMATIC-INTEGRATION.md", names)
            self.assertIn("docs/assets/hermes-switchyard-branding.png", names)
            self.assertIn("docs/assets/switchyard-inline-notice.png", names)

    def test_readme_references_are_present_after_archive_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            archive = self._shared_archive
            extracted = base / "extracted"
            with zipfile.ZipFile(archive) as opened:
                opened.extractall(extracted)
            self.assertTrue((extracted / "docs/SETUP.md").is_file())
            self.assertTrue((extracted / "docs/AUTOMATIC-SETUP.md").is_file())
            self.assertTrue((extracted / "docs/AUTOMATIC-INTEGRATION.md").is_file())
            self.assertTrue((extracted / "docs/assets/hermes-switchyard-branding.png").is_file())
            self.assertTrue((extracted / "docs/assets/switchyard-inline-notice.png").is_file())

    def test_packaged_changelog_references_resolve_inside_archive(self):
        with zipfile.ZipFile(self._shared_archive) as opened:
            names = set(opened.namelist())
        self.assertIn("docs/SESSION-SEARCH-RERANK.md", names)
        self.assertIn("docs/ADAPTIVE-REASONING-EFFORT.md", names)

    def test_changelog_broken_relative_link_rejects_release_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            repo, _ = _fixture_repo(base)
            changelog = repo / "CHANGELOG.md"
            changelog.write_text(changelog.read_text(encoding="utf-8") + "\n[broken](docs/not-packaged.md)\n", encoding="utf-8")
            source_sha = _commit_fixture(repo, "broken changelog reference")
            with self.assertRaises(ReleaseVerificationError):
                build_release(repo, base / "dist", source_sha)

    def test_packaged_outcome_labels_guide_references_resolve(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            archive = self._shared_archive
            extracted = base / "extracted"
            with zipfile.ZipFile(archive) as opened:
                self.assertFalse(any(name.startswith(("tests/", "evaluation/")) for name in opened.namelist()))
                opened.extractall(extracted)
            guide = extracted / "docs" / "OUTCOME-LABELS.md"
            references = re.findall(r"\[[^\]]*\]\(([^)]+)\)", guide.read_text(encoding="utf-8"))
            self.assertTrue(references)
            for reference in references:
                parsed = urlsplit(reference)
                if not parsed.scheme and not parsed.netloc and parsed.path:
                    self.assertTrue((guide.parent / unquote(parsed.path)).is_file(), reference)

    def test_outcome_labels_broken_relative_link_rejects_release_archive(self):
        for reference in ("../evaluation/outcome-labels/PLAN.md", "not-packaged.md"):
            with self.subTest(reference=reference), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                repo, _ = _fixture_repo(base)
                guide = repo / "docs" / "OUTCOME-LABELS.md"
                guide.write_text(f"# Outcome labels\n\n[reference]({reference})\n", encoding="utf-8")
                source_sha = _commit_fixture(repo, "broken outcome label reference")
                with self.assertRaisesRegex(ReleaseVerificationError, r"OUTCOME-LABELS\.md.*not packaged"):
                    build_release(repo, base / "dist", source_sha)

    def test_archive_contains_importable_plugin_package(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            archive = self._shared_archive
            extracted = base / "extracted"
            with zipfile.ZipFile(archive) as opened:
                opened.extractall(extracted)

            package_init = extracted / "hermes_switchyard" / "__init__.py"
            spec = importlib.util.spec_from_file_location(
                "hermes_switchyard",
                package_init,
                submodule_search_locations=[str(package_init.parent)],
            )
            self.assertIsNotNone(spec)
            self.assertIsNotNone(spec.loader)
            stale = {
                name: module
                for name, module in sys.modules.items()
                if name == "hermes_switchyard" or name.startswith("hermes_switchyard.")
            }
            for name in stale:
                sys.modules.pop(name, None)
            try:
                module = importlib.util.module_from_spec(spec)
                sys.modules["hermes_switchyard"] = module
                spec.loader.exec_module(module)
            finally:
                for name in list(sys.modules):
                    if name == "hermes_switchyard" or name.startswith("hermes_switchyard."):
                        sys.modules.pop(name, None)
                sys.modules.update(stale)

    def test_source_sha_must_be_exact_lowercase_existing_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            repo, source_sha = _fixture_repo(base)
            for malformed in (f" {source_sha}", source_sha.upper(), "b" * 40):
                with self.subTest(source_sha=malformed):
                    with self.assertRaises(ReleaseError):
                        build_release(repo, base / "dist", malformed)

    def test_symlink_allowlisted_entry_is_not_an_ordinary_blob(self):
        if not hasattr(os, "symlink"):
            self.skipTest("symlink support is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            repo, _ = _fixture_repo(base)
            target = repo / "README.md"
            target.unlink()
            try:
                target.symlink_to("LICENSE")
            except OSError as exc:
                self.skipTest(f"symlink creation is unavailable: {exc}")
            source_sha = _commit_fixture(repo, "symlink")
            with self.assertRaises(ReleaseError):
                build_release(repo, base / "dist", source_sha)

    def test_external_source_reference_rejects_recomputed_archive_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            repo, source_sha = self._shared_repo, self._shared_source_sha
            source_archive = shutil.copy2(self._shared_archive, base / "source.zip")
            tampered = base / "tampered.zip"
            with zipfile.ZipFile(source_archive) as source:
                members = {name: source.read(name) for name in source.namelist()}
            members["README.md"] += b"tampered\n"
            manifest = json.loads(members[SOURCE_MANIFEST_NAME].decode("utf-8"))
            entry = next(item for item in manifest["files"] if item["path"] == "README.md")
            entry["sha256"] = hashlib.sha256(members["README.md"]).hexdigest()
            entry["size"] = len(members["README.md"])
            members[SOURCE_MANIFEST_NAME] = (
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            _recompute_checksums(members)
            _rewrite_archive(tampered, members)

            result = verify_archive(tampered, expected_source_sha=source_sha)
            self.assertTrue(result["integrity_verified"])
            self.assertFalse(result["source_verified"])
            self.assertEqual(result["verification"], "integrity-only")
            with self.assertRaises(ReleaseVerificationError):
                verify_archive(
                    tampered,
                    source_root=repo,
                    expected_source_sha=source_sha,
                )

    def test_manifest_keyset_and_redundant_metadata_are_strict(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source_archive = shutil.copy2(self._shared_archive, base / "source.zip")
            with zipfile.ZipFile(source_archive) as source:
                original = {name: source.read(name) for name in source.namelist()}
            mutations = (
                lambda manifest: manifest.update({"unexpected": True}),
                lambda manifest: manifest.update({"manifest_version": 2}),
                lambda manifest: manifest["files"][0].update({"unexpected": True}),
            )
            for index, mutate in enumerate(mutations):
                with self.subTest(mutation=index):
                    members = dict(original)
                    manifest = json.loads(members[SOURCE_MANIFEST_NAME].decode("utf-8"))
                    mutate(manifest)
                    members[SOURCE_MANIFEST_NAME] = (
                        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
                        + "\n"
                    ).encode("utf-8")
                    _recompute_checksums(members)
                    tampered = base / f"manifest-{index}.zip"
                    _rewrite_archive(tampered, members)
                    with self.assertRaises(ReleaseVerificationError):
                        verify_archive(tampered)

    def test_tampered_source_member_fails_hash_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source_sha = self._shared_source_sha
            source_archive = shutil.copy2(self._shared_archive, base / "source.zip")
            tampered = base / "tampered.zip"
            with zipfile.ZipFile(source_archive) as source, zipfile.ZipFile(
                tampered, "w", zipfile.ZIP_DEFLATED
            ) as target:
                for name in source.namelist():
                    data = source.read(name)
                    if name == "README.md":
                        data += b"tampered\n"
                    target.writestr(name, data)
            with self.assertRaises(ReleaseVerificationError):
                verify_archive(tampered, expected_source_sha=source_sha)


if __name__ == "__main__":
    unittest.main()
