"""Git-clone online update coordinator for master and connected satellites.

Online updates are only supported for ``git clone`` deployments supervised by
the watchdog (``var/start.sh`` / ``var/start.bat``). Release archive installs
without ``.git`` refuse online updates.

Flow:
1. Check local worktree cleanliness (tracked files) and remote branch status.
2. If clean and behind (with no local unpushed commits), pull fast-forward in place.
3. Trigger the same pull + restart on online satellites (offline satellites
   auto-trigger an update when they reconnect and hit a version mismatch).
4. Mark ``intent=restart`` for the watchdog and exit so the watchdog relaunches
   the service cleanly from the repository root.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from .. import __version__
from ..install import read_state, repo_root, updates_dir, write_state
from ..version import is_newer
from ..package import (
    UpdateError,
    build_code_bundle,
    compute_code_hash,
    git_branch_capability,
    git_branch_status,
    git_branch_sync,
    git_remote_commits_url,
    inspect_update_archive,
)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class UpdateService:
    """Coordinates git-pull updates on the master and online satellites."""

    def __init__(
        self,
        *,
        config: dict,
        database,
        executions,
        schedules,
        satellite_manager=None,
        root: Path | None = None,
        verify_host: str = "",
        verify_port: int = 0,
    ):
        self.config = config or {}
        self.database = database
        self.executions = executions
        self.schedules = schedules
        self.satellite_manager = satellite_manager
        self.root = Path(root or repo_root())
        self.verify_host = verify_host or "127.0.0.1"
        self.verify_port = int(verify_port or 0)
        self._lock = threading.RLock()
        self._last_remote_sha = ""
        self._master_code_hash = ""
        self._checked_satellite_hashes: dict[str, dict] = {}
        self._uploaded_archives: dict[str, dict] = {}
        self._state = read_state(self.root)
        if not isinstance(self._state, dict):
            self._state = {}
        self._state.setdefault("state", "idle")

    # -- state -------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self._state.get("state") in ("updating", "restarting")

    def _save(self) -> None:
        write_state(self._state, self.root)

    def _branch_config(self) -> tuple[str, str]:
        section = self.config.get("branch") or {}
        if not isinstance(section, dict):
            section = {}
        remote = str(section.get("remote", "origin")).strip() or "origin"
        name = str(section.get("name", "main")).strip() or "main"
        return remote, name

    def _is_version_mismatch_updateable(self, config) -> bool:
        """Whether a satellite is offline solely due to version mismatch and can receive a manual update."""
        if config.status == "online":
            return False
        agent_ver = str(getattr(config, "agent_version", "") or "").strip()
        if not agent_ver or agent_ver == __version__:
            return False
        url = str(getattr(config, "url", "") or "").strip()
        last_err = str(getattr(config, "last_error", "") or "")
        return bool(url or "版本不一致" in last_err)

    def _live_satellites(self, remote_sha: str = "") -> dict[str, dict]:
        effective_remote = str(remote_sha or self._last_remote_sha or "").strip()
        if not self._master_code_hash:
            try:
                self._master_code_hash = compute_code_hash(self.root)
            except Exception:  # noqa: BLE001
                pass
        master_hash = self._master_code_hash
        saved_sats = self._state.get("satellites") or {}
        satellites: dict[str, dict] = {
            alias: dict(info)
            for alias, info in saved_sats.items()
            if isinstance(info, dict)
        }
        state_dirty = False
        for config in self.database.list_satellites():
            prev = dict(satellites.get(config.alias) or {})
            is_online = config.status == "online"
            mismatch_updateable = self._is_version_mismatch_updateable(config)
            try:
                branch_meta = json.loads(config.branch_info) if config.branch_info else {}
            except (TypeError, ValueError):
                branch_meta = {}
            if not isinstance(branch_meta, dict):
                branch_meta = {}
            reported_sha = str(branch_meta.get("local_sha") or "").strip()
            target_sha = str(prev.get("sha") or "").strip()
            sat_sha = reported_sha or target_sha
            reported_code_hash = str(branch_meta.get("code_hash") or "").strip()
            checked = self._checked_satellite_hashes.get(config.alias)
            # If the satellite re-registered with a fresh code_hash different from
            # the cached check result, update the cache immediately so the UI does
            # not stay stuck on a stale "mismatch" badge after restart.
            if reported_code_hash and (
                checked is None or str(checked.get("code_hash") or "") != reported_code_hash
            ):
                if master_hash:
                    checked = {
                        "code_hash": reported_code_hash,
                        "version": config.agent_version or "",
                        "matched": reported_code_hash == master_hash,
                        "error": "",
                        "checked_at": _now(),
                    }
                    self._checked_satellite_hashes[config.alias] = checked
            sat_code_hash = str(
                reported_code_hash
                or (checked or {}).get("code_hash")
                or ""
            ).strip()
            # 卫星完成重启并带着目标提交/新哈希重新注册上线后，结束「重启中」状态并持久化。
            if is_online and prev.get("state") in ("updating", "restarting"):
                sha_matched = bool(reported_sha and target_sha and reported_sha == target_sha)
                hash_matched = bool(sat_code_hash and master_hash and sat_code_hash == master_hash)
                reconnected_after = bool(
                    not target_sha
                    and not (reported_code_hash and master_hash)
                    and config.last_seen
                    and prev.get("updated")
                    and str(config.last_seen) > str(prev.get("updated"))
                )
                if sha_matched or hash_matched or reconnected_after:
                    prev["state"] = "done"
                    prev["message"] = (
                        f"代码已同步 ({sat_code_hash[:8]})"
                        if hash_matched
                        else (
                            f"已更新到 {reported_sha[:8]}"
                            if reported_sha
                            else "已完成重启"
                        )
                    )
                    prev["updated"] = _now()
                    if isinstance(self._state.get("satellites"), dict) and config.alias in self._state["satellites"]:
                        self._state["satellites"][config.alias] = {
                            **self._state["satellites"][config.alias],
                            "state": prev["state"],
                            "message": prev["message"],
                            "updated": prev["updated"],
                            **({"sha": reported_sha} if reported_sha else {}),
                        }
                        state_dirty = True
            # 卫星重新上线后，清掉上次更新时因离线留下的「已跳过」历史提示。
            if is_online and prev.get("state") == "skipped" and not prev.get("online"):
                prev["state"] = ""
                prev["message"] = ""

            # 若用户手动执行了「检查卫星一致性」，以白名单代码哈希对比结果为准。
            if checked is not None and prev.get("state") not in ("updating", "restarting"):
                if checked.get("error"):
                    prev["state"] = "failed"
                    prev["message"] = f"一致性检查失败：{checked['error']}"
                elif checked.get("matched") is True:
                    prev["state"] = "up_to_date"
                    prev["message"] = (
                        f"白名单代码一致 ({sat_code_hash[:8]})"
                        if sat_code_hash
                        else f"版本一致 (v{config.agent_version or __version__})"
                    )
                elif checked.get("matched") is False:
                    prev["state"] = "ready"
                    if sat_code_hash and master_hash:
                        prev["message"] = (
                            f"代码哈希不一致（卫星 {sat_code_hash[:8]} ≠ 主控 {master_hash[:8]}），需确认覆盖更新"
                        )
                    else:
                        prev["message"] = (
                            f"版本不一致（卫星 v{config.agent_version or '未知'} ≠ 主控 v{__version__}），需确认覆盖更新"
                        )
            elif (
                is_online
                and effective_remote
                and prev.get("state") not in ("updating", "restarting")
            ):
                if sat_sha and sat_sha == effective_remote:
                    prev["state"] = "up_to_date"
                    prev["message"] = f"本地已是最新 ({sat_sha[:8]})"
                else:
                    prev["state"] = "ready"
                    prev["message"] = (
                        f"当前 {sat_sha[:8]}，远端 {effective_remote[:8]}，可更新"
                        if sat_sha
                        else f"可由主控打包分发同步至最新 ({effective_remote[:8]})"
                    )
            elif (
                is_online
                and not effective_remote
                and prev.get("state") not in ("updating", "restarting", "done")
                and config.agent_version
                and config.agent_version != __version__
            ):
                prev["state"] = "ready"
                prev["message"] = f"当前 v{config.agent_version}，主控 v{__version__}，可同步更新"
            elif (
                mismatch_updateable
                and prev.get("state") not in ("updating", "restarting")
            ):
                prev["state"] = "ready"
                prev["message"] = f"版本不一致 (v{config.agent_version} ≠ v{__version__})，等待人工确认更新"
            prev["online"] = is_online
            prev["updateable"] = is_online or mismatch_updateable
            prev["version_mismatch"] = mismatch_updateable
            prev["code_hash"] = sat_code_hash
            prev["hash_checked"] = checked is not None
            prev["hash_matched"] = checked.get("matched") if checked is not None else None
            if config.agent_version:
                prev["current_version"] = config.agent_version
            else:
                prev.setdefault("current_version", "")
            if sat_sha:
                prev["sha"] = sat_sha
            if branch_meta:
                prev["branch"] = branch_meta
            satellites[config.alias] = prev
        if state_dirty:
            self._save()
        return satellites

    def status(self) -> dict:
        with self._lock:
            remote, name = self._branch_config()
            from ..watchdog.state import is_active

            try:
                wd_active = is_active(self.root, "master")
            except Exception:  # noqa: BLE001
                wd_active = False
            satellites = self._live_satellites()
            cap = git_branch_capability(self.root)
            return {
                "enabled": bool(self.config.get("enabled", True)),
                "active": self.active,
                "state": self._state.get("state", "idle"),
                "current_version": __version__,
                "master_code_hash": self._master_code_hash or compute_code_hash(self.root),
                "message": self._state.get("message", ""),
                "started": self._state.get("started", ""),
                "updated": self._state.get("updated", ""),
                "satellites": satellites,
                "watchdog_active": wd_active,
                "branch": {
                    "configured": {"remote": remote, "name": name},
                    "available": bool(cap.get("available")),
                    "local_sha": str(cap.get("local_sha") or ""),
                    "commits_url": git_remote_commits_url(self.root, remote=remote, name=name),
                },
            }

    def recover(self) -> None:
        """Mark a pending restart as done once the new process boots up."""
        if self._state.get("state") in ("updating", "restarting"):
            self._state["state"] = "done"
            self._state["message"] = ""
            self._state["updated"] = _now()
            self._save()
        elif self._state.get("state") == "done" and self._state.get("message"):
            self._state["message"] = ""
            self._save()

    # -- check -------------------------------------------------------------

    def branch_status(self) -> dict:
        remote, name = self._branch_config()
        info = git_branch_status(self.root, remote=remote, name=name)
        info["configured"] = {"remote": remote, "name": name}
        return info

    def check(self, expected_sha: str = "", source_name: str = "") -> dict:
        del source_name  # Only git branch mode is supported.
        with self._lock:
            info = self.branch_status()
            remote_sha = str(info.get("remote_sha") or "")
            if remote_sha:
                self._last_remote_sha = remote_sha
            target = str(expected_sha or "").strip()
            if target and info.get("available") and target != remote_sha:
                raise UpdateError("远端分支已变化，请重新检查更新")
            return {
                "source": "branch",
                "current": __version__,
                "latest": remote_sha,
                "target": target,
                "branch": info,
                "satellites": self._live_satellites(remote_sha),
            }

    def check_satellites(self) -> dict:
        """Compute master's allowlist code hash and compare it against each satellite."""
        with self._lock:
            master_hash = compute_code_hash(self.root)
            self._master_code_hash = master_hash
            checked_map: dict[str, dict] = {}
            for config in self.database.list_satellites():
                is_online = config.status == "online"
                mismatch_updateable = self._is_version_mismatch_updateable(config)
                if not is_online and not mismatch_updateable:
                    continue
                if self.satellite_manager is not None and hasattr(
                    self.satellite_manager, "check_satellite_code_hash"
                ):
                    try:
                        reply = self.satellite_manager.check_satellite_code_hash(config.alias)
                        sat_hash = str(reply.get("code_hash") or "").strip()
                        sat_ver = str(reply.get("version") or config.agent_version or "").strip()
                        if sat_hash and master_hash:
                            matched: bool | None = sat_hash == master_hash
                        elif sat_ver:
                            matched = sat_ver == __version__
                        else:
                            matched = None
                        checked_map[config.alias] = {
                            "code_hash": sat_hash,
                            "version": sat_ver,
                            "matched": matched,
                            "live": bool(reply.get("live", False)),
                            "error": "",
                        }
                    except Exception as exc:  # noqa: BLE001
                        checked_map[config.alias] = {
                            "code_hash": "",
                            "version": str(config.agent_version or ""),
                            "matched": None,
                            "live": False,
                            "error": str(exc)[:200],
                        }
                else:
                    try:
                        meta = json.loads(config.branch_info) if config.branch_info else {}
                    except (TypeError, ValueError):
                        meta = {}
                    sat_hash = str((meta if isinstance(meta, dict) else {}).get("code_hash") or "").strip()
                    sat_ver = str(config.agent_version or "").strip()
                    if sat_hash and master_hash:
                        matched = sat_hash == master_hash
                    elif sat_ver:
                        matched = sat_ver == __version__
                    else:
                        matched = None
                    checked_map[config.alias] = {
                        "code_hash": sat_hash,
                        "version": sat_ver,
                        "matched": matched,
                        "live": False,
                        "error": "",
                    }
            self._checked_satellite_hashes = checked_map
            satellites = self._live_satellites()
            mismatch_count = sum(
                1 for info in satellites.values() if info.get("hash_matched") is False
            )
            return {
                "ok": True,
                "master_code_hash": master_hash,
                "master_version": __version__,
                "mismatch_count": mismatch_count,
                "satellites": satellites,
            }

    # -- preflight ---------------------------------------------------------

    def _preflight(self) -> None:
        active_runs = sorted(self.executions.active_run_ids())
        if active_runs:
            raise UpdateError(f"有运行中的任务，无法更新：{', '.join(active_runs)}")
        running = sorted(self.database.running_workflow_names())
        if running:
            raise UpdateError(f"有未完成的运行记录，无法更新：{', '.join(running)}")
        self.database.mark_orphaned_satellite_jobs()
        busy = [
            str(job["job_id"])
            for job in self.database.list_satellite_jobs(limit=500)
            if job["status"] in ("pending", "running")
        ]
        if busy:
            raise UpdateError(f"有卫星任务尚未结束，无法更新：{', '.join(busy[:5])}")

    # -- apply -------------------------------------------------------------

    def apply(
        self,
        expected_sha: str = "",
        *,
        include_master: bool = True,
        satellites: list[str] | None = None,
        require_watchdog: bool = True,
    ) -> dict:
        """Verify cleanliness, pull fast-forward, trigger selected targets, and restart if needed.

        ``include_master`` controls whether the master server itself pulls and restarts.
        ``satellites`` is a list of satellite aliases to update, ``[]`` for none,
        or ``None`` to update all currently online satellites.
        """
        with self._lock:
            if self.active:
                raise UpdateError(f"已有更新正在进行（{self._state.get('state')}）")
            selected_sats: set[str] | None = (
                {str(alias).strip() for alias in satellites if str(alias).strip()}
                if satellites is not None
                else None
            )
            if not include_master and selected_sats is not None and not selected_sats:
                raise UpdateError("请至少选择一个更新目标（主控或卫星节点）")

            remote, name = self._branch_config()
            old_sha = ""
            new_sha = ""
            behind = 0
            latest_subject = ""

            if include_master:
                info = self.branch_status()
                if not info.get("available"):
                    if info.get("reason") == "not_git":
                        raise UpdateError("当前目录不是 git 仓库，不支持在线更新（发布包安装请手动替换代码）")
                    raise UpdateError(f"分支更新不可用：{info.get('reason') or '未知原因'}")
                if info.get("dirty"):
                    raise UpdateError("工作区有未提交改动，不执行更新")
                if int(info.get("ahead") or 0) > 0:
                    raise UpdateError("本地有未推送提交，无法直接快进；请先处理本地提交")
                if int(info.get("behind") or 0) == 0:
                    raise UpdateError("本地已是最新，无需更新")
                target_sha = str(info.get("remote_sha") or "")
                if expected_sha and expected_sha != target_sha:
                    raise UpdateError("远端分支已变化，请重新检查更新")

                if require_watchdog:
                    from ..watchdog.state import is_active

                    if not is_active(self.root, "master"):
                        raise UpdateError("主控在线更新需要看门狗在线，请先通过 start.sh / start.bat 启动")

                self._preflight()

                # 1. Pull master code first; if pull fails, the service stays up untouched.
                sync = git_branch_sync(
                    self.root,
                    remote=remote,
                    name=name,
                    expected_sha=target_sha,
                )
                old_sha = str(sync.get("old_sha") or "")
                new_sha = str(sync.get("new_sha") or target_sha)
                behind = int(info.get("behind") or 0)
                latest_subject = str(info.get("latest_subject") or "")
            else:
                # Satellite-only update: only block if target satellites have busy jobs.
                self.database.mark_orphaned_satellite_jobs()
                busy = [
                    str(job["job_id"])
                    for job in self.database.list_satellite_jobs(limit=500)
                    if job["status"] in ("pending", "running")
                    and (selected_sats is None or job.get("satellite_alias") in selected_sats)
                ]
                if busy:
                    raise UpdateError(f"所选卫星有任务尚未结束，无法更新：{', '.join(busy[:5])}")

            # 2. Build a clean code bundle from master (when available) and distribute
            #    to selected online satellites.
            bundle: dict | None = None
            if (
                self.satellite_manager is not None
                and hasattr(self.satellite_manager, "distribute_satellite_bundle")
                and (self.root / "dagrunner" / "__init__.py").is_file()
            ):
                bundle = build_code_bundle(self.root)
                if hasattr(self.satellite_manager, "set_update_bundle"):
                    self.satellite_manager.set_update_bundle(bundle)

            sat_results = self._update_satellites(
                remote=remote,
                branch=name,
                expected_sha=new_sha if include_master else "",
                selected=selected_sats,
                bundle=bundle,
            )

            if not include_master:
                attempted = [
                    alias
                    for alias, item in sat_results.items()
                    if item.get("state") != "skipped"
                ]
                if not attempted:
                    raise UpdateError("没有可更新的在线卫星节点")
                self._state = {
                    "state": "done",
                    "started": _now(),
                    "updated": _now(),
                    "message": f"已触发卫星更新：{', '.join(attempted)}",
                    "satellites": sat_results,
                }
                self._save()
                return {
                    "ok": True,
                    "restarting": False,
                    "satellites": sat_results,
                }

            # 3. Ask the watchdog to reload itself and restart master immediately after exit.
            if require_watchdog:
                from ..watchdog.state import request_restart

                request_restart(self.root, "master", pid=os.getpid(), self_restart=True)

            self._state = {
                "state": "restarting",
                "started": _now(),
                "updated": _now(),
                "old_sha": old_sha,
                "new_sha": new_sha,
                "message": f"已拉取 {remote}/{name} ({new_sha[:8]})，正在重启",
                "satellites": sat_results,
            }
            self._save()
            return {
                "ok": True,
                "restarting": True,
                "old_sha": old_sha,
                "sha": new_sha,
                "behind": behind,
                "latest_subject": latest_subject,
                "satellites": sat_results,
            }

    # -- offline archive upload & apply ------------------------------------

    def stage_uploaded_archive(self, filename: str, data: bytes) -> dict:
        """Persist and validate an uploaded .zip / .tar.gz update archive."""
        if not data:
            raise UpdateError("上传的文件为空")
        lower = str(filename or "").lower()
        if lower.endswith(".tar.gz"):
            ext = ".tar.gz"
        elif lower.endswith(".tgz"):
            ext = ".tgz"
        elif lower.endswith(".zip"):
            ext = ".zip"
        else:
            raise UpdateError("仅支持 .zip / .tar.gz / .tgz 格式的更新包")

        archive_id = uuid.uuid4().hex[:12]
        dest_dir = updates_dir(self.root) / "uploads"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"upload_{archive_id}{ext}"
        dest.write_bytes(data)
        try:
            info = inspect_update_archive(dest, current_root=self.root)
        except Exception:
            try:
                dest.unlink()
            except OSError:
                pass
            raise

        with self._lock:
            self._uploaded_archives[archive_id] = {
                "archive_id": archive_id,
                "filename": Path(str(filename)).name,
                "path": str(dest),
                **info,
            }
            # Keep at most 5 staged uploads on disk.
            if len(self._uploaded_archives) > 5:
                oldest = next(iter(self._uploaded_archives))
                old_entry = self._uploaded_archives.pop(oldest, None)
                if old_entry and old_entry.get("path"):
                    try:
                        Path(old_entry["path"]).unlink()
                    except OSError:
                        pass
            return {
                "archive_id": archive_id,
                "filename": Path(str(filename)).name,
                **info,
            }

    def apply_archive(
        self,
        archive_id: str,
        *,
        include_master: bool = True,
        satellites: list[str] | None = None,
        force_downgrade: bool = False,
        require_watchdog: bool = True,
    ) -> dict:
        """Apply an uploaded archive to master (via watchdog) and/or distribute to satellites."""
        with self._lock:
            if self.active:
                raise UpdateError(f"已有更新正在进行（{self._state.get('state')}）")
            entry = self._uploaded_archives.get(str(archive_id or "").strip())
            if not entry:
                raise UpdateError("找不到已上传的更新包，请重新上传")
            archive_path = Path(str(entry["path"]))
            if not archive_path.is_file():
                raise UpdateError("上传的更新包已失效，请重新上传")

            selected_sats: set[str] | None = (
                {str(alias).strip() for alias in satellites if str(alias).strip()}
                if satellites is not None
                else None
            )
            if not include_master and selected_sats is not None and not selected_sats:
                raise UpdateError("请至少选择一个更新目标（主控或卫星节点）")

            info = inspect_update_archive(archive_path, current_root=self.root)
            if include_master and info.get("is_older") and not force_downgrade:
                raise UpdateError(
                    f"更新包版本 v{info['version']} 低于当前版本 v{info['current_version']}，"
                    "如需降级请勾选「允许降级」"
                )

            if include_master:
                if require_watchdog:
                    from ..watchdog.state import is_active

                    if not is_active(self.root, "master"):
                        raise UpdateError("主控在线更新需要看门狗在线，请先通过 start.sh / start.bat 启动")
                self._preflight()
            else:
                self.database.mark_orphaned_satellite_jobs()
                busy = [
                    str(job["job_id"])
                    for job in self.database.list_satellite_jobs(limit=500)
                    if job["status"] in ("pending", "running")
                    and (selected_sats is None or job.get("satellite_alias") in selected_sats)
                ]
                if busy:
                    raise UpdateError(f"所选卫星有任务尚未结束，无法更新：{', '.join(busy[:5])}")

            bundle = {
                "path": str(archive_path),
                "version": str(info.get("version") or ""),
                "git_sha": str(info.get("git_sha") or ""),
                "sha256": str(info.get("sha256") or ""),
                "size": int(info.get("size") or 0),
            }
            if self.satellite_manager is not None and hasattr(self.satellite_manager, "set_update_bundle"):
                self.satellite_manager.set_update_bundle(bundle)

            sat_results = self._update_satellites(
                remote="origin",
                branch="main",
                expected_sha=bundle["git_sha"],
                selected=selected_sats,
                bundle=bundle,
            )

            if not include_master:
                attempted = [
                    alias
                    for alias, item in sat_results.items()
                    if item.get("state") != "skipped"
                ]
                if not attempted:
                    raise UpdateError("没有可更新的在线卫星节点")
                self._state = {
                    "state": "done",
                    "source": "archive",
                    "started": _now(),
                    "updated": _now(),
                    "message": f"已向卫星分发更新包 v{bundle['version']}：{', '.join(attempted)}",
                    "satellites": sat_results,
                }
                self._save()
                return {
                    "ok": True,
                    "restarting": False,
                    "version": bundle["version"],
                    "satellites": sat_results,
                }

            if require_watchdog:
                from ..watchdog.state import request_update

                request_update(
                    self.root,
                    "master",
                    archive=archive_path,
                    sha256=bundle["sha256"],
                    version=bundle["version"],
                    git_sha=bundle["git_sha"],
                    pid=os.getpid(),
                )

            self._state = {
                "state": "restarting",
                "source": "archive",
                "started": _now(),
                "updated": _now(),
                "target_version": bundle["version"],
                "new_sha": bundle["git_sha"],
                "message": f"已准备离线更新包 v{bundle['version']}，正在由看门狗覆盖并重启",
                "satellites": sat_results,
            }
            self._save()
            return {
                "ok": True,
                "restarting": True,
                "version": bundle["version"],
                "sha": bundle["git_sha"],
                "satellites": sat_results,
            }

    def _update_satellites(
        self,
        *,
        remote: str,
        branch: str,
        expected_sha: str,
        selected: set[str] | None = None,
        bundle: dict | None = None,
    ) -> dict:
        results: dict[str, dict] = {}
        for config in self.database.list_satellites():
            base = {
                "current_version": config.agent_version or "",
                "online": config.status == "online",
            }
            if selected is not None and config.alias not in selected:
                results[config.alias] = {
                    **base,
                    "state": "skipped",
                    "message": "未勾选，跳过",
                }
                continue
            can_update = config.status == "online" or self._is_version_mismatch_updateable(config)
            if not can_update:
                results[config.alias] = {
                    **base,
                    "state": "skipped",
                    "message": "离线，暂无法推送更新",
                }
                continue
            if self.satellite_manager is None:
                results[config.alias] = {
                    **base,
                    "state": "skipped",
                    "message": "卫星服务未启用",
                }
                continue
            try:
                if bundle is not None and hasattr(self.satellite_manager, "distribute_satellite_bundle"):
                    reply = self.satellite_manager.distribute_satellite_bundle(
                        config.alias,
                        bundle,
                    )
                else:
                    reply = self.satellite_manager.sync_satellite_branch(
                        config.alias,
                        remote=remote,
                        branch=branch,
                        expected_sha=expected_sha,
                    )
                ok = bool(reply.get("ok", True))
                if ok:
                    self._checked_satellite_hashes.pop(config.alias, None)
                results[config.alias] = {
                    **base,
                    "state": str(reply.get("state") or ("restarting" if ok else "failed")),
                    "message": str(reply.get("message") or ""),
                    "sha": str(reply.get("sha") or reply.get("new_sha") or ""),
                    "updated": _now(),
                }
            except Exception as exc:  # noqa: BLE001 - report per satellite
                results[config.alias] = {
                    **base,
                    "state": "failed",
                    "message": str(exc)[:300],
                }
        return results

    def abort(self) -> dict:
        with self._lock:
            self._state["state"] = "idle"
            self._state["message"] = ""
            self._state["updated"] = _now()
            self._save()
            return {"ok": True, "state": "idle"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _run_cli(args) -> int:
    root = repo_root()
    remote = str(args.remote or "origin").strip() or "origin"
    branch = str(args.branch or "main").strip() or "main"
    if args.check:
        info = git_branch_status(root, remote=remote, name=branch)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info.get("available") else 1
    info = git_branch_status(root, remote=remote, name=branch)
    if not info.get("available"):
        print(f"error: 不支持在线更新 ({info.get('reason')})", file=sys.stderr)
        return 1
    if info.get("dirty"):
        print("error: 工作区有未提交改动，不执行更新", file=sys.stderr)
        return 1
    if int(info.get("ahead") or 0) > 0:
        print("error: 本地有未推送提交，无法直接快进", file=sys.stderr)
        return 1
    if int(info.get("behind") or 0) == 0:
        print("本地已是最新，无需更新")
        return 0
    print(
        f"{remote}/{branch}: 落后 {info['behind']} 个提交 "
        f"({info['local_sha'][:8]} -> {info['remote_sha'][:8]})"
    )
    if not args.yes:
        answer = input("确认执行 git pull --ff-only 并重启？ [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("已取消")
            return 0
    sync = git_branch_sync(root, remote=remote, name=branch, expected_sha=info["remote_sha"])
    print(f"已更新到 {sync['new_sha'][:8]}")
    from ..watchdog.state import is_active, request_restart

    if is_active(root, args.role):
        request_restart(root, args.role, pid=os.getpid())
        print(f"已通知 {args.role} 看门狗重启")
    else:
        print(f"提示: 未检测到运行中的 {args.role} 看门狗，请手动重启服务")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m dagrunner.server.update",
        description="Check and apply git-branch dagrunner updates",
    )
    parser.add_argument("--role", choices=("master", "satellite"), default="master")
    parser.add_argument("--remote", default="origin", help="git remote name")
    parser.add_argument("--branch", default="main", help="git branch name")
    parser.add_argument("--check", action="store_true", help="check branch status and exit")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args(argv)
    return _run_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())
