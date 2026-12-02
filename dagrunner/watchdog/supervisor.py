"""Supervisor loop that keeps one service process alive."""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

import yaml

from .. import __version__
from ..notifier import Notifier, NullNotifier
from .health import HealthTracker, probe_master, probe_satellite
from .launch import (
    LaunchError,
    launch_child,
    terminate_tree,
    verify_process,
)
from .state import (
    INTENT_RESTART,
    INTENT_RUN,
    INTENT_STOP,
    WatchdogLocked,
    clear_pending_update,
    get_intent,
    get_pending_update,
    heartbeat,
    read_state,
    set_intent,
    update_state,
    watchdog_lock,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_LOCKED = 3
EXIT_PORT_BUSY = 4
EXIT_DISABLED = 5
EXIT_SELF_RESTART = 6

VERIFY_TIMEOUT = 20.0
Process = object  # subprocess.Popen in production, fake in tests


@dataclass(frozen=True)
class WatchdogConfig:
    enabled: bool = True
    mode: str = "restart"  # restart | notify
    interval: float = 5.0
    timeout: float = 3.0
    alert_after: float = 120.0
    unhealthy_after: float = 300.0
    backoff_base: float = 5.0
    backoff_max: float = 300.0
    stable_window: float = 300.0
    max_consecutive_failures: int = 0
    stop_timeout: float = 20.0
    alert_to: tuple[str, ...] = ()
    alert_cooldown: float = 3600.0
    require_scheduler: bool = True
    require_db: bool = True


@dataclass(frozen=True)
class Settings:
    config: WatchdogConfig
    config_path: Path
    host: str
    port: int
    listen_port: int


def _as_float(raw: object, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _as_bool(raw: object, default: bool) -> bool:
    return default if raw is None else bool(raw)


def load_settings(path: str | Path, role: str) -> Settings:
    """Read ``watchdog`` settings from the role's YAML config."""
    path = Path(path)
    if role not in ("master", "satellite"):
        raise LaunchError(f"非法角色: {role!r}")
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
    except OSError as exc:
        raise LaunchError(f"无法读取配置文件 {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise LaunchError(f"无法解析配置文件 {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise LaunchError(f"配置文件 {path} 必须是 YAML 对象")

    section = raw.get("watchdog") or {}
    if not isinstance(section, dict):
        raise LaunchError("watchdog 配置必须是映射")
    health = section.get("health") or {}
    if not isinstance(health, dict):
        raise LaunchError("watchdog.health 配置必须是映射")

    alert_to = section.get("alert_to") or []
    if isinstance(alert_to, str):
        alert_to = [alert_to]
    if not isinstance(alert_to, (list, tuple)):
        raise LaunchError("watchdog.alert_to 必须是列表")

    mode = str(section.get("mode", "restart"))
    if mode not in ("restart", "notify"):
        raise LaunchError("watchdog.mode 必须是 restart 或 notify")
    interval = _as_float(section.get("interval"), 5.0)
    alert_after = _as_float(section.get("alert_after"), 120.0)
    unhealthy_after = _as_float(section.get("unhealthy_after"), 300.0)
    if unhealthy_after <= alert_after:
        raise LaunchError("watchdog.unhealthy_after 必须大于 watchdog.alert_after")
    if alert_after < interval:
        raise LaunchError("watchdog.alert_after 不能小于 watchdog.interval")

    config = WatchdogConfig(
        enabled=_as_bool(section.get("enabled"), True),
        mode=mode,
        interval=interval,
        timeout=_as_float(section.get("timeout"), 3.0),
        alert_after=alert_after,
        unhealthy_after=unhealthy_after,
        backoff_base=_as_float(section.get("backoff_base"), 5.0),
        backoff_max=_as_float(section.get("backoff_max"), 300.0),
        stable_window=_as_float(section.get("stable_window"), 300.0),
        max_consecutive_failures=int(section.get("max_consecutive_failures") or 0),
        stop_timeout=_as_float(section.get("stop_timeout"), 20.0),
        alert_to=tuple(str(item) for item in alert_to),
        alert_cooldown=_as_float(section.get("alert_cooldown"), 3600.0),
        require_scheduler=_as_bool(health.get("require_scheduler"), True),
        require_db=_as_bool(health.get("require_db"), True),
    )

    if role == "master":
        host = str(raw.get("host", "127.0.0.1"))
        port = int(raw.get("port", 7119))
        listen_port = int(raw.get("port", 7119))
    else:
        satellite = raw.get("satellite") if isinstance(raw.get("satellite"), dict) else raw
        host = str(satellite.get("listen_host", "0.0.0.0"))
        listen_port = int(satellite.get("listen_port", 7121))
        port = listen_port
    return Settings(
        config=config,
        config_path=path,
        host=host,
        port=port,
        listen_port=listen_port,
    )


class Watchdog:
    """Keep one child process alive according to the configured policy."""

    def __init__(
        self,
        role: str,
        root: str | Path,
        settings: Settings | None = None,
        *,
        config_path: str | Path | None = None,
        spawner: Callable[[], Process] | None = None,
        probe: Callable[[], object] | None = None,
        startup_probe: Callable[[], object] | None = None,
        terminator: Callable[[Process | None], None] | None = None,
        notifier: Notifier | None = None,
        clock: Callable[[], float] = time.monotonic,
        output: TextIO | None = None,
        error: TextIO | None = None,
    ) -> None:
        self.role = role
        self.root = Path(root).resolve()
        if settings is None:
            path = config_path or (
                self.root / "var" / ("config.yaml" if role == "master" else "satellite.yaml")
            )
            settings = load_settings(path, role)
        self.settings = settings
        self.cfg = settings.config
        self._spawner = spawner or self._default_spawner()
        self._probe = probe or self._default_probe()
        self._startup_probe = startup_probe or self._probe
        self._terminator = terminator or self._terminate
        self.notifier = notifier or NullNotifier()
        self._clock = clock
        self._out = output or sys.stdout
        self._err = error or sys.stderr
        self._stop = threading.Event()
        self._proc: Process | None = None
        self._tracker = HealthTracker(self.cfg.alert_after, self.cfg.unhealthy_after)
        self._consecutive_failures = 0
        self._restart_count = 0
        self._healthy_since: float | None = None
        self._last_exit_code: int | None = None
        self._last_error = ""
        self._give_up_notified = False
        self._last_restart_notify = 0.0
        self._old_handlers: dict[int, object] = {}
        self._lock_cm = None
        self._self_restart = False
        self._allow_reexec = False

    def _access_url(self) -> str:
        if self.role == "master":
            host = (self.settings.host or "").strip()
            port = self.settings.port
            if host in ("0.0.0.0", "::"):
                return f"bind={host}:{port}, url=http://127.0.0.1:{port}"
            display_host = host or "127.0.0.1"
            return f"url=http://{display_host}:{port}"
        if self.settings.listen_port > 0:
            return f"url=https://127.0.0.1:{self.settings.listen_port}"
        return ""

    # -- public API ---------------------------------------------------------

    def run(self) -> int:
        if not self.cfg.enabled:
            self._log("watchdog.enabled=false; exiting (launch script will fall back to direct mode)")
            return EXIT_DISABLED
        try:
            self._lock_cm = watchdog_lock(self.root, self.role)
            self._lock_cm.__enter__()
        except WatchdogLocked as exc:
            self._log(str(exc))
            return EXIT_LOCKED
        try:
            code = self._run_with_lock()
        except BaseException as exc:  # noqa: BLE001 - never let the guardian vanish silently
            self._log(f"internal watchdog error: {exc!r}")
            return EXIT_ERROR
        finally:
            self._restore_signals()
            if self._lock_cm is not None:
                try:
                    self._lock_cm.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass
                self._lock_cm = None
        if code == EXIT_SELF_RESTART and os.environ.get("DAGR_RUN_TEE") != "1":
            if os.name != "nt" and self._allow_reexec:
                cmd = [
                    sys.executable,
                    "-m",
                    "dagrunner.watchdog",
                    "--role",
                    self.role,
                    "--root",
                    str(self.root),
                    "--config",
                    str(self.settings.config_path),
                ]
                self._log("re-executing watchdog in place to load updated code...")
                os.execv(sys.executable, cmd)
        return code

    def start_once(self) -> int:
        """Launch once, verify, and exit without entering the supervise loop."""
        if not self.cfg.enabled:
            self._log("watchdog.enabled=false; exiting")
            return EXIT_DISABLED
        try:
            self._lock_cm = watchdog_lock(self.root, self.role)
            self._lock_cm.__enter__()
        except WatchdogLocked as exc:
            self._log(str(exc))
            return EXIT_LOCKED
        try:
            self._heartbeat(status="starting", last_error="once")
            try:
                process = self._spawner()
            except Exception as exc:  # noqa: BLE001
                self._log(f"failed to spawn child process: {exc}")
                update_state(self.root, self.role, status="stopped", child_pid=None)
                return EXIT_ERROR
            healthy = verify_process(
                process,
                probe=self._safe_probe,
                timeout=VERIFY_TIMEOUT,
                abort=self._stop.is_set,
            )
            if healthy:
                self._heartbeat(status="running", child_pid=process.pid)
            else:
                self._last_exit_code = process.poll()
                self._heartbeat(
                    status="stopped",
                    child_pid=None,
                    last_exit_code=self._last_exit_code,
                    last_error="once",
                )
            self._terminator(process)
            return EXIT_OK if healthy else EXIT_ERROR
        finally:
            if self._lock_cm is not None:
                try:
                    self._lock_cm.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass
                self._lock_cm = None

    def shutdown(self) -> None:
        self._stop.set()

    # -- setup --------------------------------------------------------------

    def _default_spawner(self) -> Callable[[], Process]:
        def spawn() -> Process:
            return launch_child(self.role, self.root, self.settings.config_path)

        return spawn

    def _default_probe(self) -> Callable[[], object]:
        if self.role == "master":
            host, port = self.settings.host, self.settings.port

            def default_master_probe() -> object:
                return probe_master(
                    host,
                    port,
                    self.cfg.timeout,
                    require_scheduler=self.cfg.require_scheduler,
                    require_db=self.cfg.require_db,
                )

            return default_master_probe

        listen_port = self.settings.listen_port

        def default_satellite_probe() -> object:
            return probe_satellite(listen_port, self.cfg.timeout)

        return default_satellite_probe

    def _install_signals(self) -> None:
        def handle(signum, frame):  # noqa: ANN001
            self._stop.set()

        sigs = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGBREAK"):
            sigs.append(signal.SIGBREAK)
        for sig in sigs:
            try:
                self._old_handlers[sig] = signal.signal(sig, handle)
            except (ValueError, OSError):
                pass
        if os.name == "nt":
            try:
                import ctypes
                import ctypes.wintypes as wt

                handler_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.DWORD)

                def _console_ctrl(ctrl_type: int) -> bool:
                    # CTRL_C(0), CTRL_BREAK(1), CTRL_CLOSE(2), CTRL_LOGOFF(5), CTRL_SHUTDOWN(6)
                    self._stop.set()
                    return ctrl_type in (0, 1, 2)

                self._win_ctrl_handler = handler_type(_console_ctrl)
                ctypes.windll.kernel32.SetConsoleCtrlHandler(self._win_ctrl_handler, True)
            except Exception:  # noqa: BLE001
                self._win_ctrl_handler = None

    def _restore_signals(self) -> None:
        for sig, handler in self._old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        self._old_handlers.clear()
        win_handler = getattr(self, "_win_ctrl_handler", None)
        if os.name == "nt" and win_handler is not None:
            try:
                import ctypes

                ctypes.windll.kernel32.SetConsoleCtrlHandler(win_handler, False)
            except Exception:  # noqa: BLE001
                pass
            self._win_ctrl_handler = None

    # -- logging ------------------------------------------------------------

    def _log(self, message: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        lower = message.lower()
        stream = self._err if ("error" in lower or "failed" in lower) else self._out
        try:
            stream.write(f"[watchdog {stamp}] {message}\n")
            stream.flush()
        except Exception:  # noqa: BLE001
            pass

    def _heartbeat(self, **fields: object) -> None:
        state = {
            "watchdog_pid": os.getpid(),
            "version": __version__,
            "child_pid": getattr(self._proc, "pid", None) if self._proc else None,
            "restart_count": self._restart_count,
            "consecutive_failures": self._consecutive_failures,
            "last_exit_code": self._last_exit_code,
            "last_error": self._last_error,
        }
        state.update(fields)
        try:
            heartbeat(self.root, self.role, **state)
        except OSError:
            pass

    def _backoff_delay(self, failures: int) -> float:
        delay = self.cfg.backoff_base * (2.0 ** max(failures - 1, 0))
        return min(delay, self.cfg.backoff_max)

    def _interruptible_sleep(self, seconds: float) -> None:
        self._stop.wait(max(seconds, 0.0))

    # -- notifications ------------------------------------------------------

    def _notify(
        self,
        action: str,
        message: str,
        *,
        force: bool = False,
        exit_code: int | None = None,
    ) -> None:
        pid = getattr(self._proc, "pid", None) if self._proc else None
        self._log(f"{action}: {message}" + (f" (pid={pid})" if pid else ""))
        if not self.cfg.alert_to:
            return
        now = self._clock()
        if action == "restarted":
            if not force and now - self._last_restart_notify < self.cfg.alert_cooldown:
                return
            self._last_restart_notify = now
        handler = getattr(self.notifier, "on_watchdog_event", None)
        if handler is None:
            return
        try:
            from ..notifier import WatchdogEvent
        except Exception:  # noqa: BLE001 - notifier extension not present yet
            return
        try:
            handler(
                WatchdogEvent(
                    role=self.role,
                    action=action,
                    message=message,
                    recipients=tuple(self.cfg.alert_to),
                    version=__version__,
                    pid=pid,
                    exit_code=exit_code,
                    restarts=self._restart_count,
                )
            )
        except Exception as exc:  # noqa: BLE001
            self._log(f"failed to send alert: {exc}")

    # -- lifecycle ----------------------------------------------------------

    def _run_with_lock(self) -> int:
        self._install_signals()
        pending = get_pending_update(self.root, self.role)
        update_state(
            self.root,
            self.role,
            watchdog_pid=os.getpid(),
            status="starting",
            intent=INTENT_RUN,
            self_restart=False,
            version=__version__,
            child_pid=None,
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            restart_count=0,
            consecutive_failures=0,
            unhealthy_since=None,
            last_exit_code=None,
            last_error="",
        )
        ok, reason = self._call_probe(self._startup_probe)
        if ok:
            self._log(f"port already in use by a healthy instance ({reason}); aborting")
            update_state(self.root, self.role, status="port_busy")
            return EXIT_PORT_BUSY
        if pending and pending.get("applied"):
            if not self._verify_applied_update(pending):
                if not self._spawn_until_ready("rollback restart"):
                    update_state(self.root, self.role, status="stopped")
                    return EXIT_OK if self._stop.is_set() else EXIT_ERROR
        elif not self._spawn_until_ready("initial start"):
            update_state(self.root, self.role, status="stopped")
            return EXIT_OK if self._stop.is_set() else EXIT_ERROR
        return self._supervise()

    def _supervise(self) -> int:
        while not self._stop.is_set():
            if self._stop.wait(self.cfg.interval):
                break
            self._tick()
        self._terminator(self._proc)
        self._proc = None
        if self._self_restart:
            update_state(self.root, self.role, status="restarting", child_pid=None)
            self._log("watchdog exiting for self-restart (code=6)")
            return EXIT_SELF_RESTART
        update_state(self.root, self.role, status="stopped", child_pid=None)
        self._log("service stopped; watchdog exiting")
        return EXIT_OK

    def _tick(self) -> None:
        now = self._clock()
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is None:
            state = read_state(self.root, self.role)
            intent = str(state.get("intent") or INTENT_RUN)
            intent_pid = state.get("intent_pid")
            child_pid = getattr(proc, "pid", None)
            external_intent = intent_pid is None or intent_pid != child_pid
            if intent == INTENT_STOP and external_intent:
                self._log(f"received external stop request (intent_pid={intent_pid}); stopping service...")
                self._stop.set()
                return
            if intent == INTENT_RESTART and external_intent:
                self._log(f"received external restart request (intent_pid={intent_pid}); restarting service...")
                self._restart_requested(proc)
                return
            ok, reason = self._safe_probe()
            actions = self._tracker.observe(ok, now)
            for action in actions:
                if action == "recovered":
                    self._notify("recovered", "service recovered and healthy", force=True)
                elif action == "unhealthy":
                    self._notify(
                        "unhealthy",
                        f"health check failing: {reason}; will restart after {self.cfg.unhealthy_after:g}s",
                        force=True,
                    )
                elif action == "restart":
                    if self.cfg.mode == "notify":
                        self._notify(
                            "unhealthy",
                            f"health check exceeded threshold (mode=notify, skipping restart): {reason}",
                            force=True,
                        )
                        continue
                    self._restart_unhealthy(reason)
                    return
            if ok:
                if self._healthy_since is None:
                    self._healthy_since = now
                elif now - self._healthy_since >= self.cfg.stable_window:
                    self._consecutive_failures = 0
                    self._give_up_notified = False
            else:
                self._healthy_since = None
            self._heartbeat(
                status="running",
                unhealthy_since=(
                    time.strftime("%Y-%m-%dT%H:%M:%S%z")
                    if self._tracker.failing
                    else None
                ),
            )
            return
        self._on_child_exit(proc)

    def _on_child_exit(self, proc: Process) -> None:
        code = proc.poll()
        self._last_exit_code = code
        self._proc = None
        intent = get_intent(self.root, self.role)
        self._log(f"child exited (code={code}, intent={intent})")
        if intent == INTENT_STOP:
            update_state(self.root, self.role, status="stopped", child_pid=None)
            self._stop.set()
            return
        if intent == INTENT_RESTART:
            self._handle_planned_restart("update restart")
            return
        self._crash_restart(code)

    def _restart_requested(self, proc: Process) -> None:
        self._proc = None
        self._terminator(proc)
        self._handle_planned_restart("manual restart")

    def _can_self_restart(self) -> bool:
        if os.environ.get("DAGR_RUN_TEE") == "1":
            return True
        return os.name != "nt" and self._allow_reexec

    def _apply_pending_update_if_any(self) -> dict | None:
        pending = get_pending_update(self.root, self.role)
        if not pending or pending.get("applied"):
            return pending
        archive = Path(str(pending.get("archive") or ""))
        if not archive.is_file():
            self._log(f"pending update archive missing: {archive}; skipping archive apply")
            clear_pending_update(self.root, self.role)
            return None
        from ..package import apply_code_archive

        backup_dir = self.root / "var" / "updates" / f".backup-{self.role}"
        self._log(f"applying staged update archive: {archive}")
        try:
            result = apply_code_archive(
                archive,
                self.root,
                backup_dir=backup_dir,
                expected_sha256=str(pending.get("sha256") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            self._log(f"failed to apply update archive: {exc}")
            self._last_error = f"update apply failed: {exc}"
            clear_pending_update(self.root, self.role)
            self._notify("update_failed", f"failed to apply update archive: {exc}", force=True)
            return None
        updated_pending = {
            **pending,
            "applied": True,
            "backup": str(result.get("backup_dir") or backup_dir),
            "version": str(result.get("version") or pending.get("version") or ""),
        }
        update_state(self.root, self.role, pending_update=updated_pending)
        self._log(
            f"update archive applied (version={updated_pending['version']}, "
            f"dirs={result.get('replaced_dirs')})"
        )
        return updated_pending

    def _verify_applied_update(self, pending: dict) -> bool:
        """Spawn the newly updated child once; roll back on startup failure."""
        self._log("verifying newly updated service...")
        self._heartbeat(status="restarting", last_error="update verify")
        proc: Process | None = None
        try:
            proc = self._spawner()
        except Exception as exc:  # noqa: BLE001
            self._log(f"failed to spawn updated service: {exc}")
        if proc is not None and verify_process(
            proc,
            probe=self._safe_probe,
            timeout=VERIFY_TIMEOUT,
            abort=self._stop.is_set,
        ):
            self._proc = proc
            self._consecutive_failures = 0
            self._healthy_since = None
            self._tracker.reset()
            self._give_up_notified = False
            clear_pending_update(self.root, self.role)
            self._heartbeat(
                status="running",
                child_pid=proc.pid,
                consecutive_failures=0,
                last_error="",
            )
            url = self._access_url()
            url_part = f", {url}" if url else ""
            self._log(f"updated service verified healthy (pid={proc.pid}{url_part})")
            return True

        if proc is not None:
            self._last_exit_code = proc.poll()
            self._terminator(proc)
        backup = str(pending.get("backup") or "")
        rolled_back = False
        if backup:
            from ..package import rollback_code_backup

            try:
                rolled_back = rollback_code_backup(backup, self.root)
            except Exception as exc:  # noqa: BLE001
                self._log(f"rollback failed: {exc}")
        clear_pending_update(self.root, self.role)
        msg = (
            "updated service failed health check; rolled back to previous version"
            if rolled_back
            else "updated service failed health check; rollback unavailable"
        )
        self._last_error = msg
        self._log(msg)
        self._notify("update_rollback", msg, force=True)
        return False

    def _handle_planned_restart(self, reason: str) -> None:
        state = read_state(self.root, self.role)
        want_self_restart = bool(state.get("self_restart"))
        pending = self._apply_pending_update_if_any()
        if pending and pending.get("applied"):
            want_self_restart = True
        update_state(self.root, self.role, intent=INTENT_RUN, self_restart=False)
        self._restart_count += 1
        self._consecutive_failures = 0
        self._tracker.reset()
        self._last_error = ""
        if want_self_restart and self._can_self_restart():
            self._notify("update_ok", "update finished; reloading watchdog and service...", force=True)
            self._self_restart = True
            self._stop.set()
            return
        if want_self_restart:
            self._log("self-restart requested without run_tee wrapper; restarting child in place")
        self._notify(
            "update_ok",
            "update finished; restarting service..." if reason == "update restart" else "restarting service...",
            force=True,
        )
        if pending and pending.get("applied"):
            if self._verify_applied_update(pending):
                return
            self._spawn_until_ready("rollback restart")
            return
        self._spawn_until_ready(reason)

    def _crash_restart(self, code: int | None) -> None:
        self._consecutive_failures += 1
        self._last_error = f"child exited code={code}"
        self._notify("restarted", f"child exited (code={code}); scheduling restart...", exit_code=code)
        self._interruptible_sleep(self._backoff_delay(self._consecutive_failures))
        if self._stop.is_set():
            return
        self._spawn_until_ready("crash restart")

    def _restart_unhealthy(self, reason: str) -> None:
        old = self._proc
        self._proc = None
        self._terminator(old)
        self._restart_count += 1
        self._tracker.reset()
        self._consecutive_failures = 0
        self._last_error = f"unhealthy: {reason}"
        self._notify("restarted", f"health check failed ({reason}); restarting service...")
        self._spawn_until_ready("unhealthy restart")

    def _spawn_until_ready(self, reason: str) -> bool:
        attempts = 0
        is_initial = reason == "initial start"
        while not self._stop.is_set():
            attempts += 1
            self._log(
                f"{'starting' if is_initial else 'restarting'} service "
                f"(reason={reason}, attempt={attempts})..."
            )
            self._heartbeat(
                status="restarting",
                consecutive_failures=max(self._consecutive_failures, attempts),
                last_error=reason,
            )
            proc: Process | None = None
            try:
                proc = self._spawner()
            except Exception as exc:  # noqa: BLE001
                self._log(f"failed to spawn child process: {exc}")
            if proc is not None and verify_process(
                proc,
                probe=self._safe_probe,
                timeout=VERIFY_TIMEOUT,
                abort=self._stop.is_set,
            ):
                self._proc = proc
                self._consecutive_failures = 0
                self._healthy_since = None
                self._tracker.reset()
                self._give_up_notified = False
                self._heartbeat(
                    status="running",
                    child_pid=proc.pid,
                    consecutive_failures=0,
                    last_error="",
                )
                url = self._access_url()
                url_part = f", {url}" if url else ""
                verb = "started" if is_initial else "restarted"
                self._log(f"service {verb} successfully (pid={proc.pid}{url_part})")
                return True
            if proc is not None:
                self._last_exit_code = proc.poll()
                self._terminator(proc)
            self._consecutive_failures = max(self._consecutive_failures, attempts)
            delay = self._backoff_delay(attempts)
            if (
                self.cfg.max_consecutive_failures
                and attempts >= self.cfg.max_consecutive_failures
            ):
                if not self._give_up_notified:
                    self._give_up_notified = True
                    self._notify(
                        "give_up",
                        f"failed {attempts} consecutive times; retrying every {self.cfg.backoff_max:g}s",
                        force=True,
                    )
                delay = self.cfg.backoff_max
            self._interruptible_sleep(delay)
        return False

    def _terminate(self, proc: Process | None) -> None:
        if proc is None:
            return
        try:
            terminate_tree(proc, self.cfg.stop_timeout)
        except Exception as exc:  # noqa: BLE001
            self._log(f"failed to terminate child process: {exc}")

    def _call_probe(self, probe: Callable[[], object]) -> tuple[bool, str]:
        try:
            result = probe()
        except Exception as exc:  # noqa: BLE001
            return False, f"probe error: {exc}"
        if isinstance(result, tuple):
            ok = bool(result[0])
            reason = str(result[1]) if len(result) > 1 else ""
            return ok, reason
        return bool(result), ""

    def _safe_probe(self) -> tuple[bool, str]:
        return self._call_probe(self._probe)


def default_config_path(root: str | Path, role: str) -> Path:
    root = Path(root)
    name = "config.yaml" if role == "master" else "satellite.yaml"
    return root / "var" / name


def status_payload(root: str | Path, role: str) -> dict:
    from .state import read_state

    return read_state(root, role)
