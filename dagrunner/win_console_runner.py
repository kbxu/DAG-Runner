"""Windows console wrapper for DAG Runner tasks.

Launched with ``CREATE_NEW_CONSOLE`` so each Windows task gets a titled console
window displaying live output while still appending the exact raw output bytes
to the task's log file.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys


def _set_console_title(title: str) -> None:
    if os.name != "nt" or not title:
        return
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(title)
    except (AttributeError, OSError):
        pass


def _write_console(data: bytes) -> None:
    if not data:
        return
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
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
    _write_console(f"=== [DAG Runner] {title} ===\r\n".encode("utf-8", "replace"))

    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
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
                _write_console(chunk)
    finally:
        try:
            process.stdout.close()
        except OSError:
            pass
    return int(process.wait())


if __name__ == "__main__":
    raise SystemExit(main())
