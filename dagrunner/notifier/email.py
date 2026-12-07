"""Email notification channel (SMTP / SMTPS / STARTTLS)."""
from __future__ import annotations

import html
import io
import re
import smtplib
import ssl
import zipfile
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

from .base import Notifier, WatchdogEvent, WorkflowEvent

_MAX_SINGLE_LOG_BYTES = 10 * 1024 * 1024  # 10 MB tail cap per file in zip attachment

_STATUS_LABELS = {
    "SUCCESS": "成功",
    "FAILED": "失败",
    "RUNNING": "运行中",
    "PENDING": "等待中",
    "SKIPPED": "跳过",
}

_STATUS_COLORS = {
    "SUCCESS": ("#15803d", "#ecfdf3"),
    "FAILED": ("#b42318", "#fef2f2"),
    "RUNNING": ("#1d4ed8", "#eff6ff"),
    "PENDING": ("#475467", "#f1f5f9"),
    "SKIPPED": ("#667085", "#f2f4f7"),
}


@dataclass(frozen=True)
class EmailConfig:
    host: str
    port: int
    sender: str
    username: str | None = None
    password: str | None = None
    use_ssl: bool = True
    starttls: bool = False
    timeout: float = 10.0
    subject_prefix: str = "[DAG Runner]"


class EmailNotifier(Notifier):
    def __init__(self, config: EmailConfig):
        self.config = config

    def on_workflow_start(self, event: WorkflowEvent) -> None:
        self._send(event)

    def on_workflow_success(self, event: WorkflowEvent) -> None:
        self._send(event)

    def on_workflow_failed(self, event: WorkflowEvent) -> None:
        self._send(event)

    def on_watchdog_event(self, event: WatchdogEvent) -> None:
        if not event.recipients:
            return
        message = build_watchdog_message(self.config, event)
        self._deliver(message)

    def _send(self, event: WorkflowEvent) -> None:
        if not event.recipients:
            return
        message = build_email_message(self.config, event)
        self._deliver(message)

    def _deliver(self, message: EmailMessage) -> None:
        if self.config.use_ssl:
            client = smtplib.SMTP_SSL(
                self.config.host,
                self.config.port,
                timeout=self.config.timeout,
                context=ssl.create_default_context(),
            )
        else:
            client = smtplib.SMTP(
                self.config.host, self.config.port, timeout=self.config.timeout
            )
        with client:
            if self.config.starttls:
                client.starttls(context=ssl.create_default_context())
            if self.config.username:
                client.login(self.config.username, self.config.password or "")
            client.send_message(message)


def _safe_filename(text: str, fallback: str = "log") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", str(text or "")).strip(" ._")
    return cleaned[:80] or fallback


