#!/usr/bin/env python3
"""Run a command, mirroring its output to the terminal and to log files.

Usage::

    python run_tee.py <stdout-log> <stderr-log> <command> [args...]

Each stream is appended to its log file and echoed to the matching console
stream, so a double-clicked launcher shows the program output live while still
keeping a persistent log. The command's exit code is preserved.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

EXIT_SELF_RESTART = 6


def _pump(stream, log_path: str, tee) -> None:
    with open(log_path, "ab") as log:
        while True:
            line = stream.readline()
            if not line:
                break
            log.write(line)
            log.flush()
            tee.buffer.write(line)
            tee.buffer.flush()


def _log_restart(out_log: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[run_tee {stamp}] watchdog requested self-restart; relaunching...\n".encode("utf-8")
    try:
        with open(out_log, "ab") as log:
            log.write(line)
            log.flush()
    except OSError:
        pass
    try:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
    except OSError:
        pass


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        print(
            "usage: run_tee.py <stdout-log> <stderr-log> <command> [args...]",
            file=sys.stderr,
        )
        return 2
    out_log, err_log, command = argv[1], argv[2], argv[3:]
    env = dict(os.environ)
    env["DAGR_RUN_TEE"] = "1"
    while True:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env,
        )
        assert process.stdout is not None and process.stderr is not None
        workers = [
            threading.Thread(
                target=_pump, args=(process.stdout, out_log, sys.stdout), daemon=True
            ),
            threading.Thread(
                target=_pump, args=(process.stderr, err_log, sys.stderr), daemon=True
            ),
        ]
        for worker in workers:
            worker.start()
        try:
            process.wait()
        except KeyboardInterrupt:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=5)
        for worker in workers:
            worker.join(timeout=5)
        code = process.returncode if process.returncode is not None else 0
        if code == EXIT_SELF_RESTART:
            _log_restart(out_log)
            time.sleep(0.3)
            continue
        return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
