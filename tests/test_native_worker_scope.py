import tempfile
import unittest
from pathlib import Path
import stat
from types import SimpleNamespace
from unittest import mock

from native.refresh_worker import resolve_execution_scope


class NativeWorkerScopeTests(unittest.TestCase):
    def test_frozen_production_layout_derives_only_the_application_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "CodexCostMonitor.exe").touch()
            expected_db = root / "data" / "monitor.sqlite3"
            expected_db.parent.mkdir()
            expected_db.touch()
            executable = root / "native-runtime" / "worker" / "refresh_worker.exe"

            scope = resolve_execution_scope(executable, True, root, None, None, None)

            self.assertEqual(scope["mode"], "production")
            self.assertEqual(scope["root"], root.resolve())
            self.assertEqual(scope["db"], (root / "data" / "monitor.sqlite3").resolve())

    def test_production_accepts_only_the_exact_database_and_no_overrides(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "CodexCostMonitor.exe").touch()
            executable = root / "native-runtime" / "worker" / "refresh_worker.exe"
            expected_db = root / "data" / "monitor.sqlite3"
            expected_db.parent.mkdir()
            expected_db.touch()

            accepted = resolve_execution_scope(executable, True, root, expected_db, None, None)
            self.assertEqual(accepted["db"], expected_db.resolve())
            for db, candidate, codex_home in (
                (root / "data" / "other.sqlite3", None, None),
                (None, root / "build" / "candidate-test", None),
                (None, None, root / "logs"),
            ):
                with self.subTest(db=db, candidate=candidate, codex_home=codex_home):
                    with self.assertRaises(ValueError):
                        resolve_execution_scope(executable, True, root, db, candidate, codex_home)

    def test_production_layout_requires_application_root_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable = root / "native-runtime" / "worker" / "refresh_worker.exe"
            with self.assertRaises(ValueError):
                resolve_execution_scope(executable, True, root, None, None, None)

    def test_missing_production_database_is_accepted_for_first_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "CodexCostMonitor.exe").touch()
            (root / "data").mkdir()
            expected_db = root / "data" / "monitor.sqlite3"
            executable = root / "native-runtime" / "worker" / "refresh_worker.exe"
            scope = resolve_execution_scope(executable, True, root, None, None, None)
            self.assertEqual(scope["db"], expected_db)
            self.assertFalse(expected_db.exists())

    def test_first_run_accepts_exact_database_argument_without_creating_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "CodexCostMonitor.exe").touch()
            (root / "data").mkdir()
            expected_db = root / "data" / "monitor.sqlite3"
            executable = root / "native-runtime" / "worker" / "refresh_worker.exe"

            scope = resolve_execution_scope(executable, True, root, expected_db, None, None)

            self.assertEqual(scope["db"], expected_db)
            self.assertFalse(expected_db.exists())

    def test_production_data_directory_reparse_flag_is_denied(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "CodexCostMonitor.exe").touch()
            data_dir = root / "data"
            data_dir.mkdir()
            executable = root / "native-runtime" / "worker" / "refresh_worker.exe"
            concrete_path = type(data_dir)
            original_stat = concrete_path.stat

            def stat_with_junction(path, *args, **kwargs):
                if path == data_dir and kwargs.get("follow_symlinks") is False:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
                return original_stat(path, *args, **kwargs)

            with mock.patch.object(concrete_path, "stat", stat_with_junction):
                with self.assertRaises(ValueError):
                    resolve_execution_scope(executable, True, root, None, None, None)

    def test_production_database_symlink_to_another_file_is_denied(self):
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryDirectory() as external:
            root = Path(temporary)
            (root / "CodexCostMonitor.exe").touch()
            (root / "data").mkdir()
            executable = root / "native-runtime" / "worker" / "refresh_worker.exe"
            external_db = Path(external) / "monitor.sqlite3"
            external_db.touch()
            expected_db = root / "data" / "monitor.sqlite3"
            try:
                expected_db.symlink_to(external_db)
            except OSError as exc:
                self.skipTest(f"symbolic links unavailable in test environment: {exc}")

            with self.assertRaises(ValueError):
                resolve_execution_scope(executable, True, root, None, None, None)

    def test_production_rejects_a_canonical_path_that_leaves_the_project_root(self):
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryDirectory() as external:
            root = Path(temporary)
            (root / "CodexCostMonitor.exe").touch()
            expected_db = root / "data" / "monitor.sqlite3"
            expected_db.parent.mkdir()
            expected_db.touch()
            external_db = Path(external) / "monitor.sqlite3"
            external_db.touch()
            executable = root / "native-runtime" / "worker" / "refresh_worker.exe"
            concrete_path = type(expected_db)
            original_resolve = concrete_path.resolve

            def resolve_with_external_target(path, strict=False):
                if path == expected_db:
                    return external_db
                return original_resolve(path, strict=strict)

            with mock.patch.object(concrete_path, "resolve", resolve_with_external_target):
                with self.assertRaises(ValueError):
                    resolve_execution_scope(executable, True, root, None, None, None)

    def test_frozen_candidate_layout_remains_confined_to_its_candidate_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            candidate = project / "build" / "candidate-native-release-20261122"
            executable = candidate / "native" / "worker" / "refresh_worker.exe"
            db = candidate / "data" / "monitor.sqlite3"

            scope = resolve_execution_scope(executable, True, project, db, candidate, None)
            self.assertEqual(scope["mode"], "candidate")
            self.assertEqual(scope["root"], candidate.resolve())
            self.assertEqual(scope["db"], db.resolve())
            with self.assertRaises(ValueError):
                resolve_execution_scope(executable, True, project, project / "data" / "monitor.sqlite3", candidate, None)

    def test_source_mode_accepts_only_direct_candidate_children_of_project_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            candidate = project / "build" / "candidate-source-test"
            db = candidate / "data" / "monitor.sqlite3"
            executable = project / "native" / "refresh_worker.py"

            scope = resolve_execution_scope(executable, False, project, db, candidate, None)
            self.assertEqual(scope["mode"], "candidate")
            self.assertEqual(scope["root"], candidate.resolve())
            with self.assertRaises(ValueError):
                resolve_execution_scope(executable, False, project, project / "data" / "monitor.sqlite3", candidate, None)


if __name__ == "__main__":
    unittest.main()
