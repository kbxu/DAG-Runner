"""Master-side satellite manager and the satellite-facing HTTPS service.

The manager keeps the runtime state for both transport modes:

* reverse mode - a satellite registered over SSE and receives jobs on that stream;
* forward mode - the master posts jobs to the satellite's own HTTPS endpoint.

It also exposes the Flask app served on the satellite port (default 7120).
"""
from __future__ import annotations

import base64
import functools
import hmac
import http.client
import json
import queue
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Event, Lock

from flask import Flask, Response, jsonify, request

from ..database import BaseStateDatabase, local_now
from .crypto import (
    ALIAS_HEADER,
    AUTH_HEADER,
    NONCE_HEADER,
    TIMESTAMP_HEADER,
    NonceStore,
    RateLimiter,
    SatelliteAuthError,
    SessionStore,
    authenticate_request,
)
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
    MASTER_ALIAS,
    PATH_HEALTH,
    PATH_HEARTBEAT,
    PATH_JOB,
    PATH_JOB_CANCEL,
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
    SSE_EVENT_CANCEL,
    SSE_EVENT_CODE_HASH,
    SSE_EVENT_JOB,
    SSE_EVENT_PING,
    SSE_EVENT_UPDATE_BUNDLE,
    SSE_EVENT_UPDATE_SYNC,
    VERSION_MISMATCH,
    JobSpec,
    SatelliteConfig,
    sse_event,
)
from ..scripting import ExecutionResult


STREAM_STALE_SECONDS = 90
STREAM_CLOSE = object()
FORWARD_FAILURE_LIMIT = 600


class SatelliteError(RuntimeError):
    pass


@dataclass
class _JobRuntime:
    job_id: str
    alias: str
    spec: JobSpec
    log_file: Path
    status: str = JOB_PENDING
    exit_code: int | None = None
    error_message: str | None = None
    log_offset: int = 0
    cancel_requested: bool = False
    created: float = field(default_factory=time.monotonic)
    done: Event = field(default_factory=Event)


@dataclass
class _StreamState:
    alias: str
    queue: queue.Queue = field(default_factory=queue.Queue)
    last_seen: float = field(default_factory=time.monotonic)


_TERMINAL = {JOB_SUCCESS, JOB_FAILED, JOB_CANCELLED, JOB_ERROR}


def _log(message: str, *, error: bool = False) -> None:
    ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    stream = sys.stderr if error else sys.stdout
    print(f"[{ts}] {message}", file=stream, flush=True)


def _error_agent_version(exc: SatelliteHttpError) -> str:
    try:
        data = json.loads(exc.payload or b"{}")
    except ValueError:
        return ""
    return str(data.get("agent_version", "") or "")


