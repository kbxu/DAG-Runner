from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from dagrunner.database import StateDatabase
from dagrunner.mcp.client import DagRunnerClient, DagRunnerClientError
from dagrunner.mcp.server import create_mcp_server
from dagrunner.server.accounts import AccountService
from dagrunner.server.auth import (
    AuthService,
    main as auth_main,
    store_password,
)
from dagrunner.server.webapp import create_app


ADMIN_PASSWORD = "admin-password-1234"
USER_PASSWORD = "agent-password-1234"


def _sample_yaml(name: str, cmd: str = "echo hello-mcp") -> str:
    return (
        f"description: {name}\n"
        "tasks:\n"
        "  step_one:\n"
        f"    command: {cmd}\n"
    )


def _flask_transport(flask_client):
    """Adapt Flask's test client into DagRunnerClient's transport callable."""

    def _send(
        method: str, path: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, str, bytes]:
        resp = flask_client.open(
            path,
            method=method,
            headers=headers,
            data=body,
        )
        return resp.status_code, resp.headers.get("Content-Type", ""), resp.get_data()

    return _send


class ApiTokenAndMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        root = Path(self._tmp.name)
        self.db_path = root / "scheduler.db"
        self.logs_path = root / "logs"
        self.app = create_app(
            database_config=self.db_path,
            state_dir=root,
            logs_path=self.logs_path,
        )
        self.database: StateDatabase = self.app.extensions["state_database"]
        self.auth: AuthService = self.app.extensions["auth_service"]
        self.accounts: AccountService = self.app.extensions["account_service"]
        self.schedules = self.app.extensions["schedule_service"]
        self.executions = self.app.extensions["execution_service"]

        store_password(self.database, "admin", ADMIN_PASSWORD)
        self.wf_one = self.database.create_workflow(
            "Pipeline One", _sample_yaml("Pipeline One", "echo line1 && echo target-line && echo line3")
        )["workflow_key"]
        self.wf_two = self.database.create_workflow(
            "Pipeline Two", _sample_yaml("Pipeline Two", "echo two")
        )["workflow_key"]
        self.app.extensions["workflow_registry"].refresh()

        self.flask_client = self.app.test_client()

    def tearDown(self) -> None:
        self.executions.cancel_all()
        deadline = time.monotonic() + 5.0
        while self.executions.active_run_ids() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.schedules.shutdown()
        self._tmp.cleanup()

    def _client_for(self, token: str) -> DagRunnerClient:
        return DagRunnerClient(
            "http://test.local",
            token=token,
            transport=_flask_transport(self.flask_client),
        )

    def test_bearer_token_lifecycle_and_rbac(self) -> None:
        store_password(self.database, "agent_ro", USER_PASSWORD, unrestricted=False)
        self.accounts.set_grants("agent_ro", {self.wf_one: "read"})
        issued = self.auth.create_api_token("agent_ro", name="mcp-ro")

        ro_client = self._client_for(issued["token"])
        listed = ro_client.list_workflows()
        keys = [item["name"] for item in listed["workflows"]]
        self.assertEqual(keys, [self.wf_one])

        # Read-only agent cannot trigger execution
        with self.assertRaises(DagRunnerClientError) as ctx:
            ro_client.run_workflow(self.wf_one)
        self.assertEqual(ctx.exception.status_code, 403)

        # Invisible workflow returns 404
        with self.assertRaises(DagRunnerClientError) as ctx:
            ro_client.get_workflow_yaml(self.wf_two)
        self.assertEqual(ctx.exception.status_code, 404)

        # Revoking token immediately blocks access
        self.assertTrue(self.auth.revoke_api_token(issued["token_id"]))
        with self.assertRaises(DagRunnerClientError) as ctx:
            ro_client.list_workflows()
        self.assertEqual(ctx.exception.status_code, 401)

    def test_expired_and_disabled_user_tokens_rejected(self) -> None:
        store_password(self.database, "agent_tmp", USER_PASSWORD, unrestricted=False)
        self.accounts.set_grants("agent_tmp", {self.wf_one: "read"})
        issued = self.auth.create_api_token("agent_tmp", name="temp")
        client = self._client_for(issued["token"])
        self.assertEqual(len(client.list_workflows()["workflows"]), 1)

        # Disable user -> token stops working immediately
        self.database.set_user_enabled("agent_tmp", False)
        with self.assertRaises(DagRunnerClientError) as ctx:
            client.list_workflows()
        self.assertEqual(ctx.exception.status_code, 401)

        # Expired token -> rejected
        self.database.set_user_enabled("agent_tmp", True)
        past = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(
            timespec="seconds"
        )
        self.database.create_api_token(
            "tok_expired",
            "0" * 64,
            "agent_tmp",
            name="expired",
            expires_at=past,
        )
        # Create via service then force past expiry
        issued2 = self.auth.create_api_token("agent_tmp", expires_days=1)
        with self.database.connect() as conn:
            conn.execute(
                "UPDATE api_tokens SET expires_at = ? WHERE token_id = ?",
                (past, issued2["token_id"]),
            )
        with self.assertRaises(DagRunnerClientError) as ctx:
            self._client_for(issued2["token"]).list_workflows()
        self.assertEqual(ctx.exception.status_code, 401)

    def test_auth_cli_token_commands(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = auth_main(
                [
                    "--db",
                    str(self.db_path),
                    "--username",
                    "admin",
                    "--create-token",
                    "--token-name",
                    "cli-test",
                ]
            )
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("token_id: tok_", out)
        self.assertIn("token: dagr_", out)

        token_id = [
            line.split(": ", 1)[1].strip()
            for line in out.splitlines()
            if line.startswith("token_id: ")
        ][0]

        list_buf = io.StringIO()
        with patch("sys.stdout", list_buf):
            rc = auth_main(["--db", str(self.db_path), "--list-tokens"])
        self.assertEqual(rc, 0)
        self.assertIn(token_id, list_buf.getvalue())
        self.assertIn("cli-test", list_buf.getvalue())

        rev_buf = io.StringIO()
        with patch("sys.stdout", rev_buf):
            rc = auth_main(
                ["--db", str(self.db_path), "--revoke-token", token_id]
            )
        self.assertEqual(rc, 0)
        self.assertIn(token_id, rev_buf.getvalue())

    def test_client_run_and_log_truncation(self) -> None:
        issued = self.auth.create_api_token("admin", name="mcp-admin")
        client = self._client_for(issued["token"])

        started = client.run_workflow(self.wf_one)
        self.assertTrue(started["ok"])
        run_id = started["run_id"]

        # Wait for the tiny echo workflow to start and finish
        deadline = time.monotonic() + 10.0
        detail = None
        while time.monotonic() < deadline:
            try:
                detail = client.get_run_detail(run_id)
            except DagRunnerClientError:
                time.sleep(0.05)
                continue
            if detail["run"]["status"] != "RUNNING":
                break
            time.sleep(0.1)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["run"]["status"], "SUCCESS")

        # Check keyword filter and tail_lines
        log_filtered = client.get_task_log(
            run_id, "step_one", tail_lines=10, keyword="target-line"
        )
        self.assertIn("target-line", log_filtered["content"])
        self.assertGreaterEqual(log_filtered["returned_lines"], 1)
        self.assertLess(log_filtered["returned_lines"], log_filtered["total_lines"])
        for line in log_filtered["content"].splitlines():
            self.assertIn("target-line", line.lower())

        log_tail = client.get_task_log(run_id, "step_one", tail_lines=1)
        self.assertEqual(log_tail["returned_lines"], 1)
        self.assertTrue(log_tail["truncated"])

    def test_client_authoring_and_schedule(self) -> None:
        issued = self.auth.create_api_token("admin", name="mcp-admin")
        client = self._client_for(issued["token"])

        preview = client.validate_workflow_yaml(_sample_yaml("Draft"))
        self.assertIn("tasks", preview)

        created = client.create_workflow(_sample_yaml("Created By Agent"), name="Created By Agent")
        self.assertTrue(created["ok"])
        new_id = created["id"]

        saved = client.save_workflow(new_id, _sample_yaml("Updated By Agent"))
        self.assertTrue(saved["ok"])

        sched = client.set_workflow_schedule(
            new_id, crons=["0 9 * * *"], timezone="Asia/Shanghai", enabled=True
        )
        self.assertTrue(sched["ok"])
        self.assertIsNotNone(sched["next_run_time"])

        converted = client.convert_crontab("30 8 * * 1-5 echo hi")
        self.assertIn("definition", converted)

    def test_mcp_server_tool_registration_and_execution(self) -> None:
        issued = self.auth.create_api_token("admin", name="mcp-server")
        client = self._client_for(issued["token"])

        # Default: allow_write=False hides mutating tools
        mcp_ro, _ = create_mcp_server(client, allow_write=False)
        ro_tools = {t.name for t in asyncio.run(mcp_ro.list_tools())}
        self.assertIn("list_workflows", ro_tools)
        self.assertIn("get_run_detail", ro_tools)
        self.assertIn("get_task_log", ro_tools)
        self.assertIn("run_workflow", ro_tools)
        self.assertNotIn("save_workflow", ro_tools)
        self.assertNotIn("create_workflow", ro_tools)
        self.assertNotIn("set_workflow_schedule", ro_tools)

        # allow_write=True exposes authoring tools
        mcp_rw, _ = create_mcp_server(client, allow_write=True)
        rw_tools = {t.name for t in asyncio.run(mcp_rw.list_tools())}
        self.assertIn("save_workflow", rw_tools)
        self.assertIn("create_workflow", rw_tools)
        self.assertIn("set_workflow_schedule", rw_tools)

        # Invoke tools through the MCP server directly
        raw_res = asyncio.run(mcp_ro.call_tool("list_workflows", {}))
        # mcp v2 returns CallToolResult or (content, structured); extract text cleanly
        if isinstance(raw_res, tuple):
            content_list = raw_res[0]
        elif hasattr(raw_res, "content"):
            content_list = raw_res.content
        else:
            content_list = raw_res
        text = content_list[0].text
        parsed = json.loads(text)
        self.assertEqual(parsed["count"], 2)

        # Invoke prompt
        prompt_res = asyncio.run(
            mcp_ro.get_prompt("diagnose_failed_run", {"run_id": "run_123"})
        )
        self.assertTrue(len(prompt_res.messages) >= 1)
        self.assertIn("run_123", prompt_res.messages[0].content.text)


if __name__ == "__main__":
    unittest.main()
