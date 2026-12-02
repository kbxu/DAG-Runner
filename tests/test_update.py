from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dagrunner.database import StateDatabase  # noqa: E402
from dagrunner.package import UpdateError, git_branch_status  # noqa: E402
from dagrunner.satellite.protocol import SatelliteConfig  # noqa: E402
from dagrunner.satellite.update import SatelliteUpdater  # noqa: E402
from dagrunner.server.update import UpdateService  # noqa: E402
from dagrunner.watchdog import state as watchdog_state  # noqa: E402


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _commit(path: Path, name: str, text: str) -> str:
    (path / name).write_text(text, encoding="utf-8")
    _git(path, "add", "-A")
    _git(
        path,
        "-c",
        "user.email=test@example.com",
        "-c",
        "user.name=Test",
        "commit",
        "-m",
        f"commit {name}",
    )
    result = _git(path, "rev-parse", "HEAD")
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


class _FakeExecutions:
    def __init__(self, active: list[str] | None = None):
        self._active = list(active or [])

    def active_run_ids(self) -> list[str]:
        return list(self._active)


class _FakeSchedules:
    pass


class _FakeSatelliteManager:
    def __init__(self, reply: dict | None = None):
        self.calls: list[dict] = []
        self.reply = reply or {"ok": True, "state": "restarting", "updated": True, "message": "ok"}

    def sync_satellite_branch(
        self, alias: str, *, remote: str = "origin", branch: str = "main", expected_sha: str = ""
    ) -> dict:
        self.calls.append(
            {"alias": alias, "remote": remote, "branch": branch, "expected_sha": expected_sha}
        )
        return dict(self.reply)


class UpdateServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.remote = self.base / "remote.git"
        self.seed = self.base / "seed"
        self.root = self.base / "master"
        self._init_repos()
        self.db = StateDatabase(self.root / "var" / "scheduler.db")

    def _init_repos(self) -> None:
        self.remote.mkdir()
        _git(self.remote, "init", "--bare", "-b", "main")
        self.seed.mkdir()
        _git(self.seed, "init", "-b", "main")
        _git(self.seed, "remote", "add", "origin", str(self.remote))
        _commit(self.seed, "app.py", "v1\n")
        _git(self.seed, "push", "-u", "origin", "main")
        res = _git(self.base, "clone", str(self.remote), str(self.root))
        self.assertEqual(res.returncode, 0, res.stderr)

    def _service(self, *, executions=None, satellite_manager=None, root=None) -> UpdateService:
        return UpdateService(
            config={"enabled": True, "branch": {"remote": "origin", "name": "main"}},
            database=self.db,
            executions=executions or _FakeExecutions(),
            schedules=_FakeSchedules(),
            satellite_manager=satellite_manager,
            root=root or self.root,
        )

    def _mark_watchdog_alive(self, root: Path, role: str) -> None:
        watchdog_state.heartbeat(root, role, watchdog_pid=os.getpid(), status="running")

    def test_release_mode_without_git_refuses_update(self) -> None:
        plain = self.base / "release-install"
        plain.mkdir()
        svc = self._service(root=plain)
        checked = svc.check()
        self.assertFalse(checked["branch"]["available"])
        self.assertEqual(checked["branch"]["reason"], "not_git")
        with self.assertRaises(UpdateError) as ctx:
            svc.apply()
        self.assertIn("不是 git 仓库", str(ctx.exception))

    def test_dirty_tracked_file_refuses_pull(self) -> None:
        _commit(self.seed, "app.py", "v2\n")
        _git(self.seed, "push", "origin", "main")
        (self.root / "app.py").write_text("local edit\n", encoding="utf-8")
        self._mark_watchdog_alive(self.root, "master")
        svc = self._service()
        with self.assertRaises(UpdateError) as ctx:
            svc.apply()
        self.assertIn("未提交改动", str(ctx.exception))
        # Working tree untouched
        self.assertEqual((self.root / "app.py").read_text(encoding="utf-8"), "local edit\n")

    def test_requires_live_watchdog(self) -> None:
        _commit(self.seed, "app.py", "v2\n")
        _git(self.seed, "push", "origin", "main")
        svc = self._service()
        with self.assertRaises(UpdateError) as ctx:
            svc.apply()
        self.assertIn("看门狗", str(ctx.exception))

    def test_preflight_blocks_when_tasks_running(self) -> None:
        _commit(self.seed, "app.py", "v2\n")
        _git(self.seed, "push", "origin", "main")
        self._mark_watchdog_alive(self.root, "master")
        svc = self._service(executions=_FakeExecutions(active=["run_1"]))
        with self.assertRaises(UpdateError) as ctx:
            svc.apply()
        self.assertIn("run_1", str(ctx.exception))

    def test_apply_pulls_syncs_online_satellites_and_requests_restart(self) -> None:
        new_sha = _commit(self.seed, "app.py", "v2\n")
        _git(self.seed, "push", "origin", "main")
        self._mark_watchdog_alive(self.root, "master")

        self.db.upsert_satellite(
            SatelliteConfig(alias="sat-online", status="online", agent_version="0.1.0")
        )
        self.db.set_satellite_status("sat-online", "online", agent_version="0.1.0")
        self.db.upsert_satellite(
            SatelliteConfig(alias="sat-offline", status="offline", agent_version="0.1.0")
        )
        sat_mgr = _FakeSatelliteManager()
        svc = self._service(satellite_manager=sat_mgr)

        result = svc.apply(expected_sha=new_sha)
        self.assertTrue(result["ok"])
        self.assertTrue(result["restarting"])
        self.assertEqual(result["sha"], new_sha)
        self.assertEqual((self.root / "app.py").read_text(encoding="utf-8"), "v2\n")
        self.assertEqual(
            watchdog_state.get_intent(self.root, "master"),
            watchdog_state.INTENT_RESTART,
        )
        # Only online satellite was triggered; offline was skipped
        self.assertEqual(len(sat_mgr.calls), 1)
        self.assertEqual(sat_mgr.calls[0]["alias"], "sat-online")
        self.assertEqual(result["satellites"]["sat-online"]["state"], "restarting")
        self.assertEqual(result["satellites"]["sat-offline"]["state"], "skipped")

        # On next startup, recover() transitions restarting -> done and clears restart notice
        svc2 = self._service()
        svc2.recover()
        self.assertEqual(svc2.status()["state"], "done")
        self.assertEqual(svc2.status()["message"], "")

    def test_satellite_updater_sync_branch(self) -> None:
        sat_root = self.base / "sat"
        res = _git(self.base, "clone", str(self.remote), str(sat_root))
        self.assertEqual(res.returncode, 0, res.stderr)
        _commit(self.seed, "app.py", "v3\n")
        _git(self.seed, "push", "origin", "main")
        self._mark_watchdog_alive(sat_root, "satellite")

        updater = SatelliteUpdater(root=sat_root)
        reply = updater.sync_branch()
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["updated"])
        self.assertEqual(reply["state"], "restarting")
        self.assertEqual((sat_root / "app.py").read_text(encoding="utf-8"), "v3\n")
        self.assertEqual(
            watchdog_state.get_intent(sat_root, "satellite"),
            watchdog_state.INTENT_RESTART,
        )
        # Already up to date on second run
        reply2 = updater.sync_branch()
        self.assertTrue(reply2["ok"])
        self.assertFalse(reply2["updated"])
        self.assertEqual(reply2["state"], "up_to_date")

    def test_selective_master_only_and_satellite_only_updates(self) -> None:
        self.db.upsert_satellite(
            SatelliteConfig(alias="sat-1", status="online", agent_version="0.1.0")
        )
        self.db.set_satellite_status("sat-1", "online", agent_version="0.1.0")
        self.db.upsert_satellite(
            SatelliteConfig(alias="sat-2", status="online", agent_version="0.1.0")
        )
        self.db.set_satellite_status("sat-2", "online", agent_version="0.1.0")

        # 1. Satellite-only update: works even when master has no watchdog and no commits behind
        sat_mgr = _FakeSatelliteManager()
        svc = self._service(satellite_manager=sat_mgr)
        res = svc.apply(include_master=False, satellites=["sat-1"])
        self.assertTrue(res["ok"])
        self.assertFalse(res["restarting"])
        self.assertEqual([c["alias"] for c in sat_mgr.calls], ["sat-1"])
        self.assertEqual(res["satellites"]["sat-1"]["state"], "restarting")
        self.assertEqual(res["satellites"]["sat-2"]["state"], "skipped")

        # 2. Master-only update (satellites=[]): does not trigger any satellite
        new_sha = _commit(self.seed, "app.py", "v4\n")
        _git(self.seed, "push", "origin", "main")
        self._mark_watchdog_alive(self.root, "master")
        sat_mgr2 = _FakeSatelliteManager()
        svc2 = self._service(satellite_manager=sat_mgr2)
        res2 = svc2.apply(expected_sha=new_sha, include_master=True, satellites=[])
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["restarting"])
        self.assertEqual(sat_mgr2.calls, [])
        self.assertEqual(res2["satellites"]["sat-1"]["state"], "skipped")

    def test_satellite_restarting_clears_after_reconnect_with_new_sha(self) -> None:
        old_sha = "1" * 40
        new_sha = "2" * 40
        self.db.upsert_satellite(
            SatelliteConfig(alias="sat-win", status="online", agent_version="0.1.0")
        )
        self.db.set_satellite_status(
            "sat-win",
            "online",
            agent_version="0.1.0",
            branch_info=json.dumps({"available": True, "local_sha": old_sha}),
        )

        class _ShaSatelliteManager(_FakeSatelliteManager):
            def sync_satellite_branch(self, alias, *, remote="origin", branch="main", expected_sha=""):
                self.calls.append({"alias": alias, "remote": remote, "branch": branch, "expected_sha": expected_sha})
                return {
                    "ok": True,
                    "state": "restarting",
                    "updated": True,
                    "new_sha": new_sha,
                    "message": f"已更新到 {new_sha[:8]}，正在重启",
                }

        svc = self._service(satellite_manager=_ShaSatelliteManager())
        res = svc.apply(include_master=False, satellites=["sat-win"])
        self.assertEqual(res["satellites"]["sat-win"]["state"], "restarting")
        # Before reconnect with new_sha, status stays restarting
        self.assertEqual(svc.status()["satellites"]["sat-win"]["state"], "restarting")

        # Satellite finishes restart and re-registers with new_sha
        self.db.set_satellite_status(
            "sat-win",
            "online",
            agent_version="0.1.0",
            branch_info=json.dumps({"available": True, "local_sha": new_sha}),
        )
        status_after = svc.status()
        self.assertEqual(status_after["satellites"]["sat-win"]["state"], "done")
        self.assertIn(new_sha[:8], status_after["satellites"]["sat-win"]["message"])
        # Persisted in state.json so a fresh UpdateService also sees done
        svc_reloaded = self._service()
        self.assertEqual(svc_reloaded.status()["satellites"]["sat-win"]["state"], "done")


if __name__ == "__main__":
    unittest.main()