class SatelliteManager:
    def __init__(
        self,
        database: BaseStateDatabase,
        *,
        agent_version: str = AGENT_VERSION,
        timeout: float = 15,
        poll_interval: float = 1.0,
        update_timeout: float = 300,
        root=None,
    ):
        self.database = database
        self.agent_version = agent_version
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.update_timeout = update_timeout
        self.root = Path(root) if root is not None else Path.cwd().resolve()
        self.nonce_store = NonceStore()
        self.session_store = SessionStore()
        self.rate_limiter = RateLimiter(limit=1200, window_seconds=60)
        self._clients: dict[str, SatelliteClient] = {}
        self._jobs: dict[str, _JobRuntime] = {}
        self._jobs_lock = Lock()
        self._log_lock = Lock()
        self._streams: dict[str, _StreamState] = {}
        self._streams_lock = Lock()
        self._update_reports: dict[str, dict] = {}
        self._update_events: dict[str, Event] = {}
        self._code_hash_reports: dict[str, dict] = {}
        self._code_hash_events: dict[str, Event] = {}
        self._approved_updates: dict[str, dict] = {}
        self._update_bundle: dict | None = None
        self._bundle_lock = Lock()
        self._package_meta: dict[str, dict] = {}
        self._stop = Event()
        self._monitor: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Version compatibility
    # ------------------------------------------------------------------

    def version_mismatch_message(self, agent_version: str) -> str:
        return (
            f"版本不一致: master {self.agent_version} != "
            f"satellite {agent_version or '未知'}"
        )

    def reject_version(self, alias: str, agent_version: str) -> None:
        """Drop any live channel from a satellite whose version does not match."""
        with self._streams_lock:
            state = self._streams.pop(alias, None)
        if state is not None:
            state.queue.put(STREAM_CLOSE)
        self.database.set_satellite_status(
            alias, "offline", last_error=self.version_mismatch_message(agent_version)
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._monitor is not None:
            return
        self._monitor = threading.Thread(
            target=self._monitor_loop, daemon=True, name="satellite-monitor"
        )
        self._monitor.start()

    def shutdown(self) -> None:
        self._stop.set()
        with self._jobs_lock:
            runtimes = list(self._jobs.values())
        for runtime in runtimes:
            if runtime.status not in _TERMINAL:
                self.cancel_job(runtime.job_id)
        with self._streams_lock:
            states = list(self._streams.values())
        for state in states:
            state.queue.put(STREAM_CLOSE)

    # ------------------------------------------------------------------
    # Job execution (used by SatelliteTaskExecutor)
    # ------------------------------------------------------------------

    def execute(
        self,
        alias: str,
        spec: JobSpec,
        log_file: Path | str,
        *,
        task_timeout: int | None = None,
        cancel_event: Event | None = None,
        workflow_timeout_event: Event | None = None,
        workflow_timeout: int | None = None,
    ) -> ExecutionResult:
        runtime = self._create_job(alias, spec, Path(log_file))
        try:
            self._dispatch(runtime)
        except Exception as exc:
            self._fail_job(runtime, str(exc))
            return ExecutionResult(127, str(exc))

        started = time.monotonic()
        while True:
            if runtime.done.wait(0.2):
                break
            cancelled = cancel_event.is_set() if cancel_event is not None else False
            if cancelled:
                workflow_timed_out = bool(
                    workflow_timeout_event and workflow_timeout_event.is_set()
                )
                message = (
                    f"workflow timed out after {workflow_timeout} seconds"
                    if workflow_timed_out
                    else "task stopped by user"
                )
                self.cancel_job(runtime.job_id)
                return ExecutionResult(124 if workflow_timed_out else 130, message)
            if task_timeout and time.monotonic() - started >= task_timeout:
                message = f"task timed out after {task_timeout} seconds"
                self.cancel_job(runtime.job_id)
                return ExecutionResult(124, message)

        exit_code = runtime.exit_code if runtime.exit_code is not None else 1
        return ExecutionResult(exit_code, runtime.error_message)

    def refresh_satellite_platform(self, alias: str) -> str:
        """Ask a forward-reachable satellite for its platform and remember it."""
        config = self.database.get_satellite(alias)
        if config is None or not config.url:
            return ""
        try:
            client = self._forward_client(config)
            payload = client.request("GET", PATH_HEALTH, auth=False, timeout=self.timeout)
        except Exception:
            return ""
        platform = str(payload.get("platform", "") or "")
        if platform:
            self.database.set_satellite_status(alias, "online", platform=platform)
        return platform

    def test_connection(self, alias: str) -> dict:
        """Probe a satellite and report reachability, transport mode and latency."""
        config = self.database.get_satellite(alias)
        if config is None:
            raise SatelliteError(f"satellite {alias!r} not found")
        started = time.monotonic()
        if self._get_stream(alias) is not None:
            self.database.set_satellite_status(alias, "online", last_seen=local_now())
            return {
                "reachable": True,
                "mode": "reverse",
                "latency_ms": int((time.monotonic() - started) * 1000),
            }
        if not config.url:
            message = "未配置 URL，且没有反向连接"
            self.database.set_satellite_status(alias, "offline", last_error=message)
            return {
                "reachable": False,
                "mode": "reverse" if config.mode == "reverse" else "forward",
                "error_message": message,
            }
        try:
            client = self._forward_client(config)
            client.request("GET", PATH_PING, timeout=10)
        except Exception as exc:
            message = str(exc)[:500]
            self.database.set_satellite_status(alias, "offline", last_error=message)
            return {
                "reachable": False,
                "mode": "forward",
                "error_message": message,
            }
        try:
            payload = client.request(
                "GET", PATH_HEALTH, auth=False, timeout=self.timeout
            )
        except Exception:
            payload = {}
        remote_version = str(payload.get("version", "") or "")
        if remote_version and remote_version != self.agent_version:
            message = self.version_mismatch_message(remote_version)
            self.database.set_satellite_status(
                alias,
                "offline",
                last_seen=local_now(),
                last_error=message,
                platform=str(payload.get("platform", "") or ""),
                hostname=str(payload.get("hostname", "") or ""),
                agent_version=remote_version,
            )
            return {
                "reachable": False,
                "mode": "forward",
                "error_message": message,
            }
        self.database.set_satellite_status(
            alias,
            "online",
            last_seen=local_now(),
            platform=str(payload.get("platform", "") or ""),
            hostname=str(payload.get("hostname", "") or ""),
            agent_version=remote_version or self.agent_version,
        )
        return {
            "reachable": True,
            "mode": "forward",
            "latency_ms": int((time.monotonic() - started) * 1000),
        }

    # ------------------------------------------------------------------
    # Update distribution (git pull + watchdog restart)
    # ------------------------------------------------------------------

    def sync_satellite_branch(
        self,
        alias: str,
        *,
        remote: str = "origin",
        branch: str = "main",
        expected_sha: str = "",
    ) -> dict:
        """Ask a connected satellite to check cleanliness, pull fast-forward, and restart."""
        payload = {
            "remote": remote,
            "branch": branch,
            "expected_sha": expected_sha,
        }
        stream = self._get_stream(alias)
        if stream is not None:
            self._update_reports.pop(alias, None)
            event = Event()
            self._update_events[alias] = event
            stream.queue.put(sse_event(SSE_EVENT_UPDATE_SYNC, payload))
            if not event.wait(min(self.update_timeout, 60.0)):
                raise SatelliteError("卫星更新响应超时")
            report = self._update_reports.get(alias) or {}
            if not report.get("ok", False):
                raise SatelliteError(str(report.get("message") or "卫星更新失败"))
            return report
        config = self.database.get_satellite(alias)
        if config is None:
            raise SatelliteError(f"卫星不存在: {alias}")
        client = self._forward_client(config)
        return client.request("POST", PATH_UPDATE_SYNC, json_body=payload)

    def set_update_bundle(self, bundle: dict) -> dict:
        with self._bundle_lock:
            self._update_bundle = dict(bundle)
            return dict(self._update_bundle)

    def get_update_bundle(self, *, rebuild: bool = False) -> dict:
        with self._bundle_lock:
            if not rebuild and self._update_bundle:
                bundle_path = Path(str(self._update_bundle.get("path") or ""))
                if bundle_path.is_file():
                    return dict(self._update_bundle)
            from ..package import build_code_bundle

            bundle = build_code_bundle(self.root)
            self._update_bundle = dict(bundle)
            return dict(bundle)

    def distribute_satellite_bundle(
        self,
        alias: str,
        bundle: dict | None = None,
    ) -> dict:
        """Distribute a packaged code bundle to a connected satellite and trigger watchdog update."""
        info = dict(bundle) if bundle else self.get_update_bundle()
        bundle_path = Path(str(info.get("path") or ""))
        if not bundle_path.is_file():
            raise SatelliteError(f"更新包不存在: {bundle_path}")
        self.set_update_bundle(info)

        stream = self._get_stream(alias)
        if stream is not None:
            payload = {
                "path": PATH_UPDATE_BUNDLE,
                "version": str(info.get("version") or ""),
                "sha256": str(info.get("sha256") or ""),
                "git_sha": str(info.get("git_sha") or ""),
            }
            self._update_reports.pop(alias, None)
            event = Event()
            self._update_events[alias] = event
            stream.queue.put(sse_event(SSE_EVENT_UPDATE_BUNDLE, payload))
            if not event.wait(min(self.update_timeout, 120.0)):
                raise SatelliteError("卫星更新包分发响应超时")
            report = self._update_reports.get(alias) or {}
            if not report.get("ok", False):
                raise SatelliteError(str(report.get("message") or "卫星更新失败"))
            return report

        config = self.database.get_satellite(alias)
        if config is None:
            raise SatelliteError(f"卫星不存在: {alias}")
        if not config.url:
            # Reverse satellite currently rejected on version mismatch (no active SSE stream):
            # record manual approval so its next /register retry downloads the bundle.
            self._approved_updates[alias] = dict(info)
            return {
                "ok": True,
                "state": "restarting",
                "version": str(info.get("version") or ""),
                "sha": str(info.get("git_sha") or ""),
                "message": "已人工确认更新，等待卫星拉取更新包并重启",
            }
        client = self._forward_client(config)
        extra_headers = {
            BUNDLE_SHA256_HEADER: str(info.get("sha256") or ""),
            BUNDLE_VERSION_HEADER: str(info.get("version") or ""),
            BUNDLE_GIT_SHA_HEADER: str(info.get("git_sha") or ""),
        }
        return client.upload_file(
            PATH_UPDATE_BUNDLE,
            bundle_path,
            extra_headers=extra_headers,
            timeout=min(self.update_timeout, 120.0),
        )

    def check_satellite_code_hash(self, alias: str, *, timeout: float = 15.0) -> dict:
        """Query a satellite's live allowlist code hash and persist it into branch_info."""
        config = self.database.get_satellite(alias)
        if config is None:
            raise SatelliteError(f"卫星不存在: {alias}")
        stream = self._get_stream(alias)
        if stream is not None:
            self._code_hash_reports.pop(alias, None)
            event = Event()
            self._code_hash_events[alias] = event
            stream.queue.put(sse_event(SSE_EVENT_CODE_HASH, {"ts": int(time.time())}))
            if not event.wait(timeout):
                raise SatelliteError("检查卫星代码哈希超时")
            report = self._code_hash_reports.get(alias) or {}
            code_hash = str(report.get("code_hash") or "").strip()
            version = str(report.get("version") or config.agent_version or "").strip()
            self._save_satellite_code_hash(config, code_hash, version)
            return {"ok": True, "code_hash": code_hash, "version": version, "live": True}

        if config.url:
            client = self._forward_client(config)
            payload = client.request("GET", PATH_HEALTH, auth=False, timeout=timeout)
            code_hash = str(payload.get("code_hash") or "").strip()
            version = str(payload.get("version") or config.agent_version or "").strip()
            self._save_satellite_code_hash(config, code_hash, version)
            return {"ok": True, "code_hash": code_hash, "version": version, "live": True}

        # Reverse satellite not currently streaming (e.g. waiting in version_mismatch):
        # return the last reported code_hash from its /register attempt.
        try:
            meta = json.loads(config.branch_info) if config.branch_info else {}
        except (TypeError, ValueError):
            meta = {}
        code_hash = str((meta if isinstance(meta, dict) else {}).get("code_hash") or "").strip()
        return {
            "ok": bool(code_hash or config.agent_version),
            "code_hash": code_hash,
            "version": str(config.agent_version or ""),
            "live": False,
        }

    def report_code_hash(self, alias: str, payload: dict) -> dict:
        self._code_hash_reports[alias] = dict(payload)
        event = self._code_hash_events.get(alias)
        if event is not None:
            event.set()
        return {"ok": True}

    def _save_satellite_code_hash(
        self, config: SatelliteConfig, code_hash: str, version: str = ""
    ) -> None:
        try:
            meta = json.loads(config.branch_info) if config.branch_info else {}
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        if code_hash:
            meta["code_hash"] = code_hash
        self.database.set_satellite_status(
            config.alias,
            config.status,
            agent_version=version or config.agent_version or "",
            branch_info=json.dumps(meta, ensure_ascii=False),
        )

    def report_update(self, alias: str, payload: dict) -> dict:
        self._update_reports[alias] = dict(payload)
        event = self._update_events.get(alias)
        if event is not None:
            event.set()
        return {"ok": True}

    def cancel_job(self, job_id: str) -> None:
        with self._jobs_lock:
            runtime = self._jobs.get(job_id)
        if runtime is None or runtime.status in _TERMINAL:
            return
        runtime.cancel_requested = True
        stream = self._get_stream(runtime.alias)
        if stream is not None:
            stream.queue.put(sse_event(SSE_EVENT_CANCEL, {"job_id": job_id}))
            return
        threading.Thread(
            target=self._cancel_forward, args=(runtime,), daemon=True
        ).start()

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def _create_job(self, alias: str, spec: JobSpec, log_file: Path) -> _JobRuntime:
        runtime = _JobRuntime(
            job_id=spec.job_id, alias=alias, spec=spec, log_file=log_file
        )
        with self._jobs_lock:
            self._jobs[spec.job_id] = runtime
        self.database.create_satellite_job(
            spec.job_id,
            alias,
            spec.workflow_name,
            spec.run_id,
            spec.task_name,
            str(log_file),
        )
        return runtime

    def _dispatch(self, runtime: _JobRuntime) -> None:
        stream = self._get_stream(runtime.alias)
        if stream is not None:
            stream.queue.put(
                sse_event(
                    SSE_EVENT_JOB,
                    {"job_id": runtime.job_id, "spec": runtime.spec.to_json()},
                )
            )
            self._mark_running(runtime)
            return
        self._submit_forward(runtime)

    def _submit_forward(self, runtime: _JobRuntime) -> None:
        config = self.database.get_satellite(runtime.alias)
        if config is None:
            raise SatelliteError(f"satellite {runtime.alias!r} not found")
        if not config.url:
            _log(
                f"cannot dispatch job {runtime.job_id} to satellite {runtime.alias!r}: "
                f"no active channel or URL",
                error=True,
            )
            raise SatelliteError(
                f"satellite {runtime.alias!r} has no active channel or URL"
            )
        client = self._forward_client(config)
        try:
            response = client.register(json_body={"role": "master"})
        except SatelliteHttpError as exc:
            if exc.error_code == VERSION_MISMATCH:
                message = self.version_mismatch_message(_error_agent_version(exc))
                self.database.set_satellite_status(
                    config.alias, "offline", last_error=message
                )
            raise
        remote_version = str(response.get("agent_version", "") or "")
        if remote_version != self.agent_version:
            message = self.version_mismatch_message(remote_version)
            self.database.set_satellite_status(
                config.alias, "offline", last_error=message
            )
            raise SatelliteError(message)
        platform = str(response.get("platform", "") or "")
        if platform:
            self.database.set_satellite_status(
                config.alias,
                "online",
                platform=platform,
                hostname=str(response.get("hostname", "") or ""),
                agent_version=str(response.get("agent_version", "") or ""),
                branch_info=json.dumps(
                    response.get("branch") or {}, ensure_ascii=False
                ),
            )
        client.request("POST", PATH_JOBS, json_body=runtime.spec.to_json())
        self._mark_running(runtime)
        threading.Thread(
            target=self._forward_poll_loop,
            args=(runtime, client),
            daemon=True,
            name=f"satellite-poll-{runtime.job_id}",
        ).start()

    def _forward_poll_loop(self, runtime: _JobRuntime, client: SatelliteClient) -> None:
        offset = runtime.log_offset
        failures = 0
        while not runtime.done.is_set():
            try:
                payload = client.request(
                    "GET",
                    PATH_JOB.format(job_id=runtime.job_id),
                    timeout=self.timeout,
                )
            except (SatelliteHttpError, OSError, ValueError, http.client.HTTPException) as exc:
                failures += 1
                if failures >= FORWARD_FAILURE_LIMIT:
                    self._fail_job(runtime, f"satellite unreachable: {exc}")
                    return
                time.sleep(min(5.0, failures))
                continue
            failures = 0
            status = str(payload.get("status", ""))
            if status == JOB_RUNNING:
                self._mark_running(runtime)
            data = payload.get("log_data", "")
            if data:
                self._append_log(
                    runtime,
                    int(payload.get("log_offset", offset)),
                    base64.b64decode(data),
                )
                offset = runtime.log_offset
            if status in _TERMINAL:
                self._finish_job(
                    runtime,
                    status,
                    payload.get("exit_code"),
                    payload.get("error_message"),
                )
                return
            time.sleep(self.poll_interval)

    def _cancel_forward(self, runtime: _JobRuntime) -> None:
        try:
            config = self.database.get_satellite(runtime.alias)
            if config is None or not config.url:
                return
            client = self._forward_client(config)
            client.request(
                "POST", PATH_JOB_CANCEL.format(job_id=runtime.job_id)
            )
        except Exception:
            pass

    def _forward_client(self, config: SatelliteConfig) -> SatelliteClient:
        client = self._clients.get(config.alias)
        if client is not None:
            return client

        current = self.database.get_satellite(config.alias)
        expected = ((current.cert_fingerprint if current else "") or "").lower()

        def trust(fingerprint: str) -> bool:
            current = self.database.get_satellite(config.alias)
            known = (current.cert_fingerprint if current else "") or ""
            if config.host_key_policy == "pinned" and not known:
                return False
            if known:
                return hmac.compare_digest(known.lower(), fingerprint.lower())
            self.database.remember_satellite_fingerprint(config.alias, fingerprint)
            return True

        client = SatelliteClient(
            config.url,
            token=config.token,
            alias=MASTER_ALIAS,
            timeout=self.timeout,
            trust=trust,
            version=self.agent_version,
            expected_fingerprint=expected,
        )
        self._clients[config.alias] = client
        return client

    # ------------------------------------------------------------------
    # Job state
    # ------------------------------------------------------------------

    def _mark_running(self, runtime: _JobRuntime) -> None:
        if runtime.status != JOB_PENDING:
            return
        runtime.status = JOB_RUNNING
        self.database.update_satellite_job(
            runtime.job_id, status=JOB_RUNNING, started_time=local_now()
        )

    def _finish_job(
        self,
        runtime: _JobRuntime,
        status: str,
        exit_code: int | None,
        error_message: str | None,
    ) -> None:
        with self._jobs_lock:
            if runtime.status in _TERMINAL:
                return
            runtime.status = status
            runtime.exit_code = exit_code
            runtime.error_message = error_message
        self.database.update_satellite_job(
            runtime.job_id,
            status=status,
            exit_code=exit_code,
            error_message=error_message,
        )
        runtime.done.set()

    def _fail_job(self, runtime: _JobRuntime, message: str) -> None:
        self._finish_job(runtime, JOB_FAILED, 127, message)

    def _append_log(self, runtime: _JobRuntime, offset: int, data: bytes) -> None:
        if not data:
            return
        with self._log_lock:
            if offset < runtime.log_offset:
                data = data[runtime.log_offset - offset :]
                offset = runtime.log_offset
                if not data:
                    return
            runtime.log_file.parent.mkdir(parents=True, exist_ok=True)
            with runtime.log_file.open("ab") as handle:
                if offset > runtime.log_offset:
                    handle.write(b"\n" * (offset - runtime.log_offset))
                handle.write(data)
            runtime.log_offset = offset + len(data)

    # ------------------------------------------------------------------
    # Reverse channel state
    # ------------------------------------------------------------------

    def _get_stream(self, alias: str) -> _StreamState | None:
        with self._streams_lock:
            state = self._streams.get(alias)
            if state is None:
                return None
            if time.monotonic() - state.last_seen > STREAM_STALE_SECONDS:
                return None
            return state

    def _register_stream(self, alias: str) -> _StreamState:
        state = _StreamState(alias=alias)
        with self._streams_lock:
            old = self._streams.get(alias)
            self._streams[alias] = state
        if old is not None:
            old.queue.put(STREAM_CLOSE)
            _log(f"satellite {alias!r} SSE stream connected (replacing previous stream)")
        else:
            _log(f"satellite {alias!r} SSE stream connected")
        return state

    def _drop_stream(self, alias: str, state: _StreamState) -> None:
        with self._streams_lock:
            current = self._streams.get(alias) is state
            if current:
                del self._streams[alias]
        # A superseded stream must not mark a newer connection as offline.
        if current:
            _log(f"satellite {alias!r} SSE stream disconnected", error=True)
            self.database.set_satellite_status(
                alias, "offline", last_error="stream disconnected"
            )

    def _heartbeat(self, alias: str) -> bool:
        with self._streams_lock:
            state = self._streams.get(alias)
            if state is not None:
                state.last_seen = time.monotonic()
        if state is not None:
            self.database.set_satellite_status(alias, "online", last_seen=local_now())
            return True
        return False

    # ------------------------------------------------------------------
    # Monitoring
    # ------------------------------------------------------------------

    def _monitor_loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(10)
            if self._stop.is_set():
                break
            self._check_streams()
            self._check_forward_satellites()
            self._cleanup_jobs()

    @staticmethod
    def _last_seen_age_seconds(last_seen: str | None) -> float | None:
        if not last_seen:
            return None
        try:
            parsed = datetime.fromisoformat(str(last_seen))
        except ValueError:
            return None
        now = datetime.now().astimezone()
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=now.tzinfo)
        return (now - parsed).total_seconds()

    def _check_streams(self) -> None:
        now = time.monotonic()
        stale: list[_StreamState] = []
        with self._streams_lock:
            for alias, state in list(self._streams.items()):
                if now - state.last_seen > STREAM_STALE_SECONDS:
                    stale.append(state)
                    del self._streams[alias]
        for state in stale:
            elapsed = int(now - state.last_seen)
            _log(
                f"satellite {state.alias!r} marked offline: heartbeat timeout "
                f"({elapsed}s without heartbeat)",
                error=True,
            )
            state.queue.put(STREAM_CLOSE)
            self.database.set_satellite_status(
                state.alias, "offline", last_error="heartbeat timeout"
            )
        # Reconcile reverse-only / no-URL satellites that remain marked online in
        # the database without an active SSE stream (for example after a master
        # restart or an abrupt satellite shutdown).
        for config in self.database.list_satellites():
            if config.status != "online":
                continue
            if config.mode != "reverse" and config.url:
                continue
            if self._get_stream(config.alias) is not None:
                continue
            age = self._last_seen_age_seconds(config.last_seen)
            if age is None or age > 15:
                _log(
                    f"satellite {config.alias!r} marked offline: stream disconnected",
                    error=True,
                )
                self.database.set_satellite_status(
                    config.alias, "offline", last_error="stream disconnected"
                )

    def _check_forward_satellites(self) -> None:
        for config in self.database.list_satellites():
            if config.mode == "reverse":
                continue
            if config.mode == "auto" and self._get_stream(config.alias) is not None:
                continue
            if not config.url:
                continue
            self._probe_forward(config)

    def _probe_forward(self, config: SatelliteConfig) -> None:
        try:
            client = self._forward_client(config)
            payload = client.request("GET", PATH_HEALTH, auth=False, timeout=10)
        except Exception as exc:
            self.database.set_satellite_status(
                config.alias, "offline", last_error=str(exc)[:500]
            )
        else:
            remote_version = str(payload.get("version", "") or "")
            if remote_version and remote_version != self.agent_version:
                self.database.set_satellite_status(
                    config.alias,
                    "offline",
                    last_seen=local_now(),
                    last_error=self.version_mismatch_message(remote_version),
                    platform=str(payload.get("platform", "") or ""),
                    hostname=str(payload.get("hostname", "") or ""),
                    agent_version=remote_version,
                )
            else:
                self.database.set_satellite_status(
                    config.alias,
                    "online",
                    last_seen=local_now(),
                    platform=str(payload.get("platform", "") or ""),
                    hostname=str(payload.get("hostname", "") or ""),
                    agent_version=remote_version or self.agent_version,
                )

    def _cleanup_jobs(self) -> None:
        cutoff = time.monotonic() - 3600
        with self._jobs_lock:
            stale = [
                job_id
                for job_id, runtime in self._jobs.items()
                if runtime.status in _TERMINAL and runtime.created < cutoff
            ]
            for job_id in stale:
                del self._jobs[job_id]


