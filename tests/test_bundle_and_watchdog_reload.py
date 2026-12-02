"""Tests for code bundle packaging, offline archive apply/rollback, watchdog self-restart, and code download."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from dagrunner.package import (
    BUNDLE_MANIFEST,
    UpdateError,
    apply_code_archive,
    build_code_bundle,
    compute_code_hash,
    inspect_update_archive,
    rollback_code_backup,
)
from dagrunner.satellite.update import SatelliteUpdater
from dagrunner.server.update import UpdateService
from dagrunner.watchdog.state import (
    get_pending_update,
    heartbeat,
    request_restart,
    request_update,
)
from dagrunner.watchdog.supervisor import (
    EXIT_OK,
    EXIT_SELF_RESTART,
    Settings,
    Watchdog,
    WatchdogConfig,
)


def _make_fake_repo(root: Path, version: str = "1.0.0", extra_py: str = "", reqs: str = "flask>=3.0\n") -> None:
    (root / "dagrunner").mkdir(parents=True, exist_ok=True)
    (root / "dagrunner" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "dagrunner" / "core.py").write_text(f"VALUE = {version!r}\n", encoding="utf-8")
    if extra_py:
        (root / "dagrunner" / extra_py).write_text("OLD = True\n", encoding="utf-8")
    (root / "dagrunner" / "__pycache__").mkdir(exist_ok=True)
    (root / "dagrunner" / "__pycache__" / "core.cpython-311.pyc").write_bytes(b"pyc")
    (root / "var" / "examples").mkdir(parents=True, exist_ok=True)
    (root / "var" / "examples" / "satellite.example.yaml").write_text("satellite: {}\n", encoding="utf-8")
    (root / "var" / "config.yaml").write_text("secret: keep-me\n", encoding="utf-8")
    (root / "var" / "scheduler.db").write_bytes(b"sqlite-data")
    (root / "var" / "logs").mkdir(parents=True, exist_ok=True)
    (root / "var" / "logs" / "server.out.log").write_text("log-line\n", encoding="utf-8")
    (root / "run_server.py").write_text("# server\n", encoding="utf-8")
    (root / "run_satellite.py").write_text("# satellite\n", encoding="utf-8")
    (root / "run_tee.py").write_text("# tee\n", encoding="utf-8")
    (root / "requirements.txt").write_text(reqs, encoding="utf-8")


class _FakeProc:
    _next_pid = 9000

    def __init__(self, alive: bool = True, exit_code: int = 0) -> None:
        _FakeProc._next_pid += 1
        self.pid = _FakeProc._next_pid
        self._alive = alive
        self._exit_code = exit_code

    def poll(self):
        return None if self._alive else self._exit_code

    def terminate(self):
        self._alive = False


class CodeBundleTests(unittest.TestCase):
    def test_build_code_bundle_uses_allowlist_and_excludes_runtime_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_fake_repo(root, version="1.2.3")
            bundle = build_code_bundle(root)
            self.assertEqual(bundle["version"], "1.2.3")
            self.assertGreater(bundle["file_count"], 0)
            with zipfile.ZipFile(bundle["path"], "r") as zf:
                names = set(zf.namelist())
            self.assertIn("dagrunner/__init__.py", names)
            self.assertIn("run_satellite.py", names)
            self.assertIn("var/examples/satellite.example.yaml", names)
            self.assertIn(BUNDLE_MANIFEST, names)
            # Runtime files and pycache must NOT be packaged
            self.assertNotIn("var/config.yaml", names)
            self.assertNotIn("var/scheduler.db", names)
            self.assertNotIn("var/logs/server.out.log", names)
            self.assertFalse(any("__pycache__" in n or n.endswith(".pyc") for n in names))

    def test_inspect_tar_gz_with_wrapper_dir_and_requirements_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "current"
            _make_fake_repo(root, version="1.0.0", reqs="flask>=3.0\n")
            archive = Path(tmp) / "DAG-Runner-1.5.0.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                for rel, content in [
                    ("DAG-Runner-1.5.0/dagrunner/__init__.py", b'__version__ = "1.5.0"\n'),
                    ("DAG-Runner-1.5.0/requirements.txt", b"flask>=3.0\npyyaml>=6.0\n"),
                ]:
                    info = tarfile.TarInfo(rel)
                    info.size = len(content)
                    tf.addfile(info, io.BytesIO(content))
            meta = inspect_update_archive(archive, current_root=root)
            self.assertTrue(meta["valid"])
            self.assertEqual(meta["version"], "1.5.0")
            self.assertTrue(meta["is_newer"])
            self.assertFalse(meta["is_older"])
            self.assertTrue(meta["requirements_changed"])
            self.assertIn("+ pyyaml>=6.0", meta["requirements_diff"])

    def test_inspect_rejects_zip_slip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_zip = Path(tmp) / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.py", "evil")
                zf.writestr("dagrunner/__init__.py", '__version__ = "2.0.0"\n')
            with self.assertRaises(UpdateError):
                inspect_update_archive(bad_zip)

    def test_apply_and_rollback_preserves_var_and_cleans_deleted_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_root = Path(tmp) / "old"
            new_src = Path(tmp) / "new_src"
            _make_fake_repo(old_root, version="1.0.0", extra_py="stale.py")
            _make_fake_repo(new_src, version="2.0.0")
            bundle = build_code_bundle(new_src, output_path=Path(tmp) / "v2.zip")
            backup_dir = old_root / "var" / "updates" / ".backup-test"

            result = apply_code_archive(
                bundle["path"],
                old_root,
                backup_dir=backup_dir,
                expected_sha256=bundle["sha256"],
            )
            self.assertEqual(result["version"], "2.0.0")
            self.assertIn('2.0.0', (old_root / "dagrunner" / "__init__.py").read_text(encoding="utf-8"))
            self.assertFalse((old_root / "dagrunner" / "stale.py").exists())
            # User runtime files untouched
            self.assertEqual((old_root / "var" / "config.yaml").read_text(encoding="utf-8"), "secret: keep-me\n")
            self.assertEqual((old_root / "var" / "scheduler.db").read_bytes(), b"sqlite-data")

            # Rollback restores 1.0.0 and stale.py
            self.assertTrue(rollback_code_backup(backup_dir, old_root))
            self.assertIn('1.0.0', (old_root / "dagrunner" / "__init__.py").read_text(encoding="utf-8"))
            self.assertTrue((old_root / "dagrunner" / "stale.py").exists())


class WatchdogSelfRestartAndRollbackTests(unittest.TestCase):
    def _settings(self, root: Path) -> Settings:
        return Settings(
            config=WatchdogConfig(interval=0.05, timeout=0.5, alert_after=1.0, unhealthy_after=2.0),
            config_path=root / "var" / "config.yaml",
            host="127.0.0.1",
            port=7119,
            listen_port=7119,
        )

    def test_watchdog_applies_update_and_exits_with_self_restart_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            new_src = Path(tmp) / "new_src"
            _make_fake_repo(root, version="1.0.0")
            _make_fake_repo(new_src, version="2.0.0")
            bundle = build_code_bundle(new_src, output_path=Path(tmp) / "v2.zip")

            proc = _FakeProc(alive=True)
            spawns = [proc]

            def spawner():
                return spawns.pop(0)

            wd = Watchdog(
                "master",
                root,
                self._settings(root),
                spawner=spawner,
                probe=lambda: (True, ""),
                startup_probe=lambda: (False, "not running"),
                terminator=lambda p: p.terminate() if p else None,
            )

            with mock.patch.dict(os.environ, {"DAGR_RUN_TEE": "1"}):
                # Trigger update shortly after startup
                original_tick = wd._tick
                triggered = False

                def wrapped_tick():
                    nonlocal triggered
                    if not triggered:
                        triggered = True
                        request_update(
                            root,
                            "master",
                            archive=bundle["path"],
                            sha256=bundle["sha256"],
                            version="2.0.0",
                            pid=proc.pid,
                        )
                        proc._alive = False
                    original_tick()

                wd._tick = wrapped_tick
                code = wd.run()

            self.assertEqual(code, EXIT_SELF_RESTART)
            self.assertIn("2.0.0", (root / "dagrunner" / "__init__.py").read_text(encoding="utf-8"))
            pending = get_pending_update(root, "master")
            self.assertIsNotNone(pending)
            self.assertTrue(pending["applied"])
            self.assertTrue(Path(pending["backup"]).is_dir())

    def test_watchdog_rolls_back_when_updated_child_fails_health_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            new_src = Path(tmp) / "new_src"
            _make_fake_repo(root, version="1.0.0")
            _make_fake_repo(new_src, version="2.0.0")
            bundle = build_code_bundle(new_src, output_path=Path(tmp) / "v2.zip")
            backup_dir = root / "var" / "updates" / ".backup-master"
            apply_code_archive(bundle["path"], root, backup_dir=backup_dir)

            # Simulate state written by the previous watchdog right before self-restart
            from dagrunner.watchdog.state import update_state

            update_state(
                root,
                "master",
                pending_update={
                    "archive": bundle["path"],
                    "sha256": bundle["sha256"],
                    "version": "2.0.0",
                    "applied": True,
                    "backup": str(backup_dir),
                },
            )

            # First spawn (v2.0.0) crashes immediately; second spawn (rolled-back v1.0.0) succeeds
            failed_proc = _FakeProc(alive=False, exit_code=1)
            good_proc = _FakeProc(alive=True)
            spawns = [failed_proc, good_proc]
            probe_calls = 0

            def spawner():
                return spawns.pop(0)

            def probe():
                nonlocal probe_calls
                probe_calls += 1
                if probe_calls >= 2:
                    wd.shutdown()
                return (True, "")

            wd = Watchdog(
                "master",
                root,
                self._settings(root),
                spawner=spawner,
                probe=probe,
                startup_probe=lambda: (False, "not running"),
                terminator=lambda p: p.terminate() if p else None,
            )
            code = wd.run()
            self.assertEqual(code, EXIT_OK)
            # Code must have been rolled back to 1.0.0
            self.assertIn("1.0.0", (root / "dagrunner" / "__init__.py").read_text(encoding="utf-8"))
            self.assertIsNone(get_pending_update(root, "master"))

    def test_run_tee_loops_on_exit_code_6(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "count.txt"
            out_log = Path(tmp) / "out.log"
            err_log = Path(tmp) / "err.log"
            script = Path(tmp) / "child.py"
            script.write_text(
                "import os, pathlib, sys\n"
                f"p = pathlib.Path({str(marker)!r})\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                "assert os.environ.get('DAGR_RUN_TEE') == '1'\n"
                "sys.exit(6 if n == 1 else 0)\n",
                encoding="utf-8",
            )
            run_tee = Path(__file__).resolve().parents[1] / "run_tee.py"
            proc = subprocess.run(
                [sys.executable, str(run_tee), str(out_log), str(err_log), sys.executable, str(script)],
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            self.assertEqual(marker.read_text(encoding="utf-8").strip(), "2")


class OfflineArchiveAndSatelliteStageTests(unittest.TestCase):
    def test_satellite_updater_stage_bundle_queues_watchdog_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sat"
            new_src = Path(tmp) / "new_src"
            _make_fake_repo(root, version="1.0.0")
            _make_fake_repo(new_src, version="1.5.0")
            bundle = build_code_bundle(new_src, output_path=Path(tmp) / "bundle.zip")
            heartbeat(root, "satellite", watchdog_pid=os.getpid(), status="running")

            updater = SatelliteUpdater(root=root)
            reply = updater.stage_bundle(
                bundle["path"],
                expected_sha256=bundle["sha256"],
                version="1.5.0",
                require_watchdog=True,
            )
            self.assertTrue(reply["ok"])
            self.assertTrue(reply["updated"])
            pending = get_pending_update(root, "satellite")
            self.assertIsNotNone(pending)
            self.assertEqual(pending["version"], "1.5.0")
            self.assertFalse(pending["applied"])

    def test_update_service_upload_and_apply_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "master"
            new_src = Path(tmp) / "new_src"
            _make_fake_repo(root, version="1.0.0")
            _make_fake_repo(new_src, version="1.9.0")
            bundle = build_code_bundle(new_src, output_path=Path(tmp) / "v1.9.0.zip")
            heartbeat(root, "master", watchdog_pid=os.getpid(), status="running")

            class _FakeDB:
                def running_workflow_names(self):
                    return []

                def mark_orphaned_satellite_jobs(self):
                    return 0

                def list_satellite_jobs(self, limit=500):
                    return []

                def list_satellites(self):
                    return []

            class _FakeExec:
                def active_run_ids(self):
                    return []

            service = UpdateService(
                config={},
                database=_FakeDB(),
                executions=_FakeExec(),
                schedules=None,
                satellite_manager=None,
                root=root,
            )
            uploaded = service.stage_uploaded_archive("v1.9.0.zip", Path(bundle["path"]).read_bytes())
            self.assertEqual(uploaded["version"], "1.9.0")
            self.assertTrue(uploaded["is_newer"])

            applied = service.apply_archive(uploaded["archive_id"], include_master=True, satellites=[])
            self.assertTrue(applied["ok"])
            self.assertTrue(applied["restarting"])
            pending = get_pending_update(root, "master")
            self.assertIsNotNone(pending)
            self.assertEqual(pending["version"], "1.9.0")

    def test_forward_mismatch_satellite_is_updateable_and_receives_bundle(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "master"
            _make_fake_repo(root, version="0.2.0")

            sat_cfg = SimpleNamespace(
                alias="fwd-old",
                status="offline",
                url="https://192.168.1.50:7121",
                agent_version="0.1.0",
                branch_info="",
                last_seen="",
            )

            class _FakeDB:
                def running_workflow_names(self):
                    return []

                def mark_orphaned_satellite_jobs(self):
                    return 0

                def list_satellite_jobs(self, limit=500):
                    return []

                def list_satellites(self):
                    return [sat_cfg]

            class _FakeExec:
                def active_run_ids(self):
                    return []

            distributed = []

            class _FakeSatMgr:
                def set_update_bundle(self, bundle):
                    self.bundle = bundle

                def distribute_satellite_bundle(self, alias, bundle):
                    distributed.append((alias, bundle["version"]))
                    return {"ok": True, "state": "restarting", "message": "ok"}

            service = UpdateService(
                config={},
                database=_FakeDB(),
                executions=_FakeExec(),
                schedules=None,
                satellite_manager=_FakeSatMgr(),
                root=root,
            )
            status = service.status()
            sat_info = status["satellites"]["fwd-old"]
            self.assertFalse(sat_info["online"])
            self.assertTrue(sat_info["updateable"])
            self.assertTrue(sat_info["version_mismatch"])
            self.assertEqual(sat_info["state"], "ready")

            result = service.apply(
                include_master=False,
                satellites=["fwd-old"],
                require_watchdog=False,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(distributed, [("fwd-old", "0.2.0")])

    def test_code_hash_ignores_runtime_files_and_crlf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a"
            b = Path(tmp) / "b"
            _make_fake_repo(a, version="0.2.0")
            _make_fake_repo(b, version="0.2.0")
            # Different runtime config/db and CRLF line endings must produce the exact same hash
            (b / "var" / "config.yaml").write_text("secret: totally-different\n", encoding="utf-8")
            (b / "var" / "scheduler.db").write_bytes(b"different-db-bytes")
            (b / "dagrunner" / "core.py").write_bytes(b"VALUE = '0.2.0'\r\n")
            self.assertEqual(compute_code_hash(a), compute_code_hash(b))

            # Modifying a managed code file changes the hash immediately (even with same __version__)
            (b / "dagrunner" / "core.py").write_text("VALUE = 'patched'\n", encoding="utf-8")
            self.assertNotEqual(compute_code_hash(a), compute_code_hash(b))

    def test_check_satellites_detects_same_version_code_hash_mismatch(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "master"
            _make_fake_repo(root, version="0.2.0")
            master_hash = compute_code_hash(root)

            sat_same = SimpleNamespace(
                alias="sat-same",
                status="online",
                url="",
                agent_version="0.2.0",
                branch_info="",
                last_seen="",
                last_error="",
            )
            sat_diff = SimpleNamespace(
                alias="sat-diff",
                status="online",
                url="",
                agent_version="0.2.0",
                branch_info="",
                last_seen="",
                last_error="",
            )

            class _FakeDB:
                def list_satellites(self):
                    return [sat_same, sat_diff]

            class _FakeSatMgr:
                def check_satellite_code_hash(self, alias):
                    if alias == "sat-same":
                        return {"ok": True, "code_hash": master_hash, "version": "0.2.0", "live": True}
                    return {"ok": True, "code_hash": "deadbeef" * 8, "version": "0.2.0", "live": True}

            service = UpdateService(
                config={},
                database=_FakeDB(),
                executions=None,
                schedules=None,
                satellite_manager=_FakeSatMgr(),
                root=root,
            )
            checked = service.check_satellites()
            self.assertEqual(checked["master_code_hash"], master_hash)
            self.assertEqual(checked["mismatch_count"], 1)
            self.assertTrue(checked["satellites"]["sat-same"]["hash_matched"])
            self.assertEqual(checked["satellites"]["sat-same"]["state"], "up_to_date")
            self.assertFalse(checked["satellites"]["sat-diff"]["hash_matched"])
            self.assertEqual(checked["satellites"]["sat-diff"]["state"], "ready")


if __name__ == "__main__":
    unittest.main()
