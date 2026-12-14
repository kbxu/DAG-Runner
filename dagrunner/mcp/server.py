"""MCP server exposing DAG Runner capabilities to AI agents."""
from __future__ import annotations

import argparse
import os
from typing import Any

from .client import DagRunnerClient, DagRunnerClientError


DEFAULT_INSTRUCTIONS = (
    "You are connected to a DAG Runner workflow scheduler via MCP. "
    "Use read-only tools (list_workflows, get_workflow, list_runs, get_run_detail, "
    "get_task_log, get_system_health) to inspect workflows and troubleshoot failures. "
    "run_workflow, resume_run, and rerun_run are asynchronous and return a run_id immediately; "
    "poll get_run_detail to check progress instead of assuming completion. "
    "Before saving workflow YAML, always call validate_workflow_yaml first."
)


def _import_mcp_server_class():
    """Import MCPServer (mcp>=2) or FastMCP (mcp 1.x)."""
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer, 2
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP

            return FastMCP, 1
        except ImportError as exc:
            raise RuntimeError(
                "未安装可选依赖 mcp。请先执行: python -m pip install 'mcp>=1.0'"
            ) from exc


def create_mcp_server(
    client: DagRunnerClient,
    *,
    allow_write: bool = False,
    host: str = "127.0.0.1",
    port: int = 7121,
):
    """Build an MCP server bound to ``client``.

    When ``allow_write`` is False (the default), workflow-mutating tools
    (create/save/schedule) are not registered so an agent cannot modify
    arbitrary shell commands without explicit opt-in.
    """
    server_cls, major = _import_mcp_server_class()
    if major >= 2:
        mcp = server_cls(name="dag-runner", instructions=DEFAULT_INSTRUCTIONS)
    else:
        mcp = server_cls(
            "dag-runner",
            instructions=DEFAULT_INSTRUCTIONS,
            host=host,
            port=port,
        )

    # ------------------------------------------------------------------
    # Read-only & observability tools
    # ------------------------------------------------------------------

    @mcp.tool()
    def get_system_health() -> dict[str, Any]:
        """Check DAG Runner master health, system overview, and satellite node status."""
        result: dict[str, Any] = {"health": client.health()}
        try:
            result["overview"] = client.system_overview()
        except DagRunnerClientError as exc:
            result["overview_error"] = str(exc)
        try:
            sat_payload = client.list_satellites()
            # Only expose safe operational fields (never tokens/secrets).
            satellites = [
                {
                    "alias": s.get("alias"),
                    "name": s.get("name"),
                    "mode": s.get("mode"),
                    "status": s.get("status"),
                    "platform": s.get("platform"),
                    "hostname": s.get("hostname"),
                    "last_seen": s.get("last_seen"),
                    "last_error": s.get("last_error"),
                }
                for s in sat_payload.get("satellites", [])
            ]
            result["satellites"] = {
                "enabled": bool(sat_payload.get("enabled")),
                "items": satellites,
            }
        except DagRunnerClientError as exc:
            if exc.status_code != 403:
                result["satellites_error"] = str(exc)
        return result

    @mcp.tool()
    def list_workflows() -> dict[str, Any]:
        """List workflows visible to the current API token, including schedule and latest run status."""
        data = client.list_workflows()
        workflows = data.get("workflows", []) if isinstance(data, dict) else data
        summary = []
        for item in workflows:
            schedule = item.get("schedule") or {}
            latest = item.get("latest_run") or {}
            summary.append(
                {
                    "id": item.get("name"),
                    "description": item.get("description") or item.get("display_name"),
                    "runner": item.get("runner") or "local",
                    "task_count": item.get("task_count"),
                    "schedule_enabled": bool(schedule.get("enabled")),
                    "crons": schedule.get("crons") or [],
                    "next_run_time": schedule.get("next_run_time"),
                    "latest_run_id": latest.get("run_id"),
                    "latest_status": latest.get("status"),
                    "latest_start_time": latest.get("start_time"),
                }
            )
        return {"count": len(summary), "workflows": summary}

    @mcp.tool()
    def get_workflow(workflow_name: str) -> dict[str, Any]:
        """Get a workflow's YAML definition and parsed DAG task overview."""
        yaml_text = client.get_workflow_yaml(workflow_name)
        view = client.get_workflow_view(workflow_name)
        return {
            "workflow_name": workflow_name,
            "description": view.get("description") or view.get("name"),
            "runner": view.get("runner") or "local",
            "tasks": view.get("tasks") or [],
            "yaml": yaml_text,
        }

    @mcp.tool()
    def list_runs(
        workflow: str = "",
        status: str = "",
        trigger: str = "",
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        """Search workflow execution history.

        Args:
            workflow: Optional workflow ID or description substring filter.
            status: Optional status filter: RUNNING, SUCCESS, or FAILED.
            trigger: Optional trigger filter: manual, schedule, rerun, or resume.
            page: 1-based page number.
            page_size: Number of items per page (1..20).
        """
        data = client.list_runs(
            workflow=workflow,
            status=status,
            trigger=trigger,
            page=page,
            page_size=page_size,
        )
        return {
            "pagination": data.get("pagination"),
            "runs": data.get("runs", []),
        }

    @mcp.tool()
    def get_run_detail(run_id: str) -> dict[str, Any]:
        """Get detailed status, timings, exit codes, and errors for every task in a workflow run."""
        data = client.get_run_detail(run_id)
        run = data.get("run") or {}
        tasks = [
            {
                "task_name": t.get("task_name"),
                "description": t.get("task_description"),
                "status": t.get("status"),
                "runner": t.get("runner"),
                "exit_code": t.get("exit_code"),
                "start_time": t.get("start_time"),
                "end_time": t.get("end_time"),
                "error_message": t.get("error_message"),
                "skip_kind": t.get("skip_kind"),
                "handled_by": t.get("handled_by"),
                "has_log": bool(t.get("log_file")),
            }
            for t in data.get("tasks", [])
        ]
        return {"run": run, "tasks": tasks}

    @mcp.tool()
    def get_task_log(
        run_id: str,
        task_name: str,
        tail_lines: int = 200,
        keyword: str = "",
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        """Read a task's execution log with automatic tail truncation to avoid overflowing context.

        Args:
            run_id: The workflow run ID.
            task_name: The task node ID inside the workflow.
            tail_lines: Return at most this many trailing lines (default 200, max 2000).
            keyword: Optional case-insensitive substring filter applied before taking tail_lines.
            max_chars: Maximum character length of returned log content (default 20000).
        """
        return client.get_task_log(
            run_id,
            task_name,
            tail_lines=tail_lines,
            keyword=keyword,
            max_chars=max_chars,
        )

    @mcp.tool()
    def validate_workflow_yaml(
        definition: str,
        workflow_name: str = "",
    ) -> dict[str, Any]:
        """Validate a workflow YAML definition (syntax, DAG cycles, crons) without saving it."""
        return client.validate_workflow_yaml(
            definition, workflow_name=workflow_name or None
        )

    @mcp.tool()
    def convert_crontab(line: str) -> dict[str, Any]:
        """Convert a single crontab line into a reviewable DAG Runner workflow YAML draft."""
        return client.convert_crontab(line)

    # ------------------------------------------------------------------
    # Execution & troubleshooting tools
    # ------------------------------------------------------------------

    @mcp.tool()
    def run_workflow(
        workflow_name: str,
        from_task: str = "",
        only_task: bool = False,
    ) -> dict[str, Any]:
        """Trigger a workflow run asynchronously and return its run_id immediately.

        Args:
            workflow_name: Target workflow ID.
            from_task: Optional task ID to start from (requires edit permission on the workflow).
            only_task: When true with from_task, execute only that single task.
        """
        return client.run_workflow(
            workflow_name,
            from_task=from_task or None,
            only_task=only_task,
        )

    @mcp.tool()
    def stop_run(run_id: str) -> dict[str, Any]:
        """Stop an active (RUNNING) workflow run."""
        return client.stop_run(run_id)

    @mcp.tool()
    def resume_run(run_id: str) -> dict[str, Any]:
        """Resume a failed run, reusing previously succeeded tasks and re-running failed/downstream tasks."""
        return client.resume_run(run_id)

    @mcp.tool()
    def rerun_run(run_id: str) -> dict[str, Any]:
        """Rerun an entire workflow based on a previous run_id."""
        return client.rerun_run(run_id)

    # ------------------------------------------------------------------
    # Write / authoring tools (opt-in via --allow-write)
    # ------------------------------------------------------------------

    if allow_write:

        @mcp.tool()
        def create_workflow(
            definition: str,
            name: str = "",
            runner: str = "local",
            filename: str = "workflow.yaml",
        ) -> dict[str, Any]:
            """Create a new workflow from YAML. Always call validate_workflow_yaml before creating."""
            return client.create_workflow(
                definition,
                filename=filename,
                name=name,
                runner=runner,
            )

        @mcp.tool()
        def save_workflow(
            workflow_name: str,
            definition: str,
            name: str = "",
            runner: str = "",
        ) -> dict[str, Any]:
            """Update an existing workflow's YAML definition.

            Note: DAG Runner rejects edits while a workflow is running or its schedule is enabled.
            """
            return client.save_workflow(
                workflow_name,
                definition,
                name=name,
                runner=runner if runner else None,
            )

        @mcp.tool()
        def set_workflow_schedule(
            workflow_name: str,
            crons: list[str],
            timezone: str = "Asia/Shanghai",
            enabled: bool = False,
        ) -> dict[str, Any]:
            """Configure or enable/disable the cron schedule for a workflow."""
            return client.set_workflow_schedule(
                workflow_name,
                crons=crons,
                timezone=timezone,
                enabled=enabled,
            )

    # ------------------------------------------------------------------
    # Resources & Prompts
    # ------------------------------------------------------------------

    @mcp.resource(
        "dagrunner://workflows/{workflow_name}/yaml",
        mime_type="application/yaml",
    )
    def workflow_yaml_resource(workflow_name: str) -> str:
        """Read a workflow's raw YAML definition as an MCP resource."""
        return client.get_workflow_yaml(workflow_name)

    @mcp.prompt()
    def diagnose_failed_run(run_id: str) -> str:
        """Guide the agent through diagnosing a failed DAG Runner execution."""
        return (
            f"请排查 DAG Runner 运行记录 `{run_id}` 的失败原因：\n"
            f"1. 调用 `get_run_detail(run_id='{run_id}')` 定位状态为 FAILED 的任务节点及其 exit_code / error_message；\n"
            f"2. 对每个失败节点调用 `get_task_log(run_id='{run_id}', task_name=..., tail_lines=200)` 读取末尾日志；\n"
            f"3. 调用 `get_workflow` 查看对应工作流的 YAML 命令与依赖关系；\n"
            f"4. 总结根因、给出修复建议，并说明修复后是否可通过 `resume_run('{run_id}')` 续跑。"
        )

    return mcp, major


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the DAG Runner Model Context Protocol (MCP) server"
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("DAGR_URL", "http://127.0.0.1:7119"),
        help="DAG Runner master URL (env: DAGR_URL, default: http://127.0.0.1:7119)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("DAGR_TOKEN", ""),
        help="Bearer API token created via 'python -m dagrunner.server.auth --create-token' (env: DAGR_TOKEN)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("DAGR_TIMEOUT", "30")),
        help="HTTP request timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--language",
        default=os.environ.get("DAGR_LANGUAGE", "zh-CN"),
        choices=("zh-CN", "en"),
        help="Preferred API error language (default: zh-CN)",
    )
    parser.add_argument(
        "--allow-write",
        action="store_true",
        default=os.environ.get("DAGR_ALLOW_WRITE", "").strip().lower()
        in {"1", "true", "yes"},
        help="Enable workflow authoring/scheduling tools (disabled by default for safety)",
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=("stdio", "streamable-http", "sse"),
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for HTTP/SSE transports (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=7121,
        help="Bind port for HTTP/SSE transports (default: 7121)",
    )
    args = parser.parse_args(argv)

    client = DagRunnerClient(
        args.url,
        token=args.token,
        timeout=args.timeout,
        language=args.language,
    )
    try:
        mcp, major = create_mcp_server(
            client,
            allow_write=args.allow_write,
            host=args.host,
            port=args.port,
        )
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    elif major >= 2:
        mcp.run(transport=args.transport, host=args.host, port=args.port)
    else:
        mcp.run(transport=args.transport)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