# ---------------------------------------------------------------------------
# Flask application (satellite-facing service)
# ---------------------------------------------------------------------------


def create_satellite_master_app(manager: SatelliteManager) -> Flask:
    app = Flask(__name__, template_folder=None, static_folder=None)

    def authenticate() -> None:
        alias = request.headers.get(ALIAS_HEADER, "")
        config = manager.database.get_satellite(alias)
        token = config.token if config is not None else ""
        authenticate_request(
            token=token,
            nonce_store=manager.nonce_store,
            nonce=request.headers.get(NONCE_HEADER, ""),
            alias=alias,
            timestamp=request.headers.get(TIMESTAMP_HEADER, ""),
            method=request.method,
            path=request.path,
            provided=request.headers.get(AUTH_HEADER, ""),
            session_store=manager.session_store,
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
        return manager.rate_limiter.allow(request.remote_addr or "unknown")

    @app.get(PATH_HEALTH)
    def health():
        return jsonify(
            {
                "ok": True,
                "service": "dagrunner-satellite-master",
                "version": manager.agent_version,
                "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        )

    @app.get(PATH_NONCE)
    def nonce():
        if not rate_limit():
            return jsonify({"ok": False, "error": "rate limited"}), 429
        return jsonify({"ok": True, "nonce": manager.nonce_store.issue()})

    @app.post(PATH_REGISTER)
    @require_auth
    def register():
        payload = request.get_json(silent=True) or {}
        alias = request.headers.get(ALIAS_HEADER, "")
        config = manager.database.get_satellite(alias)
        if config is None:
            return jsonify({"ok": False, "error": "unknown satellite"}), 403
        agent_version = str(payload.get("agent_version", "") or "")
        branch_payload = dict(payload.get("branch") or {}) if isinstance(payload.get("branch"), dict) else {}
        if payload.get("code_hash"):
            branch_payload["code_hash"] = str(payload.get("code_hash") or "").strip()
        if agent_version != manager.agent_version:
            message = manager.version_mismatch_message(agent_version)
            _log(f"satellite {alias!r} register rejected: {message}", error=True)
            manager.database.set_satellite_status(
                alias,
                "offline",
                last_seen=local_now(),
                last_error=message,
                platform=str(payload.get("platform", "") or ""),
                hostname=str(payload.get("hostname", "") or ""),
                agent_version=agent_version,
                branch_info=json.dumps(branch_payload, ensure_ascii=False),
            )
            approved = alias in manager._approved_updates
            return jsonify(
                {
                    "ok": False,
                    "error_code": VERSION_MISMATCH,
                    "error": message,
                    "server_version": manager.agent_version,
                    "agent_version": agent_version,
                    "branch": getattr(manager, "branch_config", {"remote": "origin", "name": "main"}),
                    "bundle_available": True,
                    "update_approved": approved,
                }
            ), 409
        manager._approved_updates.pop(alias, None)
        _log(
            f"satellite {alias!r} registered "
            f"(version={agent_version}, host={payload.get('hostname', '')}, "
            f"platform={payload.get('platform', '')})"
        )
        manager.database.set_satellite_status(
            alias,
            "online",
            last_seen=local_now(),
            platform=str(payload.get("platform", "")),
            hostname=str(payload.get("hostname", "")),
            agent_version=str(payload.get("agent_version", "")),
            branch_info=json.dumps(branch_payload, ensure_ascii=False),
        )
        manager.session_store.revoke_alias(alias)
        return jsonify(
            {
                "ok": True,
                "session_token": manager.session_store.create(alias),
                "server_time": datetime.now().astimezone().isoformat(
                    timespec="seconds"
                ),
                "stream_path": PATH_STREAM,
            }
        )

    @app.get(PATH_STREAM)
    @require_auth
    def stream():
        alias = request.headers.get(ALIAS_HEADER, "")
        state = manager._register_stream(alias)
        manager.database.set_satellite_status(alias, "online", last_seen=local_now())

        def generate():
            try:
                # Flush the response status line immediately; otherwise the
                # client waits for the first event before it can even read the
                # headers, which looks like a connection timeout.
                yield sse_event(SSE_EVENT_PING, {"ts": int(time.time())})
                while True:
                    try:
                        frame = state.queue.get(timeout=5)
                    except queue.Empty:
                        frame = sse_event(
                            SSE_EVENT_PING, {"ts": int(time.time())}
                        )
                    else:
                        if frame is STREAM_CLOSE:
                            return
                    yield frame
            finally:
                manager._drop_stream(alias, state)

        return Response(
            generate(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post(PATH_HEARTBEAT)
    @require_auth
    def heartbeat():
        alias = request.headers.get(ALIAS_HEADER, "")
        active = manager._heartbeat(alias)
        if not active:
            _log(
                f"satellite {alias!r} heartbeat received with no active stream; requesting reconnect",
                error=True,
            )
            return jsonify({"ok": False, "stream_active": False})
        return jsonify({"ok": True, "stream_active": True})

    @app.post(f"{ROUTE_JOB}/chunks")
    @require_auth
    def job_chunks(job_id: str):
        payload = request.get_json(silent=True) or {}
        with manager._jobs_lock:
            runtime = manager._jobs.get(job_id)
        if runtime is None:
            return jsonify({"ok": False, "error": "unknown job"}), 404
        data = payload.get("data", "")
        if data:
            manager._append_log(
                runtime, int(payload.get("offset", runtime.log_offset)),
                base64.b64decode(data),
            )
        return jsonify({"ok": True, "offset": runtime.log_offset})

    @app.post(f"{ROUTE_JOB}/result")
    @require_auth
    def job_result(job_id: str):
        payload = request.get_json(silent=True) or {}
        with manager._jobs_lock:
            runtime = manager._jobs.get(job_id)
        if runtime is None:
            return jsonify({"ok": False, "error": "unknown job"}), 404
        status = str(payload.get("status", JOB_FAILED))
        if status not in _TERMINAL:
            status = JOB_FAILED
        manager._finish_job(
            runtime,
            status,
            payload.get("exit_code"),
            payload.get("error_message"),
        )
        return jsonify({"ok": True})

    @app.post(f"{ROUTE_JOB}/cancel_ack")
    @require_auth
    def job_cancel_ack(job_id: str):
        with manager._jobs_lock:
            runtime = manager._jobs.get(job_id)
        if runtime is not None:
            runtime.cancel_requested = True
        return jsonify({"ok": True})

    @app.post(PATH_UPDATE_REPORT)
    @require_auth
    def update_report():
        alias = request.headers.get(ALIAS_HEADER, "")
        payload = request.get_json(silent=True) or {}
        return jsonify(manager.report_update(alias, payload))

    @app.post(PATH_CODE_HASH)
    @require_auth
    def code_hash_report():
        alias = request.headers.get(ALIAS_HEADER, "")
        payload = request.get_json(silent=True) or {}
        return jsonify(manager.report_code_hash(alias, payload))

    @app.get(PATH_UPDATE_BUNDLE)
    @require_auth
    def update_bundle_download():
        try:
            bundle = manager.get_update_bundle()
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"failed to prepare update bundle: {exc}"}), 500
        bundle_path = Path(str(bundle["path"]))
        if not bundle_path.is_file():
            return jsonify({"ok": False, "error": "update bundle not found"}), 404

        def stream_file():
            with bundle_path.open("rb") as handle:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    yield chunk

        return Response(
            stream_file(),
            mimetype="application/zip",
            headers={
                "Content-Disposition": "attachment; filename=dagrunner-bundle.zip",
                BUNDLE_SHA256_HEADER: str(bundle.get("sha256") or ""),
                BUNDLE_VERSION_HEADER: str(bundle.get("version") or ""),
                BUNDLE_GIT_SHA_HEADER: str(bundle.get("git_sha") or ""),
            },
        )

    return app
