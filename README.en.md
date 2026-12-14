[中文](README.md) | [English](README.en.md)

# Directed Acyclic Graph (DAG) Runner

![Windows (cmd)](https://img.shields.io/badge/Windows-cmd%20%7C%20PowerShell-0078D6?logo=windows&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-bash%20%7C%20sh-FCC624?logo=linux&logoColor=black)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green.svg)

A lightweight, cross-platform Python DAG workflow runner: define tasks and dependencies in YAML, and let a single service handle scheduling, parallel execution, log monitoring, alerting, and remote satellite dispatch.

| Platform | Support | Task Shell | Launch & Supervision |
| --- | :---: | --- | --- |
| **Linux** | ✅ Full | `bash` (default), `sh` | `bash var/start.sh` / Watchdog |
| **Windows** | ✅ Full | `cmd` (default), `powershell` | `var\start.bat` (CMD) / Watchdog |

![Architecture Overview](docs/images/architecture.jpg)

## Quick Start & Operations

### 1. Clone & Set Up Python Environment

```bash
git clone git@github.com:kbxu/DAG-Runner.git
cd DAG-Runner

conda create -n dagr python=3.11.* -y
conda activate dagr
python -m pip install -r requirements.txt
```

### 2. Initialize Config & Startup Script

Copy the templates from `var/examples/` into `var/` and adjust settings (listen port, database, satellite options, etc.) as needed:

```bash
# Linux / macOS
cp var/examples/config.example.yaml var/config.yaml
cp var/examples/start.example.sh var/start.sh
chmod +x var/start.sh

# Point the startup script to your Python interpreter (or edit var/start.sh directly)
export DAGR_PYTHON=$(which python)
```

> On Windows, copy `var\examples\config.example.yaml` and `var\examples\start.example.bat` into `var\`, and set the `DAGR_PYTHON` environment variable to your target `python.exe`.

### 3. Create / Reset the Admin Password

```bash
python -m dagrunner.server.auth --generate   # Generate or reset the admin password (shown once; re-run anytime to reset)
```

### 4. Start, Stop, Restart & Update

#### Option 1: Watchdog Mode (Recommended)

Running behind the built-in watchdog is recommended for automatic crash backoff restarts, health checks, and online update handoffs:

```bash
# 1) Start (Option A: via wrapper script with log tee; Web UI at http://127.0.0.1:7119)
bash var/start.sh                                      # Windows: var\start.bat
# Satellite: bash var/start-satellite.sh               # Windows: var\start-satellite.bat

# 1) Start (Option B: launch watchdog directly from CLI)
python -m dagrunner.watchdog --start --role master
# Satellite: python -m dagrunner.watchdog --start --role satellite

# 2) Check watchdog and service status (includes watchdog_pid / child_pid)
python -m dagrunner.watchdog --status --role master
# Satellite: python -m dagrunner.watchdog --status --role satellite

# 3) Restart the service
python -m dagrunner.watchdog --restart --role master
# Satellite: python -m dagrunner.watchdog --restart --role satellite

# 4) Gracefully stop the service and exit the watchdog (or use var/examples/stop.example.{sh,bat})
python -m dagrunner.watchdog --stop --role master
# Satellite: python -m dagrunner.watchdog --stop --role satellite
# Or via script: bash var/stop.sh                      # Windows: var\stop.bat
# Satellite: bash var/stop-satellite.sh                # Windows: var\stop-satellite.bat

# 5) Pull latest code and restart (also available in Web UI under Settings → Update)
python -m dagrunner.server.update --role master
# Satellite: python -m dagrunner.server.update --role satellite
```

> Deploying a satellite node follows the same steps: copy `var/examples/satellite.example.yaml`, `start-satellite.example.{sh,bat}`, and `stop-satellite.example.{sh,bat}` into `var/`, and replace `--role master` with `--role satellite` in the commands above.

#### Option 2: Direct Mode (Without Watchdog)

Useful for local debugging or when managed by an external supervisor such as systemd, Supervisor, or NSSM (setting `watchdog.enabled: false` in `var/config.yaml` also makes `var/start.sh` fall back to direct mode):

```bash
# Run master server directly
python -m dagrunner.server --config var/config.yaml

# Run satellite agent directly
python -m dagrunner.satellite --config var/satellite.yaml
```

- **Stop**: Press `Ctrl + C` in the foreground, or terminate the process directly when running in the background (see below).

#### Manual `kill` Guide (Linux / Windows)

| Mode | Which Process to Kill | Linux / macOS | Windows |
| --- | --- | --- | --- |
| **Watchdog Mode** | **Kill `watchdog_pid` (`dagrunner.watchdog`)**<br>Do not kill only `child_pid`, or the watchdog will immediately respawn it | Prefer `python -m dagrunner.watchdog --stop --role master`<br>Manual: `kill <watchdog_pid>` (sends `SIGTERM` so watchdog cleans up the child; **avoid `kill -9`** unless you also kill `child_pid`) | Prefer `python -m dagrunner.watchdog --stop --role master`<br>Manual: `taskkill /PID <watchdog_pid> /T /F` (always include `/T` to terminate the child process tree) |
| **Direct Mode** | Kill the `dagrunner.server` or `dagrunner.satellite` process directly | `pgrep -af "dagrunner\.(server\|satellite)"`<br>`kill <PID>` (force: `kill -9 <PID>`) | PowerShell find PID:<br>`Get-CimInstance Win32_Process -Filter "Name='python.exe'" \| Select-Object ProcessId, CommandLine`<br>Kill: `taskkill /PID <PID> /T /F` |

> In watchdog mode, run `python -m dagrunner.watchdog --status --role master` (or inspect `var/watchdog-master.json` / `var/watchdog-satellite.json`) to get the exact `watchdog_pid` and `child_pid`.

## Modules

See each submodule's documentation for detailed configuration options, protocols, and design notes:

| Module | Summary | Docs |
| --- | --- | --- |
| `dagrunner` | Shared core: workflow YAML parsing, cron expressions, cross-platform script wrappers, version and branch sync helpers | [dagrunner/README.md](dagrunner/README.md) |
| `server` | Master service: Web console, DAG scheduling and local execution, accounts & permissions, run archiving, online updates | [dagrunner/server/README.md](dagrunner/server/README.md) |
| `watchdog` | Process supervisor: crash backoff restarts, health checks & alerts, manual stop/restart, and update handoff for master and satellites | [dagrunner/watchdog/README.md](dagrunner/watchdog/README.md) · [Design](dagrunner/watchdog/DESIGN.md) |
| `satellite` | Satellite agent: remote task execution over forward/reverse HTTPS + token challenge-response channels with version sync | [dagrunner/satellite/README.md](dagrunner/satellite/README.md) |
| `database` | State storage: SQLite (out of the box) and MySQL 8 backends, plus scheduled archiving of finished runs | [dagrunner/database/README.md](dagrunner/database/README.md) |
| `notifier` | Notifications: SMTP email and Feishu bot channels stored in the database, with per-workflow alert routing | [dagrunner/notifier/README.md](dagrunner/notifier/README.md) |
| `tools` | CLI utilities: run/log inspection and workflow import from DolphinScheduler, Windows Task Scheduler, and Crontab | [dagrunner/tools/README.md](dagrunner/tools/README.md) |
| `mcp` | AI Agent integration: Model Context Protocol (MCP) server exposing workflow inspection, execution, and opt-in authoring tools | [dagrunner/mcp/README.md](dagrunner/mcp/README.md) |

## Minimal Workflow Example

```yaml
description: "[Data] Daily Report"
schedule:
  crons: ["30 8 * * mon-fri"]
  timezone: Asia/Shanghai
  enabled: true
tasks:
  extract:
    command: python extract.py
  transform:
    command: python transform.py
    depends: [extract]
  publish:
    command: python publish.py
    depends: [transform]
```

> Advanced options (conditional branches, per-task `runner` satellites, `setup` scripts, notification channel bindings, etc.) can be configured directly in the Web visual editor.

## Screenshots

![Dashboard](docs/images/dashboard.png)
![DAG View](docs/images/dag.png)
![Run History](docs/images/runs.png)
![Satellite Nodes](docs/images/satellite.png)

## License

[MIT](LICENSE)
