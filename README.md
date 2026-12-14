[中文](README.md) | [English](README.en.md)

# Directed Acyclic Graph (DAG) Runner

![Windows (cmd)](https://img.shields.io/badge/Windows-cmd%20%7C%20PowerShell-0078D6?logo=windows&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-bash%20%7C%20sh-FCC624?logo=linux&logoColor=black)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green.svg)

轻量、跨平台的 Python DAG 工作流运行器：用 YAML 描述任务与依赖，单服务完成定时调度、并行执行、日志监控、告警通知与卫星节点远程分发。

| 运行平台 | 支持状态 | 任务 Shell | 启动与守护 |
| --- | :---: | --- | --- |
| **Linux** | ✅ 完整支持 | `bash`（默认）、`sh` | `bash var/start.sh` / Watchdog |
| **Windows** | ✅ 完整支持 | `cmd`（默认）、`powershell` | `var\start.bat`（CMD） / Watchdog |

![整体架构](docs/images/architecture.jpg)

## 快速部署与运维

### 1. 拉取代码与配置 Python 环境

```bash
git clone git@github.com:kbxu/DAG-Runner.git
cd DAG-Runner

conda create -n dagr python=3.11.* -y
conda activate dagr
python -m pip install -r requirements.txt
```

### 2. 初始化配置与启动脚本

将 `var/examples/` 下的模板复制到 `var/`，再按需修改配置（如监听端口、数据库、卫星开关等）：

```bash
# Linux / macOS
cp var/examples/config.example.yaml var/config.yaml
cp var/examples/start.example.sh var/start.sh
chmod +x var/start.sh

# 指定启动脚本使用的 Python（也可以直接写进 var/start.sh）
export DAGR_PYTHON=$(which python)
```

> Windows 复制 `var\examples\config.example.yaml` 与 `var\examples\start.example.bat` 到 `var\`，并设置环境变量 `DAGR_PYTHON` 指向目标 `python.exe`。

### 3. 创建 / 重置管理员账号密码

```bash
python -m dagrunner.server.auth --generate   # 生成或重置 admin 密码（仅显示一次，忘记密码时可重复执行）
```

### 4. 启动、停止、重启与更新

#### 方式一：Watchdog 守护模式（推荐）

默认推荐通过看门狗守护主服务或卫星节点（崩溃自动退避重启、假死探活、支持在线更新接管）：

```bash
# 1) 启动（方式 A：使用封装脚本，自动写日志；访问 http://127.0.0.1:7119）
bash var/start.sh                                      # Windows: var\start.bat
# 卫星节点：bash var/start-satellite.sh                 # Windows: var\start-satellite.bat

# 1) 启动（方式 B：直接通过命令行启动 watchdog）
python -m dagrunner.watchdog --start --role master
# 卫星节点：python -m dagrunner.watchdog --start --role satellite

# 2) 查看看门狗与服务状态（含 watchdog_pid / child_pid）
python -m dagrunner.watchdog --status --role master
# 卫星节点：python -m dagrunner.watchdog --status --role satellite

# 3) 重启服务
python -m dagrunner.watchdog --restart --role master
# 卫星节点：python -m dagrunner.watchdog --restart --role satellite

# 4) 优雅停止服务并退出看门狗（也可用 var/examples/stop.example.{sh,bat}）
python -m dagrunner.watchdog --stop --role master
# 卫星节点：python -m dagrunner.watchdog --stop --role satellite
# 或使用脚本：bash var/stop.sh                          # Windows: var\stop.bat
# 卫星节点：bash var/stop-satellite.sh                  # Windows: var\stop-satellite.bat

# 5) 在线拉取代码并重启（也可在 Web 右上角「设置 → 更新」中操作）
python -m dagrunner.server.update --role master
# 卫星节点：python -m dagrunner.server.update --role satellite
```

> 卫星节点部署方式相同：复制 `var/examples/satellite.example.yaml`、`start-satellite.example.{sh,bat}` 和 `stop-satellite.example.{sh,bat}` 到 `var/`，运维命令将 `--role master` 改为 `--role satellite` 即可。

#### 方式二：非 Watchdog 模式（直接运行）

适合本地调试或已由 systemd / Supervisor / NSSM 等外部进程管理器托管的场景（若在 `var/config.yaml` 中设置 `watchdog.enabled: false`，执行 `var/start.sh` 也会自动回落到直接启动）：

```bash
# 直接启动主服务
python -m dagrunner.server --config var/config.yaml

# 直接启动卫星节点
python -m dagrunner.satellite --config var/satellite.yaml
```

- **停止**：前台运行直接按 `Ctrl + C` 优雅退出；后台运行直接向对应进程发送终止信号（见下文）。

#### 手动 kill 进程说明（Linux / Windows）

| 运行模式 | 应该杀哪个进程 | Linux / macOS 命令 | Windows 命令 |
| --- | --- | --- | --- |
| **Watchdog 模式** | **杀 `watchdog_pid`（`dagrunner.watchdog`）**<br>不要只杀 `child_pid`，否则看门狗会自动重新拉起子服务 | 优先 `python -m dagrunner.watchdog --stop --role master`<br>手动：`kill <watchdog_pid>`（发送 `SIGTERM`，看门狗会自动清理子进程；**避免直接 `kill -9`**，否则需连同 `child_pid` 一起杀） | 优先 `python -m dagrunner.watchdog --stop --role master`<br>手动：`taskkill /PID <watchdog_pid> /T /F`（务必加 `/T` 连同子进程树一起终止） |
| **非 Watchdog 模式** | 直接杀 `dagrunner.server` 或 `dagrunner.satellite` 进程 | `pgrep -af "dagrunner\.(server\|satellite)"`<br>`kill <PID>`（强制：`kill -9 <PID>`） | PowerShell 查 PID：<br>`Get-CimInstance Win32_Process -Filter "Name='python.exe'" \| Select-Object ProcessId, CommandLine`<br>终止：`taskkill /PID <PID> /T /F` |

> Watchdog 模式下可通过 `python -m dagrunner.watchdog --status --role master`（或查看 `var/watchdog-master.json` / `var/watchdog-satellite.json`）直接获取准确的 `watchdog_pid` 和 `child_pid`。

## 模块说明

详细配置项、协议与设计细节请查看对应子模块文档：

| 模块 | 职责简介 | 文档 |
| --- | --- | --- |
| `dagrunner` | 共享内核：工作流 YAML 解析、cron 表达式、跨平台脚本封装、版本与分支同步工具 | [dagrunner/README.md](dagrunner/README.md) |
| `server` | 主控服务：Web 控制台、DAG 调度与本地执行、账号权限、运行记录归档、在线更新 | [dagrunner/server/README.md](dagrunner/server/README.md) |
| `watchdog` | 进程看门狗：守护主服务与卫星，崩溃退避重启、假死探活告警、启停与更新接管 | [dagrunner/watchdog/README.md](dagrunner/watchdog/README.md) · [设计文档](dagrunner/watchdog/DESIGN.md) |
| `satellite` | 卫星节点：远程任务执行代理，支持前向 / 反向 HTTPS + 令牌挑战-响应加密通信与版本同步 | [dagrunner/satellite/README.md](dagrunner/satellite/README.md) |
| `database` | 状态存储：SQLite（开箱即用）与 MySQL 8 双后端、终态运行记录定期归档 | [dagrunner/database/README.md](dagrunner/database/README.md) |
| `notifier` | 告警通知：邮件（SMTP）与飞书自定义机器人，支持多渠道存库配置与失败/恢复分发 | [dagrunner/notifier/README.md](dagrunner/notifier/README.md) |
| `tools` | 命令行工具：运行记录与日志查询，以及 DolphinScheduler / Windows 计划任务 / Crontab 导入 | [dagrunner/tools/README.md](dagrunner/tools/README.md) |
| `mcp` | AI Agent 接入：基于 Model Context Protocol (MCP) 暴露工作流观测、执行与受控编排工具 | [dagrunner/mcp/README.md](dagrunner/mcp/README.md) |

## 工作流示例

```yaml
description: 【数据】每日报表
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

> 更多字段（条件分支、单任务指定 `runner` 卫星、`setup` 环境准备、多渠道通知绑定等）可在 Web 表单编辑器中直接可视化配置。

## 界面预览

![控制台总览](docs/images/dashboard.png)
![DAG 视图](docs/images/dag.png)
![运行记录](docs/images/runs.png)
![卫星节点](docs/images/satellite.png)

## License

[MIT](LICENSE)
