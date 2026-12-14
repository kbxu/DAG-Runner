"""HTTP client for calling the DAG Runner master service with a Bearer API token."""
from __future__ import annotations

from collections.abc import Callable
import json
import secrets
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


TransportFn = Callable[
    [str, str, dict[str, str], bytes | None],
    tuple[int, str, bytes],
]


class DagRunnerClientError(RuntimeError):
    """Raised when the DAG Runner HTTP API returns an error or cannot be reached."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        payload: object = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


def _encode_multipart(
    fields: dict[str, str],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "application/yaml",
) -> tuple[str, bytes]:
    boundary = f"----dagr-{secrets.token_hex(12)}"
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
        )
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")
    safe_name = filename.replace('"', "_")
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        (
            f'Content-Disposition: form-data; name="{file_field}"; '
            f'filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


class DagRunnerClient:
    """Thin HTTP client for DAG Runner's master API.

    All operations go through the running master service so workflow locks,
    APScheduler schedules, satellite channels and per-workflow RBAC stay intact.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:7119",
        *,
        token: str = "",
        timeout: float = 30.0,
        language: str = "zh-CN",
        transport: TransportFn | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.timeout = float(timeout)
        self.language = language
        self._transport = transport

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain;q=0.9",
            "X-DAGRunner-Language": self.language,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, object] | None = None,
        json_body: object | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
    ) -> tuple[int, str, bytes]:
        if query:
            filtered = {
                k: v for k, v in query.items() if v is not None and str(v) != ""
            }
            if filtered:
                path = f"{path}?{urlencode(filtered)}"

        extra_headers: dict[str, str] = {}
        body: bytes | None = raw_body
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            extra_headers["Content-Type"] = "application/json; charset=utf-8"
        elif content_type:
            extra_headers["Content-Type"] = content_type

        headers = self._headers(extra_headers)
        if self._transport is not None:
            return self._transport(method, path, headers, body)

        url = f"{self.base_url}{path}"
        req = Request(url, data=body, headers=headers, method=method)
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                return (
                    int(resp.status),
                    resp.headers.get("Content-Type", ""),
                    resp.read(),
                )
        except HTTPError as exc:
            return (
                int(exc.code),
                exc.headers.get("Content-Type", "") if exc.headers else "",
                exc.read(),
            )
        except URLError as exc:
            raise DagRunnerClientError(
                f"无法连接 DAG Runner 服务 ({self.base_url}): {exc.reason}"
            ) from exc
        except OSError as exc:
            raise DagRunnerClientError(
                f"请求 DAG Runner 服务失败 ({self.base_url}): {exc}"
            ) from exc

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, object] | None = None,
        json_body: object | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
    ):
        status, resp_type, data = self._raw_request(
            method,
            path,
            query=query,
            json_body=json_body,
            raw_body=raw_body,
            content_type=content_type,
        )
        text = data.decode("utf-8", errors="replace")
        parsed = None
        if "json" in resp_type.lower() or text.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
        if status >= 400:
            message = (
                parsed.get("error")
                if isinstance(parsed, dict) and parsed.get("error")
                else text.strip() or f"HTTP {status}"
            )
            raise DagRunnerClientError(
                str(message), status_code=status, payload=parsed
            )
        if parsed is None:
            raise DagRunnerClientError(
                f"接口返回了非 JSON 响应 (HTTP {status})", status_code=status
            )
        return parsed

    def _request_text(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, object] | None = None,
    ) -> str:
        status, resp_type, data = self._raw_request(method, path, query=query)
        text = data.decode("utf-8", errors="replace")
        if status >= 400:
            message = text.strip() or f"HTTP {status}"
            if "json" in resp_type.lower() or text.lstrip().startswith("{"):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict) and parsed.get("error"):
                        message = str(parsed["error"])
                except ValueError:
                    pass
            raise DagRunnerClientError(message, status_code=status)
        return text

    # ------------------------------------------------------------------
    # Read-only / observability endpoints
    # ------------------------------------------------------------------

    def health(self) -> dict:
        return self._request_json("GET", "/health")

    def system_overview(self) -> dict:
        return self._request_json("GET", "/api/system/overview")

    def list_satellites(self) -> dict:
        return self._request_json("GET", "/api/satellites")

    def list_workflows(self) -> dict:
        return self._request_json("GET", "/api/workflows")

    def get_workflow_yaml(self, workflow_name: str) -> str:
        return self._request_text(
            "GET", f"/api/workflows/{quote(workflow_name, safe='')}/yaml"
        )

    def get_workflow_view(self, workflow_name: str) -> dict:
        return self._request_json(
            "GET", f"/api/workflows/{quote(workflow_name, safe='')}/view"
        )

    def list_runs(
        self,
        *,
        workflow: str = "",
        status: str = "",
        trigger: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        return self._request_json(
            "GET",
            "/api/runs",
            query={
                "workflow": workflow,
                "status": status.upper() if status else "",
                "trigger": trigger.lower() if trigger else "",
                "page": max(1, int(page)),
                "page_size": min(max(1, int(page_size)), 20),
            },
        )

    def get_run_detail(self, run_id: str) -> dict:
        return self._request_json("GET", f"/api/runs/{quote(run_id, safe='')}")

    def get_task_log(
        self,
        run_id: str,
        task_name: str,
        *,
        tail_lines: int = 200,
        keyword: str = "",
        max_chars: int = 20000,
    ) -> dict:
        raw_text = self._request_text(
            "GET",
            f"/api/runs/{quote(run_id, safe='')}/tasks/{quote(task_name, safe='')}/log",
        )
        all_lines = raw_text.splitlines()
        total_lines = len(all_lines)

        matched_lines = all_lines
        if keyword:
            needle = keyword.lower()
            matched_lines = [line for line in all_lines if needle in line.lower()]

        limit = max(1, min(int(tail_lines), 2000))
        truncated = len(matched_lines) > limit
        selected = matched_lines[-limit:] if truncated else matched_lines
        content = "\n".join(selected)

        char_limit = max(500, min(int(max_chars), 100000))
        if len(content) > char_limit:
            content = "...(truncated)...\n" + content[-char_limit:]
            truncated = True

        return {
            "run_id": run_id,
            "task_name": task_name,
            "total_lines": total_lines,
            "matched_lines": len(matched_lines),
            "returned_lines": len(selected),
            "truncated": truncated,
            "content": content,
        }

    # ------------------------------------------------------------------
    # Execution / operational endpoints
    # ------------------------------------------------------------------

    def run_workflow(
        self,
        workflow_name: str,
        *,
        from_task: str | None = None,
        only_task: bool = False,
    ) -> dict:
        payload: dict[str, object] = {}
        if from_task:
            payload["from_task"] = from_task
        if only_task:
            payload["only_task"] = True
        return self._request_json(
            "POST",
            f"/api/workflows/{quote(workflow_name, safe='')}/run",
            json_body=payload,
        )

    def stop_run(self, run_id: str) -> dict:
        return self._request_json(
            "POST", f"/api/runs/{quote(run_id, safe='')}/stop", json_body={}
        )

    def resume_run(self, run_id: str) -> dict:
        return self._request_json(
            "POST", f"/api/runs/{quote(run_id, safe='')}/resume", json_body={}
        )

    def rerun_run(self, run_id: str) -> dict:
        return self._request_json(
            "POST", f"/api/runs/{quote(run_id, safe='')}/rerun", json_body={}
        )

    # ------------------------------------------------------------------
    # Authoring / validation / scheduling endpoints
    # ------------------------------------------------------------------

    def validate_workflow_yaml(
        self, definition: str, *, workflow_name: str | None = None
    ) -> dict:
        payload: dict[str, object] = {"definition": definition}
        if workflow_name:
            payload["workflow_name"] = workflow_name
        return self._request_json(
            "POST", "/api/workflows/editor-preview", json_body=payload
        )

    def save_workflow(
        self,
        workflow_name: str,
        definition: str,
        *,
        name: str = "",
        runner: str | None = None,
    ) -> dict:
        payload: dict[str, object] = {"definition": definition}
        if name:
            payload["name"] = name
        if runner is not None:
            payload["runner"] = runner
        return self._request_json(
            "PUT",
            f"/api/workflows/{quote(workflow_name, safe='')}",
            json_body=payload,
        )

    def create_workflow(
        self,
        definition: str,
        *,
        filename: str = "workflow.yaml",
        name: str = "",
        runner: str = "local",
        workflow_id: str | None = None,
    ) -> dict:
        fields: dict[str, str] = {"runner": runner or "local"}
        if name:
            fields["name"] = name
        if workflow_id:
            fields["workflow_id"] = workflow_id
        content_type, body = _encode_multipart(
            fields,
            file_field="file",
            filename=filename or "workflow.yaml",
            file_bytes=definition.encode("utf-8"),
        )
        return self._request_json(
            "POST",
            "/api/workflows/import",
            raw_body=body,
            content_type=content_type,
        )

    def set_workflow_schedule(
        self,
        workflow_name: str,
        *,
        crons: list[str],
        timezone: str = "Asia/Shanghai",
        enabled: bool = False,
    ) -> dict:
        return self._request_json(
            "PUT",
            f"/api/workflows/{quote(workflow_name, safe='')}/schedule",
            json_body={
                "crons": crons,
                "timezone": timezone,
                "enabled": bool(enabled),
            },
        )

    def convert_crontab(self, line: str) -> dict:
        return self._request_json(
            "POST",
            "/api/workflows/crontab-preview",
            json_body={"line": line},
        )
