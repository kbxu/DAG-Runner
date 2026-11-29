from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import secrets
from typing import Any

import yaml

def _lf_newlines(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


class LiteralDumper(yaml.SafeDumper):
    """SafeDumper that keeps a requested literal block instead of quoting it."""

    def choose_scalar_style(self):
        requested = getattr(getattr(self, "event", None), "style", None)
        if (
            requested in ("|", ">")
            and not self.flow_level
            and not self.simple_key_context
        ):
            return requested
        return super().choose_scalar_style()


def _literal_text(value: str) -> str:
    """Normalize line endings and drop trailing spaces/tabs for literal blocks."""
    return "\n".join(line.rstrip(" \t") for line in _lf_newlines(value).split("\n"))


def _str_presenter(dumper, value):
    value = _literal_text(value)
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


LiteralDumper.add_representer(str, _str_presenter)


def dump_workflow_yaml(config: dict[str, Any]) -> str:
    """Serialize a workflow definition with readable literal blocks."""
    content = yaml.dump(
        config,
        Dumper=LiteralDumper,
        allow_unicode=True,
        sort_keys=False,
        width=1000,
    )
    return _lf_newlines(content)


_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.-]+$")


def _safe_identifier(value: str) -> str:
    """Derive a valid workflow ID from a file name when no override is given."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(value)).strip("._-")
    return cleaned or "imported_workflow"


class WorkflowError(ValueError):
    """Raised when a workflow definition is invalid."""


def uniquify_task_ids(
    content: str, unavailable_ids: set[str]
) -> tuple[str, dict[str, str]]:
    """Replace imported task IDs that are already used by another workflow."""
    data = yaml.safe_load(content)
    raw_tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(raw_tasks, dict):
        return content, {}

    occupied = set(unavailable_ids) | set(raw_tasks)
    replacements: dict[str, str] = {}
    for task_id in raw_tasks:
        if task_id not in unavailable_ids:
            continue
        while True:
            candidate = f"task_{secrets.token_hex(4)}"
            if candidate not in occupied:
                break
        replacements[task_id] = candidate
        occupied.add(candidate)

    if not replacements:
        return content, {}

    def replace_list(value: Any) -> None:
        if not isinstance(value, list):
            return
        for index, task_id in enumerate(value):
            if isinstance(task_id, str):
                value[index] = replacements.get(task_id, task_id)

    rewritten_tasks: dict[str, Any] = {}
    for task_id, task in raw_tasks.items():
        rewritten_id = replacements.get(task_id, task_id)
        if isinstance(task, dict):
            replace_list(task.get("depends"))
            replace_list(task.get("success"))
            replace_list(task.get("failure"))
            condition = task.get("condition")
            if isinstance(condition, dict):
                for group in condition.get("groups", []):
                    if not isinstance(group, dict):
                        continue
                    for item in group.get("items", []):
                        if isinstance(item, dict) and isinstance(item.get("task"), str):
                            item["task"] = replacements.get(item["task"], item["task"])
        rewritten_tasks[rewritten_id] = task
    data["tasks"] = rewritten_tasks
    return dump_workflow_yaml(data), replacements


_IMPORT_WORKFLOW_KEYS = ("name", "description", "setup", "runner", "timeout", "schedule", "tasks")


def regenerate_import_definition(
    content: str, unavailable_ids: set[str] | None = None
) -> tuple[str, dict[str, str]]:
    """Strip unused third-party keys and regenerate all task IDs as task_<8hex>."""
    data = yaml.safe_load(content)
    if not isinstance(data, dict):
        return content, {}
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, dict) or not raw_tasks:
        return content, {}

    occupied = set(unavailable_ids or ())
    replacements: dict[str, str] = {}
    for task_id in raw_tasks:
        while True:
            candidate = f"task_{secrets.token_hex(4)}"
            if candidate not in occupied:
                break
        replacements[str(task_id)] = candidate
        occupied.add(candidate)

    def remap_list(value: Any) -> list[str]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        result: list[str] = []
        for item in value:
            if isinstance(item, str) and item:
                mapped = replacements.get(item, item)
                if mapped not in result:
                    result.append(mapped)
        return result

    cleaned_tasks: dict[str, Any] = {}
    for old_id, raw in raw_tasks.items():
        new_id = replacements[str(old_id)]
        if not isinstance(raw, dict):
            continue
        task_type = raw.get("type", "command")
        if task_type not in ("command", "condition"):
            task_type = "command"
        task: dict[str, Any] = {}
        description = raw.get("description")
        if isinstance(description, str) and description.strip():
            task["description"] = description.strip()
        if task_type == "condition":
            task["type"] = "condition"
        if raw.get("enabled") is False:
            task["enabled"] = False
        deps = remap_list(raw.get("depends"))
        if deps:
            task["depends"] = deps
        if task_type == "command":
            if raw.get("shell") in TASK_SHELLS:
                task["shell"] = raw["shell"]
            if isinstance(raw.get("runner"), str) and raw["runner"].strip():
                task["runner"] = raw["runner"].strip()
            if isinstance(raw.get("cwd"), str) and raw["cwd"].strip():
                task["cwd"] = raw["cwd"].strip()
            if isinstance(raw.get("timeout"), int) and not isinstance(raw.get("timeout"), bool) and raw["timeout"] > 0:
                task["timeout"] = raw["timeout"]
            command = raw.get("command")
            if isinstance(command, list):
                task["command"] = [str(x) for x in command]
            elif command is not None:
                task["command"] = str(command)
            args = raw.get("args")
            if isinstance(args, list) and args:
                task["args"] = [str(x) for x in args]
        else:
            raw_cond = raw.get("condition")
            if isinstance(raw_cond, dict):
                groups = []
                for group in raw_cond.get("groups") or []:
                    if not isinstance(group, dict):
                        continue
                    items = []
                    for item in group.get("items") or []:
                        if isinstance(item, dict) and isinstance(item.get("task"), str):
                            items.append({
                                "task": replacements.get(item["task"], item["task"]),
                                "status": str(item.get("status", "SUCCESS")).upper(),
                            })
                    if items:
                        groups.append({
                            "relation": str(group.get("relation", "AND")).upper(),
                            "items": items,
                        })
                if groups:
                    task["condition"] = {
                        "relation": str(raw_cond.get("relation", "AND")).upper(),
                        "groups": groups,
                    }
            success = remap_list(raw.get("success"))
            failure = remap_list(raw.get("failure"))
            if success:
                task["success"] = success
            if failure:
                task["failure"] = failure
        cleaned_tasks[new_id] = task

    cleaned: dict[str, Any] = {}
    for key in _IMPORT_WORKFLOW_KEYS:
        if key == "tasks":
            cleaned["tasks"] = cleaned_tasks
            continue
        val = data.get(key)
        if val is None or val == "" or val == {}:
            continue
        cleaned[key] = val
    return dump_workflow_yaml(cleaned), replacements


def _detect_setup_shell(setup: str) -> str:
    """Guess the shell dialect of a hand-written setup string."""
    if "$env:" in setup or "Set-Location" in setup:
        return "powershell"
    if re.search(r"(?m)^\s*set\s+[A-Za-z_][A-Za-z0-9_]*=", setup):
        return "cmd"
    return "bash"


def migrate_legacy_env(content: str) -> tuple[str, bool]:
    """Promote legacy workflow/task env mappings into setup."""
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError:
        return content, False
    if not isinstance(data, dict):
        return content, False
    had_legacy_env = "env" in data
    values = data.pop("env", {}) or {}
    if not isinstance(values, dict):
        return content, False
    values = {str(name): str(value) for name, value in values.items()}
    tasks = data.get("tasks") or {}
    if isinstance(tasks, dict):
        for task_name, task in tasks.items():
            if not isinstance(task, dict) or "env" not in task:
                continue
            had_legacy_env = True
            task_values = task.pop("env") or {}
            if not isinstance(task_values, dict):
                raise WorkflowError(f"task {task_name!r} env must be a mapping")
            for name, value in task_values.items():
                name, value = str(name), str(value)
                if name in values and values[name] != value:
                    raise WorkflowError(
                        f"legacy env {name!r} has conflicting values; migrate it manually"
                    )
                values[name] = value
    if not values and not had_legacy_env:
        return content, False
    if not values:
        return dump_workflow_yaml(data), True

    def assignments(shell: str) -> str:
        lines = []
        for name, value in values.items():
            if shell == "powershell":
                escaped = value.replace("'", "''")
                lines.append(f"$env:{name} = '{escaped}'")
            elif shell == "cmd":
                escaped = value.replace('"', '""')
                lines.append(f'set "{name}={escaped}"')
            else:
                escaped = value.replace("'", "'\"'\"'")
                lines.append(f"export {name}='{escaped}'")
        return "\n".join(lines)

    setup = data.get("setup")
    if isinstance(setup, dict):
        if setup:
            updated = dict(setup)
            for platform, script in setup.items():
                shell = "cmd" if platform == "windows" else "bash"
                updated[platform] = "\n".join((assignments(shell), str(script).strip())).strip()
        else:
            updated = {
                "linux": assignments("bash"),
                "windows": assignments("cmd"),
            }
        data["setup"] = updated
    elif isinstance(setup, str) and setup.strip():
        data["setup"] = "\n".join((assignments(_detect_setup_shell(setup)), setup.strip())).strip()
    else:
        data["setup"] = {
            "linux": assignments("bash"),
            "windows": assignments("cmd"),
        }
    return dump_workflow_yaml(data), True


@dataclass(frozen=True)
class ConditionItem:
    task: str
    status: str


@dataclass(frozen=True)
class ConditionGroup:
    relation: str
    items: tuple[ConditionItem, ...]

    def evaluate(self, states: dict[str, str]) -> bool:
        matches = (states[item.task] == item.status for item in self.items)
        return all(matches) if self.relation == "AND" else any(matches)


@dataclass(frozen=True)
class ConditionSpec:
    relation: str
    groups: tuple[ConditionGroup, ...]

    def evaluate(self, states: dict[str, str]) -> bool:
        matches = (group.evaluate(states) for group in self.groups)
        return all(matches) if self.relation == "AND" else any(matches)

    @property
    def referenced_tasks(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(item.task for group in self.groups for item in group.items)
        )


TASK_SHELLS = ("cmd", "powershell", "bash", "sh")
DEFAULT_TASK_SHELLS = {"windows": "cmd", "linux": "bash"}


@dataclass(frozen=True)
class Task:
    name: str
    command: str | tuple[str, ...] | None = None
    depends: tuple[str, ...] = ()
    args: tuple[str, ...] = ()
    cwd: str | None = None
    timeout: int | None = None
    enabled: bool = True
    description: str = ""
    task_type: str = "command"
    condition: ConditionSpec | None = None
    success: tuple[str, ...] = ()
    failure: tuple[str, ...] = ()
    shell: str | None = None
    runner: str | None = None

    @property
    def is_condition(self) -> bool:
        return self.task_type == "condition"


@dataclass(frozen=True)
class ScheduleDefinition:
    crons: tuple[str, ...]
    timezone: str = "Asia/Shanghai"
    enabled: bool = False

    @property
    def cron(self) -> str:
        """Keep the former single-cron attribute available to callers."""
        return self.crons[0]


@dataclass(frozen=True)
class EmailNotification:
    send_on: str = "disabled"
    recipients: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return self.send_on != "disabled"

    def should_send(self, status: str) -> bool:
        return self.send_on == "always" or (
            self.send_on == "success" and status == "SUCCESS"
        ) or (self.send_on == "failure" and status == "FAILED")


@dataclass(frozen=True)
class Workflow:
    name: str
    tasks: dict[str, Task]
    config_dir: Path = field(default_factory=Path.cwd, repr=False, compare=False)
    setup: str | dict[str, str] = ""
    schedule: ScheduleDefinition | None = None
    description: str = ""
    timeout: int | None = None
    email_notification: EmailNotification = field(default_factory=EmailNotification)
    runner: str | None = None

    @classmethod
    def load(cls, path: str | Path) -> "Workflow":
        config_path = Path(path).resolve()
        try:
            content = config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise WorkflowError(f"cannot read workflow file {config_path}: {exc}") from exc
        return cls.from_yaml(content, config_dir=config_path.parent, fallback_name=config_path.stem)

    @classmethod
    def from_yaml(
        cls,
        content: str,
        *,
        config_dir: str | Path | None = None,
        fallback_name: str = "imported_workflow",
        name_override: str | None = None,
        description_override: str | None = None,
    ) -> "Workflow":
        try:
            data = yaml.safe_load(content)
        except yaml.YAMLError as exc:
            raise WorkflowError(f"invalid workflow YAML: {exc}") from exc

        if not isinstance(data, dict):
            raise WorkflowError("workflow YAML must be a mapping")
        if "workdir" in data:
            raise WorkflowError(
                "workflow 'workdir' is no longer supported; change directories in 'setup'"
            )
        if "env" in data:
            raise WorkflowError("workflow 'env' is no longer supported; define variables in 'setup'")
        name = name_override or _safe_identifier(fallback_name)
        if not isinstance(name, str) or not name.strip():
            raise WorkflowError("workflow 'name' must be a non-empty string")
        if not _IDENTIFIER.fullmatch(name):
            raise WorkflowError("workflow 'name' may contain only letters, digits, _, . and -")
        if description_override is not None:
            display_name = description_override
        elif data.get("name") is not None:
            display_name = str(data.get("name"))
        else:
            display_name = str(data.get("description", ""))
        workflow_timeout = data.get("timeout")
        if workflow_timeout == 0 and not isinstance(workflow_timeout, bool):
            workflow_timeout = None
        if workflow_timeout is not None and (
            isinstance(workflow_timeout, bool)
            or not isinstance(workflow_timeout, int)
            or workflow_timeout < 0
        ):
            raise WorkflowError("workflow timeout must be a non-negative integer (0 for no limit)")
        raw_tasks = data.get("tasks")
        if not isinstance(raw_tasks, dict) or not raw_tasks:
            raise WorkflowError("workflow 'tasks' must be a non-empty mapping")

        tasks: dict[str, Task] = {}
        for task_name, raw in raw_tasks.items():
            if not isinstance(task_name, str) or not task_name:
                raise WorkflowError("task names must be non-empty strings")
            if not _IDENTIFIER.fullmatch(task_name):
                raise WorkflowError(
                    f"task name {task_name!r} may contain only letters, digits, _, . and -"
                )
            if not isinstance(raw, dict):
                raise WorkflowError(f"task {task_name!r} must be a mapping")
            if "env" in raw:
                raise WorkflowError(
                    f"task {task_name!r} env is no longer supported; define variables in setup or command"
                )
            task_type = raw.get("type", "command")
            if task_type not in {"command", "condition"}:
                raise WorkflowError(
                    f"task {task_name!r} type must be 'command' or 'condition'"
                )
            command = raw.get("command")
            condition = None
            success: tuple[str, ...] = ()
            failure: tuple[str, ...] = ()
            if task_type == "command":
                if isinstance(command, list) and all(isinstance(x, str) for x in command):
                    command = tuple(command)
                elif not isinstance(command, str) or not command.strip():
                    raise WorkflowError(
                        f"task {task_name!r} needs a string or string-list command"
                    )
            else:
                if command is not None:
                    raise WorkflowError(
                        f"condition task {task_name!r} must not define command"
                    )
                condition = _condition_value(raw.get("condition"), task_name)
                success = _string_tuple(raw.get("success", []), task_name, "success")
                failure = _string_tuple(raw.get("failure", []), task_name, "failure")
                if not success and not failure:
                    raise WorkflowError(
                        f"condition task {task_name!r} needs a success or failure branch"
                    )
            depends = _string_tuple(raw.get("depends", []), task_name, "depends")
            args = _string_tuple(raw.get("args", []), task_name, "args")
            shell = raw.get("shell")
            if shell is not None and (
                not isinstance(shell, str) or shell not in TASK_SHELLS
            ):
                raise WorkflowError(
                    f"task {task_name!r} shell must be one of: {', '.join(TASK_SHELLS)}"
                )
            timeout = raw.get("timeout")
            if timeout == 0 and not isinstance(timeout, bool):
                timeout = None
            if timeout is not None and (
                isinstance(timeout, bool)
                or not isinstance(timeout, int)
                or timeout < 0
            ):
                raise WorkflowError(f"task {task_name!r} timeout must be a non-negative integer (0 for no limit)")
            tasks[task_name] = Task(
                name=task_name,
                command=command,
                depends=depends,
                args=args,
                cwd=_optional_string(raw.get("cwd"), task_name, "cwd"),
                timeout=timeout,
                enabled=bool(raw.get("enabled", True)),
                description=str(raw.get("description", "")),
                task_type=task_type,
                condition=condition,
                success=success,
                failure=failure,
                shell=shell,
                runner=_optional_runner(raw.get("runner"), task_name),
            )

        workflow = cls(
            name=name,
            tasks=tasks,
            config_dir=Path(config_dir or Path.cwd()).resolve(),
            setup=_setup_value(data.get("setup", "")),
            schedule=_schedule_value(data.get("schedule")),
            description=display_name,
            timeout=workflow_timeout,
            email_notification=_email_notification_value(data.get("notification")),
            runner=_optional_runner(data.get("runner"), "workflow"),
        )
        workflow.topological_order()  # Validate references and cycles now.
        return workflow

    def topological_order(self) -> list[str]:
        indegree = {name: 0 for name in self.tasks}
        children: dict[str, list[str]] = {name: [] for name in self.tasks}
        for name, task in self.tasks.items():
            for dependency in task.depends:
                if dependency not in self.tasks:
                    raise WorkflowError(f"task {name!r} depends on unknown task {dependency!r}")
                if dependency == name:
                    raise WorkflowError(f"task {name!r} cannot depend on itself")
                indegree[name] += 1
                children[dependency].append(name)
            if task.is_condition:
                assert task.condition is not None
                missing_inputs = set(task.condition.referenced_tasks) - set(task.depends)
                if missing_inputs:
                    raise WorkflowError(
                        f"condition task {name!r} must depend on referenced task(s): "
                        f"{', '.join(sorted(missing_inputs))}"
                    )
                overlap = set(task.success) & set(task.failure)
                if overlap:
                    raise WorkflowError(
                        f"condition task {name!r} has targets in both branches: "
                        f"{', '.join(sorted(overlap))}"
                    )
                for target in (*task.success, *task.failure):
                    if target not in self.tasks:
                        raise WorkflowError(
                            f"condition task {name!r} targets unknown task {target!r}"
                        )
                    if name not in self.tasks[target].depends:
                        raise WorkflowError(
                            f"condition branch target {target!r} must depend on {name!r}"
                        )

        ready = [name for name in self.tasks if indegree[name] == 0]
        order: list[str] = []
        while ready:
            name = ready.pop(0)
            order.append(name)
            for child in children[name]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    ready.append(child)
        if len(order) != len(self.tasks):
            cyclic = sorted(name for name, degree in indegree.items() if degree > 0)
            raise WorkflowError(f"workflow contains a dependency cycle involving: {', '.join(cyclic)}")
        return order

    def descendants(self, task_name: str) -> set[str]:
        if task_name not in self.tasks:
            raise WorkflowError(f"unknown --from task {task_name!r}")
        children: dict[str, list[str]] = {name: [] for name in self.tasks}
        for name, task in self.tasks.items():
            for dependency in task.depends:
                children[dependency].append(name)
        result = {task_name}
        pending = [task_name]
        while pending:
            current = pending.pop()
            for child in children[current]:
                if child not in result:
                    result.add(child)
                    pending.append(child)
        return result

    def task_cwd(self, task: Task) -> Path:
        if not task.cwd:
            return self.config_dir
        value = Path(task.cwd)
        return value if value.is_absolute() else (self.config_dir / value).resolve()

    def setup_for_current_platform(self) -> str:
        platform_name = "windows" if os.name == "nt" else "linux"
        return self.setup_for_platform(platform_name)

    def setup_for_platform(self, platform_name: str) -> str:
        if isinstance(self.setup, str):
            return self.setup
        return self.setup.get(platform_name, self.setup.get("default", ""))

    def task_runner(self, task: Task) -> str:
        """Resolve the runner for a task: task override, else workflow default."""
        return task.runner or self.runner or "local"

    def runner_locations(self) -> list[tuple[str, int]]:
        """Count how many tasks run on each location, satellites first."""
        counts: dict[str, int] = {}
        for task in self.tasks.values():
            alias = self.task_runner(task)
            counts[alias] = counts.get(alias, 0) + 1
        ordered = sorted(counts, key=lambda alias: (alias == "local", alias))
        return [(alias, counts[alias]) for alias in ordered]


def _string_tuple(value: Any, task_name: str, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise WorkflowError(f"task {task_name!r} {field_name} must be a list of strings")
    return tuple(value)


def _optional_string(value: Any, task_name: str, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise WorkflowError(f"task {task_name!r} {field_name} must be a string")
    return value


def _optional_runner(value: Any, owner: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise WorkflowError(
            f"{owner} runner may contain only letters, digits, _, . and -"
        )
    return value


def _condition_value(value: Any, task_name: str) -> ConditionSpec:
    if not isinstance(value, dict):
        raise WorkflowError(f"condition task {task_name!r} condition must be a mapping")
    relation = _condition_relation(value.get("relation", "AND"), task_name)
    raw_groups = value.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        raise WorkflowError(
            f"condition task {task_name!r} condition.groups must be a non-empty list"
        )
    groups: list[ConditionGroup] = []
    for group_index, raw_group in enumerate(raw_groups, start=1):
        if not isinstance(raw_group, dict):
            raise WorkflowError(
                f"condition task {task_name!r} group {group_index} must be a mapping"
            )
        group_relation = _condition_relation(
            raw_group.get("relation", "AND"), task_name
        )
        raw_items = raw_group.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise WorkflowError(
                f"condition task {task_name!r} group {group_index} items must be a non-empty list"
            )
        items: list[ConditionItem] = []
        for item_index, raw_item in enumerate(raw_items, start=1):
            if not isinstance(raw_item, dict):
                raise WorkflowError(
                    f"condition task {task_name!r} group {group_index} item "
                    f"{item_index} must be a mapping"
                )
            referenced_task = raw_item.get("task")
            if not isinstance(referenced_task, str) or not referenced_task:
                raise WorkflowError(
                    f"condition task {task_name!r} group {group_index} item "
                    f"{item_index} needs a task"
                )
            status = str(raw_item.get("status", "")).upper()
            if status == "FAILURE":
                status = "FAILED"
            if status not in {"SUCCESS", "FAILED", "SKIPPED"}:
                raise WorkflowError(
                    f"condition task {task_name!r} has unsupported status {status!r}"
                )
            items.append(ConditionItem(referenced_task, status))
        groups.append(ConditionGroup(group_relation, tuple(items)))
    return ConditionSpec(relation, tuple(groups))


def _condition_relation(value: Any, task_name: str) -> str:
    relation = str(value).upper()
    if relation not in {"AND", "OR"}:
        raise WorkflowError(
            f"condition task {task_name!r} relation must be AND or OR"
        )
    return relation


def _setup_value(value: Any) -> str | dict[str, str]:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        allowed = {"linux", "windows", "default"}
        unknown = set(value) - allowed
        if unknown or not all(isinstance(item, str) for item in value.values()):
            raise WorkflowError(
                "workflow 'setup' mapping accepts only string linux/windows/default values"
            )
        return {str(key): item.strip() for key, item in value.items()}
    raise WorkflowError("workflow 'setup' must be a string or platform mapping")


def _schedule_value(value: Any) -> ScheduleDefinition | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise WorkflowError("workflow 'schedule' must be a mapping")
    raw_crons = value.get("crons", value.get("cron"))
    if isinstance(raw_crons, str):
        raw_crons = [raw_crons]
    if not isinstance(raw_crons, list) or not raw_crons:
        raise WorkflowError(
            "workflow schedule.crons must contain at least one five-field cron string"
        )
    crons: list[str] = []
    for cron in raw_crons:
        if not isinstance(cron, str) or len(cron.split()) != 5:
            raise WorkflowError(
                "workflow schedule.crons must contain only five-field cron strings"
            )
        normalized = " ".join(cron.split())
        if normalized not in crons:
            crons.append(normalized)
    timezone_name = value.get("timezone", "Asia/Shanghai")
    if not isinstance(timezone_name, str) or not timezone_name:
        raise WorkflowError("workflow schedule.timezone must be a non-empty string")
    return ScheduleDefinition(
        crons=tuple(crons),
        timezone=timezone_name,
        enabled=bool(value.get("enabled", False)),
    )


def _email_notification_value(value: Any) -> EmailNotification:
    if value is None:
        return EmailNotification()
    if not isinstance(value, dict):
        raise WorkflowError("workflow 'notification' must be a mapping")
    email = value.get("email")
    if email is None:
        return EmailNotification()
    if not isinstance(email, dict):
        raise WorkflowError("workflow notification.email must be a mapping")
    send_on = email.get("send_on")
    if send_on is None:
        # Read the briefly supported enabled flag without emitting it in new configs.
        legacy_enabled = email.get("enabled", False)
        if not isinstance(legacy_enabled, bool):
            raise WorkflowError("workflow notification.email.enabled must be true or false")
        send_on = "always" if legacy_enabled else "disabled"
    if not isinstance(send_on, str) or send_on not in {
        "disabled",
        "success",
        "failure",
        "always",
    }:
        raise WorkflowError(
            "workflow notification.email.send_on must be disabled, success, failure, or always"
        )
    raw_recipients = email.get("to", [])
    if isinstance(raw_recipients, str):
        raw_recipients = [raw_recipients]
    if not isinstance(raw_recipients, list) or not all(
        isinstance(item, str) and item.strip() for item in raw_recipients
    ):
        raise WorkflowError(
            "workflow notification.email.to must be a string or a list of non-empty strings"
        )
    recipients = tuple(item.strip() for item in raw_recipients)
    if send_on != "disabled" and not recipients:
        raise WorkflowError(
            "workflow notification.email.to needs at least one address when enabled"
        )
    return EmailNotification(send_on=send_on, recipients=recipients)
