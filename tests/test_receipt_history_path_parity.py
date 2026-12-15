"""Path-safety parity tests for ``receipt-history.jsonl``.

Verifies safe no-op handling for unsafe parent/ancestor directories, Windows
reparse points (synthetic across platforms and native NTFS junctions on
Windows), hardlinks, lock-file redirection, read-only no-creation behavior,
private file permissions, normal valid records, and the bounded append fast
path. All tests run offline against isolated temporary directories.
"""
from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from hermes_switchyard import host_compat
from hermes_switchyard import receipt_history as rh
from hermes_switchyard import receipt_state

HAVE_HERMES_SCOPE = (
    importlib.util.find_spec("hermes_scope") is not None
    and importlib.util.find_spec("hermes_constants") is not None
    and importlib.util.find_spec("plugins.plugin_storage") is not None
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


def _receipt(**overrides):
    identity = {
        "plugin": receipt_state.PLUGIN_NAME,
        "version": "0.7.0",
        "source_sha": "unavailable",
    }
    receipt = {
        "terminal_state": "local_selection",
        "source": "local",
        "selected": "docker-management",
        "hosted_attempted": False,
        "hosted_succeeded": False,
        "hosted_error": None,
        "hosted_skip_reason": None,
        "abstention_reason": None,
        "jev_model": None,
        "request_id": None,
        "request_count": 0,
        "latency_ms": 5.0,
        "total_latency_ms": 5.0,
        "total_usage": {},
        "candidate_count": 2,
        "offered_count": 0,
        "excluded_count": 0,
        "shortlist_policy": None,
        "verified": False,
        "advisory_only": True,
        "plugin_identity": identity,
        "source_sha": "unavailable",
    }
    receipt.update(overrides)
    return receipt


class _ReparsePointStat:
    """Wrap a real ``os.stat_result`` with ``FILE_ATTRIBUTE_REPARSE_POINT`` set."""

    def __init__(self, info: os.stat_result) -> None:
        self._info = info
        self.st_file_attributes = (
            getattr(info, "st_file_attributes", 0) | receipt_state._WINDOWS_REPARSE_POINT
        )

    def __getattr__(self, name: str):
        return getattr(self._info, name)


class ReceiptHistoryPathParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rh-parity-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "hermes-home"
        self.home.mkdir()
        self.data = self.root / "data"
        self._env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._tmp.cleanup)

    def _seed(self, directory: Path, turn_id: str = "t1") -> Path:
        self.assertTrue(
            rh.append_receipt_history(
                _receipt(),
                session_id="s1",
                turn_id=turn_id,
                platform="cli",
                now=NOW,
                data_dir=directory,
            )
        )
        return directory / rh.HISTORY_FILE_NAME

    def test_valid_records_fast_path_update_and_compaction_are_preserved(self) -> None:
        history = self._seed(self.data, turn_id="t0")
        with (
            mock.patch.object(rh, "_write_lines", side_effect=AssertionError("unexpected compaction")),
            mock.patch.object(rh.os, "fsync", side_effect=AssertionError("unexpected fsync")),
        ):
            for idx in range(1, 6):
                self.assertTrue(
                    rh.append_receipt_history(
                        _receipt(),
                        session_id="s1",
                        turn_id=f"t{idx}",
                        now=NOW,
                        data_dir=self.data,
                        max_records=20,
                    )
                )
        rows = rh.read_history(data_dir=self.data)
        self.assertEqual([row["turn_id"] for row in rows], [f"t{i}" for i in range(6)])

        updated = dict(_receipt(), model_skill_views=["docker-management"])
        self.assertTrue(
            rh.update_turn_receipt(updated, session_id="s1", turn_id="t3", data_dir=self.data)
        )
        reloaded = rh.read_history(data_dir=self.data)
        self.assertEqual(reloaded[3]["receipt"]["model_skill_views"], ["docker-management"])

        self.assertTrue(
            rh.append_receipt_history(
                _receipt(),
                session_id="s1",
                turn_id="t6",
                now=NOW,
                data_dir=self.data,
                max_records=3,
            )
        )
        compacted = rh.read_history(data_dir=self.data)
        self.assertEqual([row["turn_id"] for row in compacted], ["t4", "t5", "t6"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(history.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o700)

    def test_read_only_and_missing_update_never_create_directories(self) -> None:
        absent = self.root / "absent-dir" / "nested"
        self.assertEqual(rh.read_history(data_dir=absent), [])
        self.assertEqual(rh.routing_stats(data_dir=absent)["turns"], 0)
        self.assertFalse(
            rh.update_turn_receipt(_receipt(), session_id="s1", turn_id="t1", data_dir=absent)
        )
        self.assertFalse(absent.exists())
        self.assertFalse(absent.parent.exists())

        # Default data_dir=None lookup must not invoke creating _plugin_data_dir()
        # or create <HERMES_HOME>/plugin-data on a fresh profile or when home is unavailable.
        with mock.patch.object(
            receipt_state,
            "_plugin_data_dir",
            side_effect=AssertionError("read-only path called creating accessor"),
        ):
            self.assertEqual(rh.read_history(), [])
            self.assertEqual(rh.session_receipts("s1"), [])
            self.assertEqual(rh.last_receipts(5), [])
            self.assertEqual(rh.routing_stats()["turns"], 0)
            self.assertFalse(rh.update_turn_receipt(_receipt(), session_id="s1", turn_id="t1"))
            with (
                mock.patch.object(host_compat, "host_attr", return_value=None),
                mock.patch.object(receipt_state, "_hermes_home", return_value=None),
            ):
                self.assertEqual(rh.read_history(), [])
                self.assertEqual(rh.routing_stats()["turns"], 0)
                self.assertFalse(rh.update_turn_receipt(_receipt(), session_id="s1", turn_id="t1"))
        self.assertFalse((self.home / "plugin-data").exists())

    def test_explicit_data_dir_preserves_literal_tilde(self) -> None:
        literal_dir = self.root / "~"
        self.assertEqual(rh.history_path("~"), Path("~") / rh.HISTORY_FILE_NAME)
        self.assertEqual(rh.history_path(literal_dir), literal_dir / rh.HISTORY_FILE_NAME)
        self.assertTrue(
            rh.append_receipt_history(
                _receipt(), session_id="s1", turn_id="t1", now=NOW, data_dir=literal_dir
            )
        )
        self.assertTrue((literal_dir / rh.HISTORY_FILE_NAME).is_file())
        self.assertEqual([r["turn_id"] for r in rh.read_history(data_dir=literal_dir)], ["t1"])

    def test_file_as_parent_directory_is_refused(self) -> None:
        not_a_dir = self.root / "regular-file"
        not_a_dir.write_text("sentinel\n", encoding="ascii")
        original = not_a_dir.read_bytes()

        for target in (not_a_dir, not_a_dir / "nested"):
            with self.subTest(target=target.name):
                self.assertEqual(rh.read_history(data_dir=target), [])
                self.assertFalse(
                    rh.append_receipt_history(_receipt(), session_id="s1", turn_id="t1", data_dir=target)
                )
                self.assertFalse(
                    rh.update_turn_receipt(_receipt(), session_id="s1", turn_id="t1", data_dir=target)
                )
        self.assertEqual(not_a_dir.read_bytes(), original)

    def test_hardlink_history_and_lock_files_are_refused(self) -> None:
        history = self._seed(self.data, turn_id="t1")
        linked = self.root / "linked-history.jsonl"
        os.link(history, linked)
        original = history.read_bytes()

        self.assertEqual(rh.read_history(data_dir=self.data), [])
        self.assertEqual(rh.routing_stats(data_dir=self.data)["turns"], 0)
        self.assertFalse(
            rh.append_receipt_history(_receipt(), session_id="s1", turn_id="t2", data_dir=self.data)
        )
        self.assertFalse(
            rh.append_receipt_history(
                _receipt(), session_id="s1", turn_id="t2", data_dir=self.data, max_records=1
            )
        )
        self.assertFalse(
            rh.update_turn_receipt(_receipt(), session_id="s1", turn_id="t1", data_dir=self.data)
        )
        self.assertFalse(rh._write_lines(history, ["{}"]))
        self.assertEqual(history.read_bytes(), original)
        self.assertEqual(linked.read_bytes(), original)

        linked.unlink()
        self.assertEqual(len(rh.read_history(data_dir=self.data)), 1)

        # Hardlinked sidecar lock file is also refused without modifying history.
        lock_file = self.data / rh.HISTORY_LOCK_NAME
        linked_lock = self.root / "linked-lock"
        os.link(lock_file, linked_lock)
        self.assertFalse(
            rh.append_receipt_history(_receipt(), session_id="s1", turn_id="t2", data_dir=self.data)
        )
        self.assertFalse(
            rh.update_turn_receipt(_receipt(), session_id="s1", turn_id="t1", data_dir=self.data)
        )
        self.assertEqual(history.read_bytes(), original)

    @unittest.skipIf(os.name == "nt", "POSIX file mode bits")
    def test_permissive_file_blocked_on_fast_append_and_repaired_on_compaction(self) -> None:
        history = self._seed(self.data, turn_id="t1")
        original = history.read_bytes()
        # Recreate under a group-readable umask (0640) so non-owner bits are set
        # without using world-readable permissions.
        old_umask = os.umask(0o027)
        try:
            history.unlink()
            history.write_bytes(original)
        finally:
            os.umask(old_umask)
        self.assertEqual(stat.S_IMODE(history.stat().st_mode), 0o640)
        before = history.lstat()
        self.assertFalse(rh._append_line(history, "{}", before))

        # append_receipt_history routes permissive files through atomic compaction -> 0600.
        self.assertTrue(
            rh.append_receipt_history(_receipt(), session_id="s1", turn_id="t2", now=NOW, data_dir=self.data)
        )
        self.assertEqual(stat.S_IMODE(history.stat().st_mode), 0o600)
        self.assertEqual([r["turn_id"] for r in rh.read_history(data_dir=self.data)], ["t1", "t2"])

    @unittest.skipIf(os.name == "nt", "symlink privileges vary on Windows")
    def test_symlinked_parent_ancestor_default_dir_and_lock_are_refused(self) -> None:
        outside = self.root / "outside"
        outside_nested = outside / "nested"
        outside_file = self._seed(outside, turn_id="t1")
        outside_nested_file = self._seed(outside_nested, turn_id="t1")
        outside_bytes = outside_file.read_bytes()
        nested_bytes = outside_nested_file.read_bytes()

        sym_parent = self.root / "sym-parent"
        sym_parent.symlink_to(outside)

        for label, target_dir in (("direct-parent", sym_parent), ("ancestor", sym_parent / "nested")):
            with self.subTest(label=label):
                self.assertEqual(rh.read_history(data_dir=target_dir), [])
                self.assertEqual(rh.routing_stats(data_dir=target_dir)["turns"], 0)
                self.assertFalse(
                    rh.append_receipt_history(
                        _receipt(), session_id="s1", turn_id="t2", now=NOW, data_dir=target_dir
                    )
                )
                self.assertFalse(
                    rh.append_receipt_history(
                        _receipt(),
                        session_id="s1",
                        turn_id="t2",
                        now=NOW,
                        data_dir=target_dir,
                        max_records=1,
                    )
                )
                self.assertFalse(
                    rh.update_turn_receipt(
                        _receipt(), session_id="s1", turn_id="t1", data_dir=target_dir
                    )
                )
                self.assertFalse(rh._write_lines(target_dir / rh.HISTORY_FILE_NAME, ["{}"]))
        self.assertEqual(outside_file.read_bytes(), outside_bytes)
        self.assertEqual(outside_nested_file.read_bytes(), nested_bytes)

        # Default HERMES_HOME/plugin-data symlink fails before _plugin_data_dir() can create subdirs.
        outside_default = self.root / "outside-default"
        outside_default.mkdir()
        (self.home / "plugin-data").symlink_to(outside_default)
        with mock.patch.object(
            receipt_state,
            "_plugin_data_dir",
            side_effect=AssertionError("must not invoke creating accessor through unsafe plugin-data"),
        ):
            self.assertEqual(rh.read_history(), [])
            self.assertFalse(rh.append_receipt_history(_receipt(), session_id="s1", turn_id="t1", now=NOW))
            self.assertFalse(rh.update_turn_receipt(_receipt(), session_id="s1", turn_id="t1"))
        self.assertEqual(list(outside_default.iterdir()), [])

        # Symlinked sidecar lock file is refused.
        safe_dir = self.root / "safe-lock-check"
        safe_history = self._seed(safe_dir, turn_id="t1")
        safe_bytes = safe_history.read_bytes()
        lock_target = self.root / "lock-outside"
        lock_target.write_text("keep", encoding="ascii")
        lock_path = safe_dir / rh.HISTORY_LOCK_NAME
        lock_path.unlink()
        lock_path.symlink_to(lock_target)
        self.assertFalse(
            rh.append_receipt_history(_receipt(), session_id="s1", turn_id="t2", now=NOW, data_dir=safe_dir)
        )
        self.assertFalse(
            rh.update_turn_receipt(_receipt(), session_id="s1", turn_id="t1", data_dir=safe_dir)
        )
        self.assertEqual(safe_history.read_bytes(), safe_bytes)
        self.assertEqual(lock_target.read_text(encoding="ascii"), "keep")

    def test_windows_reparse_points_are_refused_on_read_append_compaction_and_update(self) -> None:
        ancestor = self.root / "rp-ancestor"
        nested = ancestor / "nested"
        history = self._seed(nested, turn_id="t1")
        lock_path = nested / rh.HISTORY_LOCK_NAME
        original = history.read_bytes()
        real_lstat = Path.lstat

        for label, flagged_target in (
            ("history-file", history),
            ("parent-dir", nested),
            ("ancestor-dir", ancestor),
            ("lock-file", lock_path),
        ):
            def flagged_lstat(path: Path, target: Path = flagged_target):
                info = real_lstat(path)
                return _ReparsePointStat(info) if path == target else info

            with self.subTest(label=label), mock.patch.object(Path, "lstat", flagged_lstat):
                if label != "lock-file":
                    self.assertEqual(rh.read_history(data_dir=nested), [])
                    self.assertEqual(rh.routing_stats(data_dir=nested)["turns"], 0)
                    self.assertEqual(rh._read_lines(history, rh.DEFAULT_MAX_BYTES), [])
                    self.assertFalse(rh._ends_with_newline(history, len(original)))
                    self.assertFalse(rh._write_lines(history, ["{}"]))
                    self.assertFalse(rh._append_line(history, "{}", real_lstat(history)))
                self.assertFalse(
                    rh.append_receipt_history(
                        _receipt(), session_id="s1", turn_id="t2", now=NOW, data_dir=nested
                    )
                )
                self.assertFalse(
                    rh.append_receipt_history(
                        _receipt(),
                        session_id="s1",
                        turn_id="t2",
                        now=NOW,
                        data_dir=nested,
                        max_records=1,
                    )
                )
                self.assertFalse(
                    rh.update_turn_receipt(
                        _receipt(), session_id="s1", turn_id="t1", data_dir=nested
                    )
                )
            self.assertEqual(history.read_bytes(), original)

        # Unpatched path still reads cleanly after all refused attempts.
        self.assertEqual([r["turn_id"] for r in rh.read_history(data_dir=nested)], ["t1"])

    def test_windows_reparse_point_on_new_write_parent_creates_no_files(self) -> None:
        base_parent = self.root / "rp-new-parent"
        base_parent.mkdir()
        target_child = base_parent / "child"
        real_lstat = Path.lstat

        def flagged_lstat(path: Path):
            info = real_lstat(path)
            return _ReparsePointStat(info) if path == base_parent else info

        with mock.patch.object(Path, "lstat", flagged_lstat):
            self.assertFalse(
                rh.append_receipt_history(
                    _receipt(), session_id="s1", turn_id="t1", now=NOW, data_dir=target_child
                )
            )
        self.assertEqual(list(base_parent.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "native Windows NTFS junction check")
    def test_native_windows_junction_parent_and_ancestor_are_refused(self) -> None:
        outside = self.root / "nt-outside"
        outside_nested = outside / "nested"
        outside_file = self._seed(outside, turn_id="t1")
        outside_nested_file = self._seed(outside_nested, turn_id="t1")
        outside_bytes = outside_file.read_bytes()
        nested_bytes = outside_nested_file.read_bytes()

        junction = self.root / "nt-junction"
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or not junction.exists():
            self.skipTest("NTFS directory junction creation unavailable")
        self.addCleanup(lambda: os.rmdir(junction) if os.path.lexists(junction) else None)

        for label, target_dir in (
            ("direct-junction", junction),
            ("junction-ancestor", junction / "nested"),
            ("junction-new-child", junction / "uncreated"),
        ):
            with self.subTest(label=label):
                self.assertEqual(rh.read_history(data_dir=target_dir), [])
                self.assertFalse(
                    rh.append_receipt_history(
                        _receipt(), session_id="s1", turn_id="t2", now=NOW, data_dir=target_dir
                    )
                )
                self.assertFalse(
                    rh.append_receipt_history(
                        _receipt(),
                        session_id="s1",
                        turn_id="t2",
                        now=NOW,
                        data_dir=target_dir,
                        max_records=1,
                    )
                )
                self.assertFalse(
                    rh.update_turn_receipt(
                        _receipt(), session_id="s1", turn_id="t1", data_dir=target_dir
                    )
                )
        self.assertFalse((outside / "uncreated").exists())
        self.assertEqual(outside_file.read_bytes(), outside_bytes)
        self.assertEqual(outside_nested_file.read_bytes(), nested_bytes)

    @unittest.skipUnless(HAVE_HERMES_SCOPE, "pinned native Hermes scope unavailable")
    def test_bound_profile_scope_isolates_read_append_update_compaction_and_safety(self) -> None:
        import hermes_scope

        home_a = self.home
        home_b = self.root / "hermes-home-b"
        home_b.mkdir()

        # Seed ambient profile A with distinct + overlapping turn IDs.
        self.assertTrue(
            rh.append_receipt_history(
                _receipt(selected="skill-a-only"),
                session_id="s-a",
                turn_id="t-a-1",
                now=NOW,
            )
        )
        self.assertTrue(
            rh.append_receipt_history(
                _receipt(selected="skill-a-shared"),
                session_id="s-shared",
                turn_id="t-shared",
                now=NOW,
            )
        )
        history_a = home_a / "plugin-data" / receipt_state.PLUGIN_NAME / rh.HISTORY_FILE_NAME
        history_a_bytes = history_a.read_bytes()

        # Bind profile B (fresh, missing plugin-data): read/update must return empty/False
        # without creating B/plugin-data or touching A.
        token = hermes_scope.push_state(home=home_b)
        try:
            self.assertEqual(rh.read_history(), [])
            self.assertEqual(rh.routing_stats()["turns"], 0)
            self.assertFalse(
                rh.update_turn_receipt(
                    _receipt(selected="should-not-touch-a"),
                    session_id="s-shared",
                    turn_id="t-shared",
                )
            )
            self.assertFalse((home_b / "plugin-data").exists())
            self.assertEqual(history_a.read_bytes(), history_a_bytes)

            # Append distinct + overlapping turn IDs in bound profile B.
            self.assertTrue(
                rh.append_receipt_history(
                    _receipt(selected="skill-b-shared"),
                    session_id="s-shared",
                    turn_id="t-shared",
                    now=NOW,
                )
            )
            self.assertTrue(
                rh.append_receipt_history(
                    _receipt(selected="skill-b-only"),
                    session_id="s-b",
                    turn_id="t-b-2",
                    now=NOW,
                )
            )
            rows_b = rh.read_history()
            self.assertEqual(
                [(r["session_id"], r["turn_id"], r["receipt"]["selected"]) for r in rows_b],
                [
                    ("s-shared", "t-shared", "skill-b-shared"),
                    ("s-b", "t-b-2", "skill-b-only"),
                ],
            )
            # Update overlapping turn ID touches only B, never A.
            self.assertTrue(
                rh.update_turn_receipt(
                    _receipt(selected="skill-b-updated"),
                    session_id="s-shared",
                    turn_id="t-shared",
                )
            )
            self.assertEqual(
                [r["receipt"]["selected"] for r in rh.read_history()],
                ["skill-b-updated", "skill-b-only"],
            )
            # Compaction in B compacts only B, never A.
            self.assertTrue(
                rh.append_receipt_history(
                    _receipt(selected="skill-b-compact"),
                    session_id="s-b",
                    turn_id="t-b-3",
                    now=NOW,
                    max_records=2,
                )
            )
            self.assertEqual(
                [r["receipt"]["selected"] for r in rh.read_history()],
                ["skill-b-only", "skill-b-compact"],
            )
            self.assertEqual(history_a.read_bytes(), history_a_bytes)

            # Unsafe A (reparse point on A's plugin-data dir) must NOT block B.
            plugin_dir_a = home_a / "plugin-data" / receipt_state.PLUGIN_NAME
            real_lstat = Path.lstat

            def flag_a_reparse(path: Path):
                info = real_lstat(path)
                return _ReparsePointStat(info) if path == plugin_dir_a else info

            with mock.patch.object(Path, "lstat", flag_a_reparse):
                self.assertEqual(len(rh.read_history()), 2)
                self.assertTrue(
                    rh.append_receipt_history(
                        _receipt(selected="skill-b-after-unsafe-a"),
                        session_id="s-b",
                        turn_id="t-b-4",
                        now=NOW,
                    )
                )
                self.assertTrue(
                    rh.update_turn_receipt(
                        _receipt(selected="skill-b-after-unsafe-a-upd"),
                        session_id="s-b",
                        turn_id="t-b-4",
                    )
                )
            self.assertEqual(history_a.read_bytes(), history_a_bytes)

            # Unsafe B (reparse point on B's plugin-data dir) MUST still be refused.
            plugin_dir_b = home_b / "plugin-data" / receipt_state.PLUGIN_NAME
            history_b = plugin_dir_b / rh.HISTORY_FILE_NAME
            history_b_bytes = history_b.read_bytes()

            def flag_b_reparse(path: Path):
                info = real_lstat(path)
                return _ReparsePointStat(info) if path == plugin_dir_b else info

            with mock.patch.object(Path, "lstat", flag_b_reparse):
                self.assertEqual(rh.read_history(), [])
                self.assertFalse(
                    rh.append_receipt_history(
                        _receipt(selected="should-not-write-b"),
                        session_id="s-b",
                        turn_id="t-b-5",
                        now=NOW,
                    )
                )
                self.assertFalse(
                    rh.update_turn_receipt(
                        _receipt(selected="should-not-update-b"),
                        session_id="s-b",
                        turn_id="t-b-4",
                    )
                )
            self.assertEqual(history_b.read_bytes(), history_b_bytes)
        finally:
            hermes_scope.pop_state(token)

        # Context restoration: ambient profile A is active again with its original records intact.
        rows_a_after = rh.read_history()
        self.assertEqual(
            [(r["session_id"], r["turn_id"], r["receipt"]["selected"]) for r in rows_a_after],
            [
                ("s-a", "t-a-1", "skill-a-only"),
                ("s-shared", "t-shared", "skill-a-shared"),
            ],
        )

        # POSIX symlink isolation: symlinked A cannot block B; symlinked B is refused.
        if os.name != "nt":
            home_a_sym = self.root / "hermes-home-a-sym"
            home_b_clean = self.root / "hermes-home-b-clean"
            home_b_sym = self.root / "hermes-home-b-sym"
            outside_a = self.root / "outside-a"
            outside_b = self.root / "outside-b"
            for directory in (home_a_sym, home_b_clean, home_b_sym, outside_a, outside_b):
                directory.mkdir()
            (home_a_sym / "plugin-data").mkdir()
            (home_a_sym / "plugin-data" / receipt_state.PLUGIN_NAME).symlink_to(outside_a)
            (home_b_sym / "plugin-data").symlink_to(outside_b)

            with mock.patch.dict(os.environ, {"HERMES_HOME": str(home_a_sym)}):
                tok_clean = hermes_scope.push_state(home=home_b_clean)
                try:
                    self.assertTrue(
                        rh.append_receipt_history(
                            _receipt(selected="skill-b-clean"),
                            session_id="s-clean",
                            turn_id="t-1",
                            now=NOW,
                        )
                    )
                    self.assertEqual(
                        [r["receipt"]["selected"] for r in rh.read_history()],
                        ["skill-b-clean"],
                    )
                finally:
                    hermes_scope.pop_state(tok_clean)
                self.assertEqual(list(outside_a.iterdir()), [])

                tok_unsafe = hermes_scope.push_state(home=home_b_sym)
                try:
                    self.assertEqual(rh.read_history(), [])
                    self.assertFalse(
                        rh.append_receipt_history(
                            _receipt(selected="blocked-b"),
                            session_id="s-blocked",
                            turn_id="t-1",
                            now=NOW,
                        )
                    )
                    self.assertFalse(
                        rh.update_turn_receipt(
                            _receipt(selected="blocked-b"),
                            session_id="s-blocked",
                            turn_id="t-1",
                        )
                    )
                finally:
                    hermes_scope.pop_state(tok_unsafe)
                self.assertEqual(list(outside_b.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
