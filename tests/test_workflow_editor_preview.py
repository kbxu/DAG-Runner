from __future__ import annotations

import unittest

from dagrunner.tools.workflow_editor import (
    draft_preview_definition,
    merge_model,
    preview_definition,
)
from dagrunner.workflow import WorkflowError


BASE_YAML = """name: demo
tasks:
  t_a:
    description: 上游任务
    type: command
    command: echo a
    depends: []
  t_cond:
    description: 条件判断
    type: condition
    depends:
      - t_a
    condition:
      relation: AND
      groups:
        - relation: AND
          items:
            - task: t_a
              status: SUCCESS
    success:
      - t_ok
    failure:
      - t_fail
  t_ok:
    description: 成立分支
    type: command
    command: echo ok
    depends:
      - t_cond
  t_fail:
    description: 不成立分支
    type: command
    command: echo fail
    depends:
      - t_cond
"""


class WorkflowEditorDraftPreviewTests(unittest.TestCase):
    def test_condition_without_depends_keeps_draft_nodes(self) -> None:
        model = {
            "setup": "",
            "runner": "local",
            "tasks": [
                {
                    "name": "t_a",
                    "description": "上游任务",
                    "type": "command",
                    "enabled": True,
                    "depends": [],
                    "command": "echo a",
                    "conditionRelation": "AND",
                    "success": [],
                    "failure": [],
                },
                {
                    "name": "t_cond",
                    "description": "条件判断",
                    "type": "condition",
                    "enabled": True,
                    "depends": [],
                    "command": "",
                    "conditionRelation": "AND",
                    "success": ["t_ok"],
                    "failure": ["t_fail"],
                },
                {
                    "name": "t_ok",
                    "description": "成立分支",
                    "type": "command",
                    "enabled": True,
                    "depends": ["t_cond"],
                    "command": "echo ok",
                    "conditionRelation": "AND",
                    "success": [],
                    "failure": [],
                },
                {
                    "name": "t_fail",
                    "description": "不成立分支",
                    "type": "command",
                    "enabled": True,
                    "depends": ["t_cond"],
                    "command": "echo fail",
                    "conditionRelation": "AND",
                    "success": [],
                    "failure": [],
                },
            ],
        }
        merged = merge_model(BASE_YAML, model, validate=False)
        with self.assertRaises(WorkflowError):
            preview_definition(merged)

        draft = draft_preview_definition(merged)
        self.assertEqual([t["name"] for t in draft["tasks"]], ["t_a", "t_cond", "t_ok", "t_fail"])
        cond = next(t for t in draft["tasks"] if t["name"] == "t_cond")
        self.assertEqual(cond["depends"], [])
        self.assertEqual(cond["success"], ["t_ok"])
        self.assertEqual(cond["failure"], ["t_fail"])

    def test_empty_command_keeps_draft_nodes(self) -> None:
        model = {
            "setup": "",
            "tasks": [
                {
                    "name": "t_a",
                    "description": "上游任务",
                    "type": "command",
                    "enabled": True,
                    "depends": [],
                    "command": "",
                    "conditionRelation": "AND",
                    "success": [],
                    "failure": [],
                },
            ],
        }
        merged = merge_model(BASE_YAML, model, validate=False)
        with self.assertRaises(WorkflowError):
            preview_definition(merged)
        draft = draft_preview_definition(merged)
        self.assertEqual(len(draft["tasks"]), 1)
        self.assertEqual(draft["tasks"][0]["name"], "t_a")

    def test_timeout_roundtrip_and_zero(self) -> None:
        from dagrunner.tools.workflow_editor import build_model
        from dagrunner.workflow import Workflow

        initial = build_model(BASE_YAML)
        self.assertEqual(initial["timeout"], 0)
        self.assertEqual(initial["tasks"][0]["timeout"], 0)

        initial["timeout"] = 3600
        initial["tasks"][0]["timeout"] = 120
        merged = merge_model(BASE_YAML, initial, validate=True)
        wf = Workflow.from_yaml(merged, name_override="wf_timeout")
        self.assertEqual(wf.timeout, 3600)
        self.assertEqual(wf.tasks["t_a"].timeout, 120)

        reloaded = build_model(merged)
        self.assertEqual(reloaded["timeout"], 3600)
        self.assertEqual(reloaded["tasks"][0]["timeout"], 120)

        # Resetting to 0 removes timeout (no limit)
        reloaded["timeout"] = 0
        reloaded["tasks"][0]["timeout"] = 0
        cleared = merge_model(merged, reloaded, validate=True)
        wf2 = Workflow.from_yaml(cleared, name_override="wf_timeout")
        self.assertIsNone(wf2.timeout)
        self.assertIsNone(wf2.tasks["t_a"].timeout)

        # YAML with explicit 0 is also accepted as no limit
        wf3 = Workflow.from_yaml(
            "name: test\ntimeout: 0\ntasks:\n  a:\n    command: echo hi\n    timeout: 0\n",
            name_override="wf_zero",
        )
        self.assertIsNone(wf3.timeout)
        self.assertIsNone(wf3.tasks["a"].timeout)


if __name__ == "__main__":
    unittest.main()
