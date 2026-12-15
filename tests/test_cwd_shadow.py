"""Compact regression tests for CWD-shadow detection in status and cleanup.

All tests run offline against disposable directories and HERMES_HOME with no
network access, live profiles, or provider credentials.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import hermes_switchyard as switchyard
from hermes_switchyard import legacy_cleanup as lc

HAVE_HERMES = (
    importlib.util.find_spec("hermes_cli") is not None
    and importlib.util.find_spec("hermes_cli.plugin_dev") is not None
    and importlib.util.find_spec("hermes_constants") is not None
)

# Assembled at runtime so tracked source never contains the retired literal.
ALT_PACKAGE_DIR = "jev" + "_decision"
V041_MANIFEST = "manifest_version: 1\nname: hermes-switchyard\nversion: 0.4.1\n"
INSTALLED_MANIFEST = "manifest_version: 1\nname: hermes-switchyard\nversion: 0.7.0\n"


def _snapshot_tree(root: Path) -> list[tuple[str, bytes | str]]:
    entries: list[tuple[str, bytes | str]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in dirnames:
            p = base / name
            rel = p.relative_to(root).as_posix()
            entries.append((rel + ("@" if p.is_symlink() else "/"), os.readlink(p) if p.is_symlink() else "dir"))
        for name in filenames:
            p = base / name
            rel = p.relative_to(root).as_posix()
            entries.append((rel + ("@" if p.is_symlink() else ""), os.readlink(p) if p.is_symlink() else p.read_bytes()))
    return entries


class CwdShadowDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="switchyard-shadow-canary-991-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.installed = self.root / "profile-canary-772" / "plugins" / "hermes-switchyard"
        self.installed.mkdir(parents=True)
        (self.installed / "plugin.yaml").write_text(INSTALLED_MANIFEST, encoding="utf-8")

    def _make_v041_shadow(self, parent: Path) -> Path:
        shadow = parent / "hermes-switchyard"
        (shadow / ALT_PACKAGE_DIR).mkdir(parents=True)
        (shadow / "plugin.yaml").write_text(V041_MANIFEST, encoding="utf-8")
        (shadow / "__init__.py").write_text("raise AssertionError('must not execute')\n", encoding="utf-8")
        return shadow

    def test_v041_shape_versions_and_path_privacy(self) -> None:
        work = self.root / "work-canary-553"
        shadow = self._make_v041_shadow(work)
        before = _snapshot_tree(shadow)

        info = lc.inspect_cwd_shadow(cwd=work, installed_root=self.installed)
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual((info["installed_version"], info["local_version"]), ("0.7.0", "0.4.1"))
        self.assertEqual((info["scope"], info["action"], info["status"]), ("external_cwd", "manual_review", "informational"))

        warning = switchyard._cwd_shadow_warning(cwd=work, installed_root=self.installed)
        self.assertEqual(warning, info["warning"])
        assert warning is not None
        self.assertIn("installed 0.7.0 vs local 0.4.1", warning)
        self.assertIn("hermes plugins doctor hermes-switchyard --ci", warning)
        self.assertIn("${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-switchyard", warning)
        self.assertIn("./hermes-switchyard.bak", warning)
        for secret in (str(self.root), "canary-991", "canary-772", "canary-553", ALT_PACKAGE_DIR):
            self.assertNotIn(secret, warning)
        self.assertEqual(_snapshot_tree(shadow), before)

    def test_non_shadow_and_manifest_format_table(self) -> None:
        # Non-shadow cases: same directory, absent, regular file, manifest-less dir.
        self.assertIsNone(lc.inspect_cwd_shadow(cwd=self.installed.parent, installed_root=self.installed))
        for label in ("absent", "regular_file", "empty_dir", "non_plugin_subdir"):
            with self.subTest(non_shadow=label):
                cwd = self.root / f"no-{label}"
                cwd.mkdir()
                if label == "regular_file":
                    (cwd / "hermes-switchyard").write_text("x", encoding="utf-8")
                elif label == "empty_dir":
                    (cwd / "hermes-switchyard").mkdir()
                elif label == "non_plugin_subdir":
                    (cwd / "hermes-switchyard" / "notes").mkdir(parents=True)
                self.assertIsNone(lc.inspect_cwd_shadow(cwd=cwd, installed_root=self.installed))

        # Supported manifest formats + CRLF/BOM/quotes/comments.
        valid_cases = (
            ("yaml_crlf_bom", "plugin.yaml", b"\xef\xbb\xbfname: 'hermes-switchyard'\r\nversion: \"0.4.1\"  # old\r\n", "0.4.1"),
            ("yml_bare", "plugin.yml", b"name: hermes-switchyard\nversion: 0.6.1\n", "0.6.1"),
            ("json_valid", "plugin.json", b'{"name": "hermes-switchyard", "version": "0.6.2"}', "0.6.2"),
            ("yaml_prerelease", "plugin.yaml", b"name: hermes-switchyard\nversion: 0.7.1-rc.1\n", "0.7.1-rc.1"),
        )
        for label, fname, payload, expected in valid_cases:
            with self.subTest(valid=label):
                cwd = self.root / f"ok-{label}"
                (cwd / "hermes-switchyard").mkdir(parents=True)
                (cwd / "hermes-switchyard" / fname).write_bytes(payload)
                info = lc.inspect_cwd_shadow(cwd=cwd, installed_root=self.installed)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["local_version"], expected)

    def test_hostile_ambiguous_large_and_unreadable_manifests_table(self) -> None:
        hostile_cases: tuple[tuple[str, dict[str, bytes]], ...] = (
            ("free_text_suffix", {"plugin.yaml": b"name: hermes-switchyard\nversion: 0.4.1-CANARY_881\n"}),
            ("build_meta", {"plugin.yaml": b"name: hermes-switchyard\nversion: 0.4.1+CANARY_882\n"}),
            ("wrong_name", {"plugin.yaml": b"name: other-plugin\nversion: 0.4.1\n"}),
            ("duplicate_version", {"plugin.yaml": b"name: hermes-switchyard\nversion: 0.4.1\nversion: 0.5.0\n"}),
            ("indented_only", {"plugin.yaml": b"name: hermes-switchyard\nconfig_schema:\n  version: 0.4.1\n"}),
            ("multiline_quote", {"plugin.yaml": b'name: hermes-switchyard\ndescription: "open\nversion: 0.4.1\n"\n'}),
            ("multidoc_yaml", {"plugin.yaml": b"name: hermes-switchyard\nversion: 0.4.1\n---\nversion: 0.9.9\n"}),
            ("binary_nul", {"plugin.yaml": b"name: hermes-switchyard\nversion: 0.4.1\x00CANARY_883\n"}),
            ("invalid_utf8", {"plugin.yaml": b"name: hermes-switchyard\nversion: 0.4.1\n\xff\xfe"}),
            ("oversized", {"plugin.yaml": b"name: hermes-switchyard\nversion: 0.4.1\n" + b"#" * (lc._SHADOW_MAX_MANIFEST_BYTES + 1)}),
            ("two_manifests", {"plugin.yaml": b"version: 0.4.1\n", "plugin.json": b'{"version": "0.5.0"}'}),
            ("dup_json_key", {"plugin.json": b'{"name": "hermes-switchyard", "version": "0.4.1", "version": "0.5.0"}'}),
        )
        for label, files in hostile_cases:
            with self.subTest(hostile=label):
                cwd = self.root / f"bad-{label}"
                shadow = cwd / "hermes-switchyard"
                shadow.mkdir(parents=True)
                for fname, payload in files.items():
                    (shadow / fname).write_bytes(payload)
                info = lc.inspect_cwd_shadow(cwd=cwd, installed_root=self.installed)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertIsNone(info["local_version"])
                self.assertIn("local version unavailable", info["warning"])
                for canary in ("CANARY_881", "CANARY_882", "CANARY_883", "other-plugin"):
                    self.assertNotIn(canary, info["warning"])

        # Directory named plugin.yaml, POSIX FIFO, and unreadable chmod-000 manifest.
        dir_cwd = self.root / "bad-dir-manifest"
        (dir_cwd / "hermes-switchyard" / "plugin.yaml").mkdir(parents=True)
        info = lc.inspect_cwd_shadow(cwd=dir_cwd, installed_root=self.installed)
        self.assertIsNotNone(info)
        self.assertIsNone(info["local_version"])

        if hasattr(os, "mkfifo"):
            fifo_cwd = self.root / "bad-fifo"
            (fifo_cwd / "hermes-switchyard").mkdir(parents=True)
            os.mkfifo(fifo_cwd / "hermes-switchyard" / "plugin.yaml")
            info = lc.inspect_cwd_shadow(cwd=fifo_cwd, installed_root=self.installed)
            self.assertIsNotNone(info)
            self.assertIsNone(info["local_version"])

        if os.name != "nt" and getattr(os, "geteuid", lambda: 0)() != 0:
            ur_cwd = self.root / "bad-unreadable"
            (ur_cwd / "hermes-switchyard").mkdir(parents=True)
            mpath = ur_cwd / "hermes-switchyard" / "plugin.yaml"
            mpath.write_text(V041_MANIFEST, encoding="utf-8")
            os.chmod(mpath, 0)
            self.addCleanup(lambda p=mpath: os.chmod(p, 0o600))
            info = lc.inspect_cwd_shadow(cwd=ur_cwd, installed_root=self.installed)
            self.assertIsNotNone(info)
            self.assertIsNone(info["local_version"])

    def test_symlinks_same_identity_and_no_follow(self) -> None:
        same_cwd = self.root / "link-same"
        same_cwd.mkdir()
        try:
            (same_cwd / "hermes-switchyard").symlink_to(self.installed, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable in this environment")
        self.assertIsNone(lc.inspect_cwd_shadow(cwd=same_cwd, installed_root=self.installed))

        broken_cwd = self.root / "link-broken"
        broken_cwd.mkdir()
        (broken_cwd / "hermes-switchyard").symlink_to(self.root / "missing-dir", target_is_directory=True)
        self.assertIsNone(lc.inspect_cwd_shadow(cwd=broken_cwd, installed_root=self.installed))

        target = self.root / "outside-canary-661"
        target.mkdir()
        (target / "plugin.yaml").write_text(V041_MANIFEST, encoding="utf-8")
        link_cwd = self.root / "link-other"
        link_cwd.mkdir()
        (link_cwd / "hermes-switchyard").symlink_to(target, target_is_directory=True)
        info = lc.inspect_cwd_shadow(cwd=link_cwd, installed_root=self.installed)
        self.assertIsNotNone(info)
        assert info is not None
        self.assertTrue(info["link_or_reparse"])
        self.assertIsNone(info["local_version"])
        self.assertNotIn("outside-canary-661", info["warning"])

        for label, link_target in (("dangling_manifest", self.root / "missing-662.yaml"), ("linked_manifest", target / "plugin.yaml")):
            with self.subTest(label=label):
                cwd = self.root / label
                (cwd / "hermes-switchyard").mkdir(parents=True)
                (cwd / "hermes-switchyard" / "plugin.yaml").symlink_to(link_target)
                m_info = lc.inspect_cwd_shadow(cwd=cwd, installed_root=self.installed)
                self.assertIsNotNone(m_info)
                assert m_info is not None
                self.assertIsNone(m_info["local_version"])

    def test_simulated_windows_junction_and_reparse_point(self) -> None:
        cwd = self.root / "win-reparse"
        shadow = self._make_v041_shadow(cwd)
        real_lstat = os.lstat

        for target_path, expect_link_flag in ((shadow, True), (shadow / "plugin.yaml", False)):
            with self.subTest(target=target_path.name):
                def fake_lstat(path, *args, _target=target_path, **kwargs):
                    st = real_lstat(path, *args, **kwargs)
                    if Path(path) == _target:
                        return SimpleNamespace(
                            st_mode=st.st_mode,
                            st_size=st.st_size,
                            st_file_attributes=lc._WINDOWS_REPARSE_POINT,
                        )
                    return st

                with mock.patch.object(lc.os, "lstat", side_effect=fake_lstat):
                    info = lc.inspect_cwd_shadow(cwd=cwd, installed_root=self.installed)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["link_or_reparse"], expect_link_flag)
                self.assertIsNone(info["local_version"])


@unittest.skipUnless(HAVE_HERMES, "Hermes Agent is not importable in this interpreter")
class CwdShadowCleanupAndDoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="switchyard-shadow-hermes-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "private-home-canary-331"
        self.home.mkdir()
        self.installed = self.home / "plugins" / "hermes-switchyard"
        self.installed.mkdir(parents=True)
        (self.installed / "plugin.yaml").write_text(INSTALLED_MANIFEST, encoding="utf-8")
        (self.installed / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")

        env_patch = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _run_cli(self, *argv: str) -> tuple[int, str]:
        parser = argparse.ArgumentParser()
        switchyard._setup_cli(parser)
        args = parser.parse_args(argv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = args.func(args)
        return rc, buf.getvalue()

    def _make_checkout_shadow(self, parent: Path, *, worktree: bool = False) -> Path:
        shadow = parent / "hermes-switchyard"
        (shadow / ALT_PACKAGE_DIR).mkdir(parents=True)
        (shadow / "plugin.yaml").write_text(V041_MANIFEST, encoding="utf-8")
        (shadow / "SOURCE-MANIFEST.json").write_text('{"plugin":"hermes-switchyard","version":"0.4.1"}', encoding="utf-8")
        if worktree:
            (shadow / ".git").write_text("gitdir: ../wt-canary-444/.git\n", encoding="utf-8")
        else:
            (shadow / ".git").mkdir()
        return shadow

    def test_cleanup_dry_run_and_apply_leave_shadow_untouched_and_keep_legacy_scope(self) -> None:
        work = self.root / "work-canary-332"
        shadow = self._make_checkout_shadow(work, worktree=True)
        shadow_before = _snapshot_tree(shadow)
        home_before = _snapshot_tree(self.home)

        for apply_flag in (False, True):
            with self.subTest(apply=apply_flag):
                res = lc.cleanup_legacy_artifacts(self.home, apply=apply_flag, cwd=work, installed_root=self.installed)
                self.assertEqual((res["status"], res["archive"], res["actions"]), ("clean", None, []))
                self.assertIsNotNone(res["cwd_shadow"])
                text = "\n".join(lc.format_cleanup_report(res))
                self.assertIn("Current-directory shadow check (informational only; outside $HERMES_HOME):", text)
                self.assertIn("installed 0.7.0 vs local 0.4.1", text)
                self.assertIn("Not moved or deleted (even with --apply)", text)
                self.assertIn("mv ./hermes-switchyard ./hermes-switchyard.bak", text)
                self.assertIn("${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-switchyard", text)
                self.assertNotIn("Re-run with --apply", text)
                for secret in (str(self.root), "canary-331", "canary-332", "wt-canary-444"):
                    self.assertNotIn(secret, text)
                self.assertEqual(_snapshot_tree(shadow), shadow_before)
                self.assertEqual(_snapshot_tree(self.home), home_before)

        # Managed legacy skill + external shadow: --apply archives ONLY the managed skill.
        legacy_skill = self.home / "skills" / lc.LEGACY_SKILL_NAME
        legacy_skill.mkdir(parents=True)
        (legacy_skill / "SKILL.md").write_text("---\nname: jev-decision-operations\n---\n", encoding="utf-8")
        applied = lc.cleanup_legacy_artifacts(self.home, apply=True, cwd=work, installed_root=self.installed)
        self.assertEqual(applied["status"], "applied")
        self.assertFalse(legacy_skill.exists())
        self.assertEqual(_snapshot_tree(shadow), shadow_before)
        archive = self.home / applied["archive"].removeprefix("$HERMES_HOME/")
        manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([a["kind"] for a in manifest["actions"]], [lc.KIND_SKILL])

    def test_cli_status_and_cleanup_share_shadow_without_path_leaks(self) -> None:
        work = self.root / "cli-work-canary-333"
        shadow = self._make_checkout_shadow(work)
        shadow_before = _snapshot_tree(shadow)

        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(work)
        with (
            mock.patch.object(switchyard, "_secret", return_value=""),
            mock.patch.object(switchyard, "_tool_exposure_report", return_value=switchyard._unavailable_exposure("test")),
        ):
            rc_json, out_json = self._run_cli("status", "--json")
            rc_text, out_text = self._run_cli("status")
        self.assertEqual((rc_json, rc_text), (0, 0))
        warning = json.loads(out_json)["cwd_shadow_warning"]
        self.assertIn(f"installed {switchyard._plugin_version()} vs local 0.4.1", warning)
        self.assertIn(f"Warning: {warning}", out_text)

        rc_dry, out_dry = self._run_cli("cleanup")
        rc_apply, out_apply = self._run_cli("cleanup", "--apply")
        self.assertEqual((rc_dry, rc_apply), (0, 0))
        for output in (out_json, out_text, out_dry, out_apply):
            self.assertNotIn("canary-333", output)
        self.assertIn("Current-directory shadow check", out_dry)
        self.assertIn("Current-directory shadow check", out_apply)
        self.assertEqual(_snapshot_tree(shadow), shadow_before)

    def test_pinned_plugin_dev_resolver_alignment(self) -> None:
        import hermes_cli.plugin_dev as plugin_dev

        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)

        for label, manifest_name, expect_shadow in (
            ("yaml", "plugin.yaml", True),
            ("yml", "plugin.yml", True),
            ("json", "plugin.json", True),
            ("no_manifest", None, False),
        ):
            with self.subTest(label=label):
                cwd = self.root / f"resolver-{label}"
                shadow = cwd / "hermes-switchyard"
                shadow.mkdir(parents=True)
                if manifest_name == "plugin.json":
                    (shadow / manifest_name).write_text('{"name":"hermes-switchyard","version":"0.4.1"}', encoding="utf-8")
                elif manifest_name is not None:
                    (shadow / manifest_name).write_text(V041_MANIFEST, encoding="utf-8")
                os.chdir(cwd)
                resolved = plugin_dev.resolve_plugin_path("hermes-switchyard")
                detected = lc.inspect_cwd_shadow(cwd=cwd, installed_root=self.installed)
                if expect_shadow:
                    self.assertEqual(resolved, shadow.resolve())
                    self.assertIsNotNone(detected)
                    self.assertEqual(plugin_dev.resolve_plugin_path(str(self.installed)), self.installed.resolve())
                else:
                    self.assertEqual(resolved, self.installed.resolve())
                    self.assertIsNone(detected)


if __name__ == "__main__":
    unittest.main()
