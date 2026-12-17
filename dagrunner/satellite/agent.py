"""The satellite agent: a standalone process running on a target machine.

It exposes an HTTPS endpoint for forward-mode dispatch and, when it can reach
the master, registers itself and receives jobs over an SSE stream (reverse
mode). Jobs run locally with bash on Linux and cmd on Windows by default.
"""
from __future__ import annotations

import base64
import functools
import hmac
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Event, Lock

from flask import Flask, jsonify, request

from .crypto import (
    ALIAS_HEADER,
    AUTH_HEADER,
    NONCE_HEADER,
    TIMESTAMP_HEADER,
    FileTrustStore,
    NonceStore,
    RateLimiter,
    SatelliteAuthError,
    SessionStore,
    authenticate_request,
    ensure_certificate,
    server_ssl_context,
)
from .server import serve_ssl
from .http import SatelliteClient, SatelliteHttpError
from .protocol import (
    AGENT_VERSION,
    BUNDLE_GIT_SHA_HEADER,
    BUNDLE_SHA256_HEADER,
    BUNDLE_VERSION_HEADER,
    JOB_CANCELLED,
    JOB_ERROR,
    JOB_FAILED,
    JOB_PENDING,
    JOB_RUNNING,
    JOB_SUCCESS,
    PATH_HEARTBEAT,
    PATH_JOB_CHUNKS,
    PATH_JOB_RESULT,
    PATH_HEALTH,
    PATH_JOBS,
    PATH_NONCE,
    PATH_PING,
    PATH_REGISTER,
    PATH_STREAM,
    PATH_CODE_HASH,
    PATH_UPDATE_BUNDLE,
    PATH_UPDATE_REPORT,
    PATH_UPDATE_SYNC,
    ROUTE_JOB,
    ROUTE_JOB_CANCEL,
    SSE_EVENT_CANCEL,
    SSE_EVENT_CODE_HASH,
    SSE_EVENT_JOB,
    SSE_EVENT_UPDATE_BUNDLE,
    SSE_EVENT_UPDATE_SYNC,
    VERSION_MISMATCH,
    JobSpec,
    ProtocolError,
    build_job_plan,
)
from .update import (
    SatelliteUpdater,
    mark_update_done,
    recover_grace,
    schedule_satellite_exit,
)
from ..version import is_newer
from ..scripting import (
    append_error,
    default_env,
    remove_temp_script,
    terminate_process,
    use_windows_task_console,
    windows_console_argv,
    write_log_header,
)


TERMINAL = {JOB_SUCCESS, JOB_FAILED, JOB_CANCELLED, JOB_ERROR}
# After committing an update the master may still run the previous version for
# a few seconds; keep retrying the reverse channel instead of giving up.
UPDATE_GRACE_SECONDS = 900
HEARTBEAT_FAILURE_LIMIT = 3


def _log(message: str, *, error: bool = False) -> None:
    ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    stream = sys.stderr if error else sys.stdout
    print(f"[{ts}] {message}", file=stream, flush=True)


def _close_stream_connection(connection) -> None:
    """Force-close an SSE HTTPSConnection, unblocking any thread in readline()."""
    if connection is None:
        return
    sock = getattr(connection, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        connection.close()
    except OSError:
        pass


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text


@dataclass
class SatelliteAgentConfig:
    alias: str
    master_url: str
    token: str
    mode: str = "auto"
    listen_host: str = "0.0.0.0"
    listen_port: int = 7121
    cert: str = "var/satellite-certs/cert.pem"
    key: str = "var/satellite-certs/key.pem"
    host_key_policy: str = "accept-new"
    master_cert_fingerprint: str = ""
    workdir: str = ""
    log_dir: str = "var/satellite-logs"
    heartbeat_interval: int = 30
    probe_interval: int = 60
    timeout: float = 15


@dataclass
class _AgentJob:
    job_id: str
    spec: JobSpec
    transport: str
    log_file: Path
    status: str = JOB_PENDING
    exit_code: int | None = None
    error_message: str | None = None
    pushed_offset: int = 0
    process: subprocess.Popen | None = None
    cancel_event: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)


