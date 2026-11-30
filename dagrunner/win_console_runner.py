"""Windows console wrapper for DAG Runner tasks.

Launched with ``CREATE_NEW_CONSOLE`` so each Windows task gets a single titled
console window displaying live output while still appending the exact raw
output bytes to the task's log file.

Key details on Windows:
1. When the parent service runs under the watchdog, its stdout/stderr are
   redirected to log files and inherited by child processes even with
   ``CREATE_NEW_CONSOLE``. We therefore open ``CONOUT$`` directly so logs
   always appear in the task's own console window.
2. The actual task shell (``cmd.exe`` / ``powershell.exe``) is launched with
   ``CREATE_NO_WINDOW`` so it neither opens a second window nor overwrites our
   console window title with ``C:\\Windows\\SYSTEM32\\cmd.exe``.
"""
from __future__ import annotations

import argparse
import ctypes
import locale
import os
import subprocess
import sys
from typing import BinaryIO


def _set_console_title(title: str) -> None:
    if os.name != "nt" or not title:
        return
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(title)
    except (AttributeError, OSError):
        pass


def _console_encoding() -> str:
    if os.name != "nt":
        return "utf-8"
    try:
        cp = ctypes.windll.kernel32.GetConsoleOutputCP()
    except (AttributeError, OSError):
        cp = 0
    if cp == 65001:
        return "utf-8"
    if cp:
        return f"cp{cp}"
    return locale.getpreferredencoding(False) or "utf-8"


def _open_console_out() -> tuple[BinaryIO | None, bool]:
    """Return a binary stream writing to this process's console window."""
    if os.name == "nt":
        try:
            return open("CONOUT$", "wb", buffering=0), True
        except OSError:
            pass
    try:
        return sys.stdout.buffer, False
    except (AttributeError, OSError):
        return None, False


def _write_console(console: BinaryIO | None, data: bytes) -> None:
    if console is None or not data:
        return
    try:
        console.write(data)
        console.flush()
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--title", default="DAG Runner Task")
    parser.add_argument("--log", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        return 2

    title = str(args.title or "DAG Runner Task").strip() or "DAG Runner Task"
    _set_console_title(title)

    console, owns_console = _open_console_out()
    banner = f"=== [DAG Runner] {title} ===\r\n".encode(
        _console_encoding(), errors="replace"
    )
    _write_console(console, banner)

    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
        creationflags=creationflags,
    )
    assert process.stdout is not None
    fd = process.stdout.fileno()
    try:
        with open(args.log, "ab") as log_handle:
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                log_handle.write(chunk)
                log_handle.flush()
                _write_console(console, chunk)
    finally:
        try:
            process.stdout.close()
        except OSError:
            pass
        if owns_console and console is not None:
            try:
                console.close()
            except OSError:
                pass
    return int(process.wait())


if __name__ == "__main__":
    raise SystemExit(main())