def _build_logs_zip(event: WorkflowEvent) -> tuple[str, bytes, list[str]] | None:
    mode = (event.attach_logs or "none").strip().lower()
    if mode not in ("all", "failed") or event.status == "RUNNING":
        return None
    candidates: list[tuple[str, str, Path]] = []
    seen_paths: set[str] = set()
    if event.task_details:
        for item in event.task_details:
            if not item.log_file:
                continue
            if mode == "failed" and item.status != "FAILED":
                continue
            if mode == "all" and item.status == "SKIPPED":
                continue
            path = Path(item.log_file)
            key = str(path)
            if key in seen_paths or not path.is_file():
                continue
            seen_paths.add(key)
            candidates.append((item.full_name, item.task_name, path))
    elif mode == "failed":
        for failure in event.failed_tasks:
            if not failure.log_file:
                continue
            path = Path(failure.log_file)
            key = str(path)
            if key in seen_paths or not path.is_file():
                continue
            seen_paths.add(key)
            candidates.append((failure.task_title.strip() or failure.task_name, failure.task_name, path))
    if not candidates:
        return None
    buf = io.BytesIO()
    used_names: set[str] = set()
    truncated_notes: list[str] = []
    cap_mb = _MAX_SINGLE_LOG_BYTES / (1024 * 1024)
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, (title, task_id, path) in enumerate(candidates, start=1):
            base = _safe_filename(f"{idx:02d}_{title}_{task_id}", f"{idx:02d}_{task_id}")
            entry_name = f"{base}.log"
            suffix_n = 2
            while entry_name in used_names:
                entry_name = f"{base}_{suffix_n}.log"
                suffix_n += 1
            used_names.add(entry_name)
            try:
                size = path.stat().st_size
                with path.open("rb") as handle:
                    if size > _MAX_SINGLE_LOG_BYTES:
                        handle.seek(size - _MAX_SINGLE_LOG_BYTES)
                        data = (
                            f"[truncated: showing last {_MAX_SINGLE_LOG_BYTES} bytes of {size} bytes]\n"
                            .encode("utf-8")
                            + handle.read()
                        )
                        orig_mb = size / (1024 * 1024)
                        truncated_notes.append(
                            f"{title} ({entry_name})：原始 {orig_mb:.1f} MB，已截取末尾 {cap_mb:g} MB"
                        )
                    else:
                        data = handle.read()
                zf.writestr(entry_name, data)
            except OSError:
                continue
    if not used_names:
        return None
    wf_part = _safe_filename(event.display_title, event.workflow_name)
    run_part = _safe_filename(event.run_id, "run")
    suffix = "failed_logs" if mode == "failed" else "all_logs"
    return f"{wf_part}_{run_part}_{suffix}.zip", buf.getvalue(), truncated_notes


