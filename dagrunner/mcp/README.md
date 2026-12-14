# mcp —— AI Agent MCP 服务

基于 [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) 为 AI Agent（Cursor、Claude Desktop/Code、Antigravity、Dify、LangGraph 等）提供标准化的 DAG Runner 工具接口。

所有操作均经由主控服务 HTTP API（`Authorization: Bearer <token>`）执行，完全复用流程锁、定时调度、卫星节点分发与账号级 RBAC 权限控制，不直接操作数据库。

## 1. 安装可选依赖

```bash
python -m pip install "mcp>=1.0"
```

## 2. 为 Agent 创建专用账号与 API Token

推荐按最小权限原则创建专用账号，仅授予目标工作流的 `read` / `execute` 权限：

```bash
# 1) 创建受限账号（或在 Web 控制台「账号管理」中创建并勾选工作流权限）
python -m dagrunner.server.accounts create agent_ops --generate

# 2) 为该账号签发长期 API Token（明文仅显示一次）
python -m dagrunner.server.auth --create-token --username agent_ops --token-name mcp-agent

# 可选：指定有效期（天）
python -m dagrunner.server.auth --create-token --username agent_ops --token-name mcp-agent --expires-days 90

# 查看与吊销 Token
python -m dagrunner.server.auth --list-tokens
python -m dagrunner.server.auth --revoke-token <token_id>
```

## 3. 启动 MCP Server

### stdio 模式（本地 Agent 客户端，默认）

```bash
set DAGR_URL=http://127.0.0.1:7119
set DAGR_TOKEN=dagr_xxxxxxxx
python -m dagrunner.mcp
```

### Streamable HTTP 模式（远程 Agent 接入）

```bash
python -m dagrunner.mcp --transport streamable-http --host 127.0.0.1 --port 7121
```

### 开启写操作工具（默认关闭）

工作流的 `command` 本质上是 Shell 执行，因此修改/创建工作流与变更调度类工具默认**关闭**。仅在确认 Agent 具备明确授权且账号权限受控时添加 `--allow-write`（或环境变量 `DAGR_ALLOW_WRITE=1`）：

```bash
python -m dagrunner.mcp --allow-write
```

## 4. 客户端配置示例（MCP JSON）

```json
{
  "mcpServers": {
    "dag-runner": {
      "command": "C:\\Users\\xukaibin\\AppData\\Local\\anaconda3\\envs\\dagrunner\\python.exe",
      "args": ["-m", "dagrunner.mcp"],
      "env": {
        "DAGR_URL": "http://127.0.0.1:7119",
        "DAGR_TOKEN": "dagr_your_token_here"
      }
    }
  }
}
```

## 5. 暴露的 Tools / Resources / Prompts

| 分级 | 名称 | 说明 |
| --- | --- | --- |
| 只读观测 | `get_system_health` | 检查 `/health`、系统概览与卫星节点在线状态（非 admin 自动忽略卫星列表） |
| 只读观测 | `list_workflows` | 列出当前 Token 可见的工作流、调度与最近运行状态 |
| 只读观测 | `get_workflow` | 获取指定工作流的 YAML 定义与节点概览 |
| 只读观测 | `list_runs` | 按工作流、状态、触发方式分页查询运行记录 |
| 只读观测 | `get_run_detail` | 查看某次运行的所有任务状态、耗时、退出码与错误信息 |
| 只读观测 | `get_task_log` | 读取任务日志（默认返回末尾 200 行，支持 `tail_lines` / `keyword` / `max_chars` 防撑爆上下文） |
| 只读校验 | `validate_workflow_yaml` | 静态校验工作流 YAML（语法、DAG 成环、cron），不落库 |
| 只读转换 | `convert_crontab` | 将单行 crontab 转换为可审核的 DAG Runner YAML 草案 |
| 执行排障 | `run_workflow` | 异步触发工作流执行，立即返回 `run_id` |
| 执行排障 | `stop_run` | 停止运行中的工作流实例 |
| 执行排障 | `resume_run` | 失败续跑（复用已成功节点，仅重跑失败及下游节点） |
| 执行排障 | `rerun_run` | 重跑整条工作流 |
| 编排变更 (`--allow-write`) | `create_workflow` | 导入/创建新工作流（默认关闭） |
| 编排变更 (`--allow-write`) | `save_workflow` | 更新已有工作流 YAML（默认关闭） |
| 编排变更 (`--allow-write`) | `set_workflow_schedule` | 配置或启停定时调度（默认关闭） |
| Prompt | `diagnose_failed_run` | 引导 Agent 自动拉取失败任务详情、日志与 YAML 并给出排障方案 |