class SatelliteAgent:
    def __init__(self, config: SatelliteAgentConfig):
        self.config = config
        self.nonce_store = NonceStore()
        self.session_store = SessionStore()
        self.rate_limiter = RateLimiter(limit=1200, window_seconds=60)
        self.jobs: dict[str, _AgentJob] = {}
        self._client: SatelliteClient | None = None
        self.jobs_lock = Lock()
        self._stop = Event()
        self._trust_store = FileTrustStore(
            Path(config.cert).resolve().parent / "known_master.json"
        )
        self._last_error: str | None = None
        self._version_mismatch = False
        self._auto_update_attempted = False
        self._update_deadline: float = 0.0
        self._update_worker: SatelliteUpdater | None = None

    # ------------------------------------------------------------------
    # Trust
    # ------------------------------------------------------------------

    def _trust(self, fingerprint: str) -> bool:
        if self.config.host_key_policy == "pinned":
            if not self.config.master_cert_fingerprint:
                return False
            return hmac.compare_digest(
                self.config.master_cert_fingerprint.lower(), fingerprint.lower()
            )
        return self._trust_store.check(fingerprint)

    def _expected_fingerprint(self) -> str:
        if self.config.host_key_policy == "pinned":
            return self.config.master_cert_fingerprint or ""
        return self._trust_store.fingerprint or ""

    def _master_client(self) -> SatelliteClient:
        if self._client is None:
            self._client = SatelliteClient(
                self.config.master_url,
                token=self.config.token,
                alias=self.config.alias,
                timeout=self.config.timeout,
                stream_timeout=60,
                trust=self._trust,
                version=AGENT_VERSION,
                expected_fingerprint=self._expected_fingerprint(),
            )
        return self._client

    # ------------------------------------------------------------------
    # Update
    # ------------------------------------------------------------------

    def _updater(self) -> SatelliteUpdater:
        if self._update_worker is None:
            self._update_worker = SatelliteUpdater(root=Path.cwd().resolve())
        return self._update_worker

    def _report_update(self, result: dict) -> None:
        for attempt in range(3):
            try:
                client = self._master_client()
                client.request("POST", PATH_UPDATE_REPORT, json_body=result)
                return
            except Exception:
                if attempt < 2:
                    time.sleep(1 + attempt)

    def _handle_update_sync(self, data: str) -> None:
        try:
            payload = json.loads(data)
        except ValueError:
            payload = {}

        def run() -> None:
            try:
                result = self._updater().sync_branch(
                    remote=str(payload.get("remote") or "origin"),
                    branch=str(payload.get("branch") or "main"),
                    expected_sha=str(payload.get("expected_sha") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - reported back to the master
                result = {"ok": False, "state": "failed", "message": str(exc)[:300]}
            self._report_update(result)
            if result.get("ok") and result.get("updated"):
                self._mark_updating()
                schedule_satellite_exit(1.0)

        threading.Thread(
            target=run, daemon=True, name="satellite-update"
        ).start()

    def _incoming_bundle_path(self) -> Path:
        root = Path.cwd().resolve()
        dest = root / "var" / "updates" / "incoming_bundle.zip"
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest

    def _handle_update_bundle(self, data: str) -> None:
        try:
            payload = json.loads(data)
        except ValueError:
            payload = {}

        def run() -> None:
            try:
                bundle_path = str(payload.get("path") or PATH_UPDATE_BUNDLE)
                dest = self._incoming_bundle_path()
                client = self._master_client()
                client.download(bundle_path, dest, timeout=120.0)
                result = self._updater().stage_bundle(
                    dest,
                    expected_sha256=str(payload.get("sha256") or ""),
                    version=str(payload.get("version") or ""),
                    git_sha=str(payload.get("git_sha") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - reported back to the master
                result = {"ok": False, "state": "failed", "message": str(exc)[:300]}
            self._report_update(result)
            if result.get("ok") and result.get("updated"):
                self._mark_updating()
                schedule_satellite_exit(1.0)

        threading.Thread(
            target=run, daemon=True, name="satellite-update-bundle"
        ).start()

    def _code_hash(self) -> str:
        from ..package import compute_code_hash

        try:
            return compute_code_hash(Path.cwd().resolve())
        except Exception:  # noqa: BLE001
            return ""

    def _handle_code_hash(self, _data: str) -> None:
        def run() -> None:
            payload = {
                "ok": True,
                "version": AGENT_VERSION,
                "code_hash": self._code_hash(),
            }
            try:
                client = self._master_client()
                client.request("POST", PATH_CODE_HASH, json_body=payload)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(
            target=run, daemon=True, name="satellite-code-hash"
        ).start()

    def _try_auto_update_on_mismatch(
        self,
        server_version: str = "",
        branch: dict | None = None,
        *,
        bundle_available: bool = False,
    ) -> bool:
        """Auto-update and restart when reconnecting to a newer master."""
        if self._auto_update_attempted:
            return False
        if server_version and not is_newer(server_version, AGENT_VERSION):
            return False
        self._auto_update_attempted = True
        if bundle_available:
            try:
                dest = self._incoming_bundle_path()
                client = self._master_client()
                client.download(PATH_UPDATE_BUNDLE, dest, timeout=120.0)
                result = self._updater().stage_bundle(
                    dest,
                    version=server_version,
                    require_watchdog=True,
                )
                if result.get("updated"):
                    print(
                        f"satellite version mismatch ({AGENT_VERSION} -> {server_version or 'newer'}): "
                        f"downloaded update bundle, restarting via watchdog",
                        file=sys.stderr,
                    )
                    self._mark_updating()
                    schedule_satellite_exit(1.0)
                    return True
            except Exception as exc:  # noqa: BLE001
                print(
                    f"satellite bundle auto-update failed ({exc}); falling back to git pull",
                    file=sys.stderr,
                )
        remote = str((branch or {}).get("remote") or "origin")
        name = str((branch or {}).get("name") or "main")
        try:
            result = self._updater().sync_branch(
                remote=remote,
                branch=name,
                require_watchdog=True,
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"satellite auto-update skipped on version mismatch: {exc}",
                file=sys.stderr,
            )
            return False
        if result.get("updated"):
            print(
                f"satellite version mismatch ({AGENT_VERSION} -> {server_version or 'newer'}): "
                f"pulled {str(result.get('new_sha', ''))[:8]}, restarting via watchdog",
                file=sys.stderr,
            )
            self._mark_updating()
            schedule_satellite_exit(0.5)
            return True
        return False

    def _mark_updating(self) -> None:
        self._update_deadline = time.monotonic() + UPDATE_GRACE_SECONDS

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def run(self) -> int:
        self._install_signal_handlers()
        self._update_deadline = recover_grace(
            Path.cwd().resolve(), UPDATE_GRACE_SECONDS
        )
        ensure_certificate(
            self.config.cert,
            self.config.key,
            common_name=f"dagrunner-satellite-{self.config.alias}",
        )
        app = create_satellite_agent_app(self)
        context = server_ssl_context(self.config.cert, self.config.key)
        try:
            self._server, self._terminator = serve_ssl(
                app,
                host=self.config.listen_host,
                port=self.config.listen_port,
                threads=16,
                ssl_context=context,
            )
        except OSError as exc:
            raise SystemExit(
                f"卫星服务端口绑定失败 "
                f"{self.config.listen_host}:{self.config.listen_port}: {exc}"
            ) from exc
        agent_thread = threading.Thread(
            target=self._agent_loop, daemon=True, name="satellite-agent"
        )
        agent_thread.start()
        print(
            f"dagrunner satellite {self.config.alias!r} listening on "
            f"https://{self.config.listen_host}:{self.config.listen_port}"
        )
        print(f"mode: {self.config.mode}, master: {self.config.master_url}")
        try:
            while not self._stop.is_set():
                self._stop.wait(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()
        return 0

    def _install_signal_handlers(self) -> None:
        def handle(signum, frame):
            # The watchdog must see this as an intentional stop, not a crash.
            try:
                from ..install import repo_root
                from ..watchdog.state import request_stop

                request_stop(repo_root(), "satellite", pid=os.getpid())
            except Exception:  # noqa: BLE001
                pass
            self._stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, handle)
            except (ValueError, OSError, AttributeError):
                pass

    def shutdown(self) -> None:
        self._stop.set()
        with self.jobs_lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            job.cancel_event.set()
            if job.process is not None:
                terminate_process(job.process)

    # ------------------------------------------------------------------
    # Reverse mode
    # ------------------------------------------------------------------

    def _agent_loop(self) -> None:
        while not self._stop.is_set():
            if self.config.mode == "forward":
                self._stop.wait(self.config.probe_interval)
                continue
            try:
                self._connect_reverse()
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc)
                if (
                    isinstance(exc, SatelliteHttpError)
                    and exc.error_code == VERSION_MISMATCH
                ):
                    self._version_mismatch = True
                    if time.monotonic() < self._update_deadline:
                        print(
                            f"satellite version mismatch while the master catches up "
                            f"({self.config.master_url}): {exc}",
                            file=sys.stderr,
                        )
                        self._stop.wait(5)
                        continue
                    server_version = ""
                    branch_cfg: dict | None = None
                    bundle_available = False
                    update_approved = False
                    if exc.payload:
                        try:
                            body = json.loads(exc.payload)
                            if isinstance(body, dict):
                                server_version = str(body.get("server_version") or "")
                                if isinstance(body.get("branch"), dict):
                                    branch_cfg = body["branch"]
                                bundle_available = bool(body.get("bundle_available"))
                                update_approved = bool(body.get("update_approved"))
                        except ValueError:
                            pass
                    if update_approved and self._try_auto_update_on_mismatch(
                        server_version, branch_cfg, bundle_available=bundle_available
                    ):
                        return
                    print(
                        f"satellite version mismatch ({self.config.master_url}): "
                        f"waiting for manual update confirmation from master",
                        file=sys.stderr,
                    )
                    self._stop.wait(10)
                    continue
                _log(
                    f"satellite {self.config.alias!r} reverse channel unavailable "
                    f"({self.config.master_url}): {exc}",
                    error=True,
                )
                self._stop.wait(
                    5 if self.config.mode == "reverse" else self.config.probe_interval
                )
            else:
                self._stop.wait(1)

    def _branch_info(self) -> dict:
        from ..package import git_branch_capability

        info = git_branch_capability(Path.cwd().resolve())
        code_hash = self._code_hash()
        if code_hash:
            info["code_hash"] = code_hash
        return info

    def _connect_reverse(self) -> None:
        client = self._master_client()
        client.register(
            json_body={
                "alias": self.config.alias,
                "agent_version": AGENT_VERSION,
                "code_hash": self._code_hash(),
                "platform": "windows" if os.name == "nt" else "linux",
                "hostname": socket.gethostname(),
                "listener_addr": f"{self.config.listen_host}:{self.config.listen_port}",
                "branch": self._branch_info(),
            }
        )
        mark_update_done(Path.cwd().resolve())
        connection, response = client.open_stream(PATH_STREAM)
        _log(
            f"satellite {self.config.alias!r} reverse SSE stream connected "
            f"to {self.config.master_url}"
        )
        stop_heartbeat = Event()
        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(stop_heartbeat, connection),
            daemon=True,
            name="satellite-heartbeat",
        )
        heartbeat.start()
        try:
            for event, data in self._read_sse(response):
                if event == SSE_EVENT_JOB:
                    self._handle_job_event(data)
                elif event == SSE_EVENT_CANCEL:
                    self._handle_cancel_event(data)
                elif event == SSE_EVENT_UPDATE_SYNC:
                    self._handle_update_sync(data)
                elif event == SSE_EVENT_UPDATE_BUNDLE:
                    self._handle_update_bundle(data)
                elif event == SSE_EVENT_CODE_HASH:
                    self._handle_code_hash(data)
        finally:
            stop_heartbeat.set()
            _close_stream_connection(connection)

    def _heartbeat_loop(self, stop_event: Event, connection=None) -> None:
        failures = 0
        while not stop_event.wait(self.config.heartbeat_interval):
            try:
                client = self._master_client()
                payload = client.request("POST", PATH_HEARTBEAT, json_body={})
            except Exception as exc:  # noqa: BLE001
                failures += 1
                _log(
                    f"satellite {self.config.alias!r} heartbeat failed "
                    f"({failures}/{HEARTBEAT_FAILURE_LIMIT}): {exc}",
                    error=True,
                )
                if failures >= HEARTBEAT_FAILURE_LIMIT:
                    _log(
                        f"satellite {self.config.alias!r} heartbeat failed {failures} "
                        f"times consecutively; closing SSE stream to reconnect",
                        error=True,
                    )
                    _close_stream_connection(connection)
                    return
                continue
            failures = 0
            if isinstance(payload, dict) and payload.get("stream_active") is False:
                _log(
                    f"satellite {self.config.alias!r} heartbeat reports master has "
                    f"no active stream; closing SSE stream to reconnect",
                    error=True,
                )
                _close_stream_connection(connection)
                return

    def _read_sse(self, response):
        event = "message"
        data_lines: list[str] = []
        while not self._stop.is_set():
            try:
                line = response.readline()
            except OSError as exc:
                # The master sends SSE pings every 5s, so hitting stream_timeout
                # (60s) means the connection is half-open/dead and must reconnect.
                if not self._stop.is_set():
                    reason = "read timed out" if _is_timeout_error(exc) else f"error: {exc}"
                    _log(
                        f"satellite {self.config.alias!r} SSE stream {reason}; reconnecting",
                        error=True,
                    )
                break
            if not line:
                if not self._stop.is_set():
                    _log(
                        f"satellite {self.config.alias!r} SSE stream closed by master (EOF); reconnecting",
                        error=True,
                    )
                break
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if text == "":
                if data_lines:
                    yield event, "\n".join(data_lines)
                event, data_lines = "message", []
                continue
            if text.startswith(":"):
                continue
            field, _, value = text.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "event":
                event = value
            elif field == "data":
                data_lines.append(value)

    def _handle_job_event(self, data: str) -> None:
        try:
            payload = json.loads(data)
            spec = JobSpec.from_json(payload.get("spec"))
        except (ValueError, ProtocolError) as exc:
            print(f"satellite ignored invalid job: {exc}", file=sys.stderr)
            return
        self._start_job(spec, transport="reverse")

    def _handle_cancel_event(self, data: str) -> None:
        try:
            payload = json.loads(data)
        except ValueError:
            return
        job_id = str(payload.get("job_id", ""))
        with self.jobs_lock:
            job = self.jobs.get(job_id)
        if job is not None:
            job.cancel_event.set()

    # ------------------------------------------------------------------
    # Job execution
    # ------------------------------------------------------------------

    def _start_job(self, spec: JobSpec, *, transport: str) -> _AgentJob:
        job = _AgentJob(
            job_id=spec.job_id,
            spec=spec,
            transport=transport,
            log_file=Path(self.config.log_dir).resolve() / f"{spec.job_id}.log",
        )
        with self.jobs_lock:
            self.jobs[spec.job_id] = job
        threading.Thread(
            target=self._run_job_thread,
            args=(job,),
            daemon=True,
            name=f"satellite-job-{spec.job_id}",
        ).start()
        if transport == "reverse":
            threading.Thread(
                target=self._log_pusher,
                args=(job,),
                daemon=True,
                name=f"satellite-push-{spec.job_id}",
            ).start()
        return job

    def _run_job_thread(self, job: _AgentJob) -> None:
        try:
            self._execute_job(job)
        except Exception as exc:
            self._finish_job(job, JOB_FAILED, 127, f"task executor crashed: {exc}")

    def _execute_job(self, job: _AgentJob) -> None:
        spec = job.spec
        try:
            plan = build_job_plan(spec, self.config.workdir)
        except Exception as exc:
            self._finish_job(job, JOB_FAILED, 127, f"could not build command: {exc}")
            return
        job.status = JOB_RUNNING
        job.log_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with job.log_file.open("wb") as output:
                write_log_header(output, plan.script)
        except OSError as exc:
            self._finish_job(job, JOB_FAILED, 127, f"could not write log: {exc}")
            return
        try:
            if use_windows_task_console():
                title = spec.task_description or spec.task_name
                process = subprocess.Popen(
                    windows_console_argv(plan.argv, title=title, log_file=job.log_file),
                    env=default_env(),
                    creationflags=(
                        subprocess.CREATE_NEW_PROCESS_GROUP
                        | subprocess.CREATE_NEW_CONSOLE
                    ),
                )
                job.process = process
                started = time.monotonic()
                while process.poll() is None:
                    if job.cancel_event.is_set():
                        terminate_process(process)
                        self._finish_job(job, JOB_CANCELLED, 130, "task stopped by user")
                        return
                    if spec.timeout and time.monotonic() - started >= spec.timeout:
                        terminate_process(process)
                        message = f"task timed out after {spec.timeout} seconds"
                        append_error(job.log_file, message)
                        self._finish_job(job, JOB_FAILED, 124, message)
                        return
                    time.sleep(0.2)
            else:
                with job.log_file.open("ab") as output:
                    process = subprocess.Popen(
                        plan.argv,
                        env=default_env(),
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        start_new_session=os.name != "nt",
                        creationflags=(
                            (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)
                            if os.name == "nt"
                            else 0
                        ),
                    )
                    job.process = process
                    started = time.monotonic()
                    while process.poll() is None:
                        if job.cancel_event.is_set():
                            terminate_process(process)
                            self._finish_job(job, JOB_CANCELLED, 130, "task stopped by user")
                            return
                        if spec.timeout and time.monotonic() - started >= spec.timeout:
                            terminate_process(process)
                            message = f"task timed out after {spec.timeout} seconds"
                            append_error(job.log_file, message)
                            self._finish_job(job, JOB_FAILED, 124, message)
                            return
                        time.sleep(0.2)
            exit_code = process.returncode if process.returncode is not None else 1
            if exit_code == 0:
                self._finish_job(job, JOB_SUCCESS, 0, None)
            else:
                message = f"command exited with code {exit_code}"
                append_error(job.log_file, message)
                self._finish_job(job, JOB_FAILED, exit_code, message)
        except OSError as exc:
            message = f"could not start command: {exc}"
            append_error(job.log_file, message)
            self._finish_job(job, JOB_FAILED, 127, message)
        finally:
            # The shell reads the script file, so it must outlive the process.
            if plan.temp_script is not None:
                remove_temp_script(plan.temp_script)

    def _finish_job(
        self,
        job: _AgentJob,
        status: str,
        exit_code: int | None,
        error_message: str | None,
    ) -> None:
        with self.jobs_lock:
            if job.status in TERMINAL:
                return
            job.status = status
            job.exit_code = exit_code
            job.error_message = error_message
        self._push_log(job)
        job.done.set()
        if job.transport == "reverse":
            self._post_result(job)

    def _post_result(self, job: _AgentJob) -> None:
        payload = {
            "status": job.status,
            "exit_code": job.exit_code,
            "error_message": job.error_message,
        }
        for attempt in range(3):
            try:
                client = self._master_client()
                client.request(
                    "POST",
                    PATH_JOB_RESULT.format(job_id=job.job_id),
                    json_body=payload,
                )
                return
            except Exception:
                if attempt < 2:
                    time.sleep(1 + attempt)

    def _log_pusher(self, job: _AgentJob) -> None:
        while not job.done.is_set():
            self._push_log(job)
            job.done.wait(1.0)
        self._push_log(job)

    def _push_log(self, job: _AgentJob) -> None:
        data, new_offset = self._read_log_delta(job, job.pushed_offset)
        if not data:
            return
        if job.transport != "reverse":
            return
        try:
            client = self._master_client()
            client.request(
                "POST",
                PATH_JOB_CHUNKS.format(job_id=job.job_id),
                json_body={
                    "offset": job.pushed_offset,
                    "data": base64.b64encode(data).decode("ascii"),
                },
            )
            job.pushed_offset = new_offset
        except Exception:
            pass

    @staticmethod
    def _read_log_delta(job: _AgentJob, offset: int) -> tuple[bytes, int]:
        try:
            data = job.log_file.read_bytes()
        except OSError:
            return b"", offset
        if offset < 0:
            offset = 0
        if offset > len(data):
            offset = len(data)
        return data[offset:], len(data)


# ---------------------------------------------------------------------------
# Flask application (master-facing service)
# ---------------------------------------------------------------------------


def create_satellite_agent_app(agent: SatelliteAgent) -> Flask:
    app = Flask(__name__, template_folder=None, static_folder=None)

    def authenticate() -> None:
        alias = request.headers.get(ALIAS_HEADER, "")
        authenticate_request(
            token=agent.config.token,
            nonce_store=agent.nonce_store,
            nonce=request.headers.get(NONCE_HEADER, ""),
            alias=alias,
            timestamp=request.headers.get(TIMESTAMP_HEADER, ""),
            method=request.method,
            path=request.path,
            provided=request.headers.get(AUTH_HEADER, ""),
            session_store=agent.session_store,
            authorization=request.headers.get("Authorization", ""),
        )

    def require_auth(handler):
        @functools.wraps(handler)
        def wrapper(*args, **kwargs):
            try:
                authenticate()
            except SatelliteAuthError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 401
            return handler(*args, **kwargs)

        return wrapper

    def rate_limit() -> bool:
        return agent.rate_limiter.allow(request.remote_addr or "unknown")

    @app.get(PATH_HEALTH)
    def health():
        return jsonify(
            {
                "ok": True,
                "service": "dagrunner-satellite-agent",
                "alias": agent.config.alias,
                "version": AGENT_VERSION,
                "code_hash": agent._code_hash(),
                "platform": "windows" if os.name == "nt" else "linux",
                "hostname": socket.gethostname(),
                "mode": agent.config.mode,
                "last_error": agent._last_error,
                "version_mismatch": agent._version_mismatch,
                "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        )

    @app.get(PATH_PING)
    @require_auth
    def ping():
        return jsonify({"ok": True, "alias": agent.config.alias})

    @app.get(PATH_NONCE)
    def nonce():
        if not rate_limit():
            return jsonify({"ok": False, "error": "rate limited"}), 429
        return jsonify({"ok": True, "nonce": agent.nonce_store.issue()})

    @app.post(PATH_REGISTER)
    @require_auth
    def register():
        payload = request.get_json(silent=True) or {}
        agent_version = str(payload.get("agent_version", "") or "")
        if agent_version != AGENT_VERSION:
            return jsonify(
                {
                    "ok": False,
                    "error_code": VERSION_MISMATCH,
                    "error": (
                        f"版本不一致: master {agent_version or '未知'} != "
                        f"satellite {AGENT_VERSION}"
                    ),
                    "server_version": agent_version,
                    "agent_version": AGENT_VERSION,
                }
            ), 409
        alias = request.headers.get(ALIAS_HEADER, "")
        agent.session_store.revoke_alias(alias)
        return jsonify(
            {
                "ok": True,
                "session_token": agent.session_store.create(alias),
                "agent": agent.config.alias,
                "platform": "windows" if os.name == "nt" else "linux",
                "hostname": socket.gethostname(),
                "agent_version": AGENT_VERSION,
                "branch": agent._branch_info(),
            }
        )

    @app.post(PATH_JOBS)
    @require_auth
    def create_job():
        payload = request.get_json(silent=True) or {}
        try:
            spec = JobSpec.from_json(payload)
        except ProtocolError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        with agent.jobs_lock:
            if spec.job_id in agent.jobs:
                return jsonify({"ok": False, "error": "duplicate job"}), 409
        job = agent._start_job(spec, transport="forward")
        return jsonify({"ok": True, "job_id": job.job_id})

    @app.get(ROUTE_JOB)
    @require_auth
    def job_status(job_id: str):
        with agent.jobs_lock:
            job = agent.jobs.get(job_id)
        if job is None:
            return jsonify({"ok": False, "error": "unknown job"}), 404
        offset = max(0, int(request.args.get("offset", job.pushed_offset)))
        data, _ = agent._read_log_delta(job, offset)
        return jsonify(
            {
                "ok": True,
                "job_id": job_id,
                "status": job.status,
                "exit_code": job.exit_code,
                "error_message": job.error_message,
                "log_offset": offset,
                "log_data": base64.b64encode(data).decode("ascii"),
                "finished": job.status in TERMINAL,
            }
        )

    @app.post(ROUTE_JOB_CANCEL)
    @require_auth
    def cancel_job(job_id: str):
        with agent.jobs_lock:
            job = agent.jobs.get(job_id)
        if job is None:
            return jsonify({"ok": False, "error": "unknown job"}), 404
        job.cancel_event.set()
        if job.process is not None:
            terminate_process(job.process)
        return jsonify({"ok": True})

    @app.post(PATH_UPDATE_SYNC)
    @require_auth
    def update_sync():
        payload = request.get_json(silent=True) or {}
        try:
            result = agent._updater().sync_branch(
                remote=str(payload.get("remote") or "origin"),
                branch=str(payload.get("branch") or "main"),
                expected_sha=str(payload.get("expected_sha") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - reported back to the master
            return jsonify({"ok": False, "state": "failed", "message": str(exc)[:300]})
        if result.get("ok") and result.get("updated"):
            agent._mark_updating()
            schedule_satellite_exit(1.0)
        return jsonify(result)

    @app.post(PATH_UPDATE_BUNDLE)
    @require_auth
    def update_bundle():
        dest = agent._incoming_bundle_path()
        try:
            raw = request.get_data(cache=False)
            if not raw:
                return jsonify({"ok": False, "state": "failed", "message": "空的更新包"}), 400
            dest.write_bytes(raw)
            result = agent._updater().stage_bundle(
                dest,
                expected_sha256=request.headers.get(BUNDLE_SHA256_HEADER, ""),
                version=request.headers.get(BUNDLE_VERSION_HEADER, ""),
                git_sha=request.headers.get(BUNDLE_GIT_SHA_HEADER, ""),
            )
        except Exception as exc:  # noqa: BLE001 - reported back to the master
            return jsonify({"ok": False, "state": "failed", "message": str(exc)[:300]})
        if result.get("ok") and result.get("updated"):
            agent._mark_updating()
            schedule_satellite_exit(1.0)
        return jsonify(result)

    return app
