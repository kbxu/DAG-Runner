"""Feishu (Lark) custom-bot notification channel."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request

from .base import Notifier, WatchdogEvent, WorkflowEvent


@dataclass(frozen=True)
class FeishuConfig:
    webhook_url: str
    secret: str = ""
    mention_mobiles: tuple[str, ...] = ()
    subject_prefix: str = "[DAG Runner]"
    timeout: float = 10.0


def build_feishu_sign(timestamp: str, secret: str) -> str:
    """Compute the Feishu custom-bot HMAC-SHA256 signature."""
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _parse_feishu_mention(raw: str) -> dict[str, str] | None:
    """Build one Feishu ``post`` ``at`` tag: ``{'tag': 'at', 'user_id': ...}``."""
    token = str(raw or "").strip()
    if not token:
        return None
    lower = token.lstrip("@").lower()
    if lower in ("all", "所有人"):
        return {"tag": "at", "user_id": "all", "user_name": "所有人"}
    for sep in (":", "|"):
        if sep in token:
            uid, label = token.split(sep, 1)
            uid = uid.strip().lstrip("@")
            label = label.strip()
            if uid:
                tag: dict[str, str] = {"tag": "at", "user_id": uid}
                if label:
                    tag["user_name"] = label
                return tag
    uid = token.lstrip("@")
    return {"tag": "at", "user_id": uid} if uid else None


def build_feishu_post(
    title: str,
    lines: list[str],
    *,
    mentions: tuple[str, ...] = (),
) -> dict[str, object]:
    """Build a Feishu ``post.zh_cn`` payload with ``{'tag': 'at', 'user_id': ...}``."""
    content: list[list[dict[str, str]]] = [
        [{"tag": "text", "text": str(line)}]
        for line in lines
        if line is not None and str(line) != ""
    ]
    at_row: list[dict[str, str]] = []
    for item in mentions:
        tag = _parse_feishu_mention(item)
        if tag is None:
            continue
        if at_row:
            at_row.append({"tag": "text", "text": " "})
        at_row.append(tag)
    if at_row:
        content.append(at_row)
    return {"title": title, "content": content}


def build_feishu_text(
    title: str,
    lines: list[str],
    *,
    mention_mobiles: tuple[str, ...] = (),
) -> str:
    body = [title, *lines]
    if mention_mobiles:
        tags = []
        for item in mention_mobiles:
            parsed = _parse_feishu_mention(item)
            if parsed:
                tags.append(
                    f'<at user_id="{parsed["user_id"]}">{parsed.get("user_name", "")}</at>'
                )
        if tags:
            body.append(" ".join(tags))
    return "\n".join(line for line in body if line is not None)


_FEISHU_STATUS_LABELS = {
    "SUCCESS": "成功",
    "FAILED": "失败",
    "RUNNING": "运行中",
    "PENDING": "等待中",
    "SKIPPED": "跳过",
}


class FeishuNotifier(Notifier):
    """飞书自定义机器人通知（支持富文本 post + @user_id + 可选密钥签名）。"""

    def __init__(self, config: FeishuConfig):
        self.config = config

    def _detail_lines(self, event: WorkflowEvent) -> list[str]:
        if not event.include_details or not event.task_details:
            return []
        return [
            f"{item.full_name}：{_FEISHU_STATUS_LABELS.get(item.status, item.status)}"
            for item in event.task_details
        ]

    def _title(self, event: WorkflowEvent) -> str:
        prefix = (self.config.subject_prefix or "").strip()
        return f"{prefix} {event.display_title}" if prefix else event.display_title

    def _workflow_lines(self, event: WorkflowEvent, status_label: str) -> list[str]:
        details = self._detail_lines(event)
        status_key = "工作流状态" if details else "状态"
        lines = [f"{status_key}：{status_label}"]
        if event.status == "FAILED" and event.error_message:
            lines.append(f"错误信息：{event.error_message}")
        if details:
            lines.extend(details)
        elif event.status == "FAILED":
            for failure in event.failed_tasks[:5]:
                detail = f"{failure.task_title.strip() or failure.task_name}：失败"
                if failure.exit_code is not None:
                    detail += f" (exit {failure.exit_code})"
                if failure.error_message:
                    detail += f" - {failure.error_message}"
                lines.append(detail)
        return lines

    def on_workflow_start(self, event: WorkflowEvent) -> None:
        self._send_post(
            self._title(event),
            self._workflow_lines(event, "开始运行"),
            mentions=event.recipients or self.config.mention_mobiles,
        )

    def on_workflow_success(self, event: WorkflowEvent) -> None:
        self._send_post(
            self._title(event),
            self._workflow_lines(event, "成功"),
            mentions=event.recipients or self.config.mention_mobiles,
        )

    def on_workflow_failed(self, event: WorkflowEvent) -> None:
        self._send_post(
            self._title(event),
            self._workflow_lines(event, "失败"),
            mentions=event.recipients or self.config.mention_mobiles,
        )

    def on_watchdog_event(self, event: WatchdogEvent) -> None:
        title = f"{self.config.subject_prefix} WATCHDOG {event.action} ({event.role})"
        lines = [event.message]
        self._send_post(title, lines, mentions=self.config.mention_mobiles)

    def send_test(self, message: str = "这是一条来自 DAG Runner 的飞书通知测试消息。") -> None:
        title = f"{self.config.subject_prefix} 通知渠道测试"
        self._send_post(title, [message], mentions=self.config.mention_mobiles)

    def _send_post(
        self,
        title: str,
        lines: list[str],
        *,
        mentions: tuple[str, ...] = (),
    ) -> None:
        payload: dict[str, object] = {
            "msg_type": "post",
            "content": {
                "post": {
                    "zh_cn": build_feishu_post(title, lines, mentions=mentions),
                }
            },
        }
        if self.config.secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = build_feishu_sign(timestamp, self.config.secret)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.config.webhook_url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"飞书推送失败：{exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        code = data.get("code", data.get("StatusCode", 0))
        if code not in (0, None):
            msg = data.get("msg", data.get("StatusMessage", raw))
            raise RuntimeError(f"飞书返回错误（code={code}）：{msg}")