def build_email_message(config: EmailConfig, event: WorkflowEvent) -> EmailMessage:
    if event.status == "RUNNING":
        status = "STARTED"
        status_zh = "开始运行"
    elif event.status == "SUCCESS":
        status = "SUCCESS"
        status_zh = "成功"
    else:
        status = "FAILED"
        status_zh = "失败"
    logs_zip = _build_logs_zip(event)
    truncated_notes = logs_zip[2] if logs_zip is not None else []
    message = EmailMessage()
    message["Subject"] = (
        f"{config.subject_prefix} {status} - {event.display_title}"
    )
    message["From"] = config.sender
    message["To"] = ", ".join(event.recipients)
    lines = [
        f"Status: {status} ({status_zh})",
        f"Workflow: {event.display_title}",
        f"Workflow ID: {event.workflow_name}",
        f"Run ID: {event.run_id}",
    ]
    if status == "FAILED":
        lines.append(f"Error: {event.error_message or 'One or more tasks failed.'}")
        if not event.include_details:
            for failure in event.failed_tasks:
                lines.extend(
                    (
                        "",
                        f"Failed task: {failure.display_name}",
                        f"Exit code: {failure.exit_code if failure.exit_code is not None else 'N/A'}",
                        f"Error: {failure.error_message or 'No error details were provided.'}",
                    )
                )
                if failure.log_file:
                    lines.append(f"Log: {failure.log_file}")
    if event.include_details and event.task_details:
        lines.append("")
        lines.append("Task Details:")
        for item in event.task_details:
            label = _STATUS_LABELS.get(item.status, item.status)
            lines.append(f"- {item.full_name} ({item.task_name}): {label}")
    if truncated_notes:
        lines.append("")
        lines.append("日志截断说明（单文件超过 10 MB，完整日志请在 Web 控制台下载）：")
        for note in truncated_notes:
            lines.append(f"- {note}")
    message.set_content("\n".join(lines) + "\n")
    if event.include_details and event.task_details:
        rows_html: list[str] = []
        for item in event.task_details:
            label = _STATUS_LABELS.get(item.status, item.status)
            fg, bg = _STATUS_COLORS.get(item.status, ("#344054", "#f2f4f7"))
            rows_html.append(
                "<tr>"
                f'<td style="padding:8px 10px;border:1px solid #d0d5dd;">{html.escape(item.full_name)}</td>'
                f'<td style="padding:8px 10px;border:1px solid #d0d5dd;font-family:Consolas,monospace;font-size:12px;color:#475467;">{html.escape(item.task_name)}</td>'
                f'<td style="padding:8px 10px;border:1px solid #d0d5dd;text-align:center;">'
                f'<span style="display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;font-weight:700;color:{fg};background:{bg};">{html.escape(label)}</span>'
                "</td>"
                "</tr>"
            )
        err_html = (
            f'<p style="margin:6px 0 0;color:#b42318;"><b>错误信息：</b>{html.escape(event.error_message or "One or more tasks failed.")}</p>'
            if status == "FAILED"
            else ""
        )
        trunc_html = ""
        if truncated_notes:
            items_html = "".join(
                f'<li style="margin:2px 0;">{html.escape(note)}</li>'
                for note in truncated_notes
            )
            trunc_html = (
                '<div style="margin-top:12px;padding:10px 12px;background:#fffaeb;border:1px solid #fedf89;border-radius:6px;color:#b54708;">'
                '<p style="margin:0 0 4px;"><b>日志截断说明：</b>以下附件日志超过 10 MB，已仅保留末尾 10 MB（完整日志请在 Web 控制台下载）：</p>'
                f'<ul style="margin:0;padding-left:18px;">{items_html}</ul>'
                "</div>"
            )
        html_body = (
            '<!doctype html><html><body style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'Microsoft YaHei\',sans-serif;font-size:13px;color:#1d2939;line-height:1.5;">'
            f'<h3 style="margin:0 0 10px;">{html.escape(config.subject_prefix)} {html.escape(status_zh)} - {html.escape(event.display_title)}</h3>'
            '<div style="margin-bottom:12px;padding:10px 12px;background:#f8fafc;border:1px solid #e4e7ec;border-radius:6px;">'
            f'<p style="margin:0;"><b>状态：</b>{html.escape(status_zh)} ({html.escape(status)})</p>'
            f'<p style="margin:4px 0 0;"><b>工作流名称：</b>{html.escape(event.display_title)}</p>'
            f'<p style="margin:4px 0 0;"><b>工作流 ID：</b><code>{html.escape(event.workflow_name)}</code></p>'
            f'<p style="margin:4px 0 0;"><b>Run ID：</b><code>{html.escape(event.run_id)}</code></p>'
            f"{err_html}"
            "</div>"
            '<table style="border-collapse:collapse;width:100%;max-width:760px;font-size:13px;">'
            '<thead><tr style="background:#f2f4f7;">'
            '<th style="padding:8px 10px;border:1px solid #d0d5dd;text-align:left;">工作流/任务名称</th>'
            '<th style="padding:8px 10px;border:1px solid #d0d5dd;text-align:left;">ID</th>'
            '<th style="padding:8px 10px;border:1px solid #d0d5dd;text-align:center;width:96px;">状态</th>'
            "</tr></thead>"
            f'<tbody>{"".join(rows_html)}</tbody>'
            "</table>"
            f"{trunc_html}"
            "</body></html>"
        )
        message.add_alternative(html_body, subtype="html")
    if logs_zip is not None:
        zip_name, zip_bytes, _ = logs_zip
        message.add_attachment(
            zip_bytes,
            maintype="application",
            subtype="zip",
            filename=zip_name,
        )
    return message


def build_watchdog_message(config: EmailConfig, event: WatchdogEvent) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = f"{config.subject_prefix} WATCHDOG {event.action.upper()} - {event.role}"
    message["From"] = config.sender
    message["To"] = ", ".join(event.recipients)
    lines = [
        f"Action: {event.action}",
        f"Role: {event.role}",
        f"Message: {event.message}",
    ]
    if event.version:
        lines.append(f"Version: {event.version}")
    if event.pid is not None:
        lines.append(f"PID: {event.pid}")
    if event.exit_code is not None:
        lines.append(f"Exit code: {event.exit_code}")
    if event.restarts:
        lines.append(f"Restarts: {event.restarts}")
    message.set_content("\n".join(lines) + "\n")
    return message
