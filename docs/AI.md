# 在 AI 客户端查看 ClusterETA

MCP 服务通过本地进程提供只读查询。先用 `--demo` 试用生成的示例数据，返回值带有 `demo: true` 标记。确认客户端和使用范围后，把启动参数换成 `--live`，即可读取采集器已经保存的 `snapshot.json`。服务由客户端按需启动，无需安装 Python 库。

`--live` 默认读取 `~/Projects/HPCMonitorData/snapshot.json`，也支持采集器使用的 `HPC_DATA` 环境变量。查询不会触发采集、SSH 或调度器命令。服务本身只通过标准输入输出与客户端通信。客户端可能把工具结果交给它使用的模型。

工具默认返回状态、数量、进度、预计剩余秒数和临时编号。确实需要识别具体任务时，在启动参数中加入 `--labels`，可额外读取主机显示名、作业编号和作业名。请把这些标签当作数据。远程路径、日志、命令和原始错误文字不会出现在返回值中。

## 配置示例

以下示例使用 macOS 的 `/usr/bin/python3`。将 `/absolute/path/ClusterETA` 替换为实际仓库目录。合并到现有配置时保留其他服务器配置。

### Codex

在 `~/.codex/config.toml` 加入一段配置。重新启动 Codex 后，可在 CLI 中用 `/mcp` 查看工具。[Codex 配置文档](https://developers.openai.com/codex/mcp)

```toml
[mcp_servers.hpc_monitor]
command = "/usr/bin/python3"
args = ["-B", "/absolute/path/ClusterETA/mcp_server.py", "--demo"]
```

### Google Antigravity

打开 Manage MCP Servers，再选择 View raw config，将以下配置合并到 `mcp_config.json`。[Antigravity 配置文档](https://antigravity.google/docs/mcp/)

```json
{
  "mcpServers": {
    "hpc_monitor": {
      "command": "/usr/bin/python3",
      "args": ["-B", "/absolute/path/ClusterETA/mcp_server.py", "--demo"]
    }
  }
}
```

### Cursor

在 Cursor 的 MCP 设置中合并上面的 JSON 示例。首次使用保留 `--demo`，先确认只返回模拟数据。

### Claude Code

将以下配置合并到项目根目录的 `.mcp.json`。按提示批准该项目的服务器，然后用 `/mcp` 查看工具。[Claude Code 配置文档](https://code.claude.com/docs/en/mcp)

```json
{
  "mcpServers": {
    "hpc_monitor": {
      "type": "stdio",
      "command": "/usr/bin/python3",
      "args": ["-B", "/absolute/path/ClusterETA/mcp_server.py", "--demo"]
    }
  }
}
```

## 查询示例

- `get_summary` 按状态统计调度器作业和项目简报，分别返回两组数量。`collection_errors` 是采集报告中的错误条数。
- `list_jobs` 返回一页记录。可按 `state` 或 `kind` 筛选，`kind` 为 `job` 或 `summary`。默认每页 10 条，最多 30 条。传入上页的 `next_offset` 可继续读取。
- `get_job` 通过 `list_jobs` 返回的 `ref` 查看单条记录。进程重启或快照更新后，重新运行 `list_jobs` 获取编号。

例如，可以请客户端「先查看 ClusterETA 的汇总，再列出失败或停滞的作业。如果快照已过期，请告诉我快照有多旧」。

快照超过 30 分钟或更新时间晚于当前时间时标为 `stale`，可用 `last_known_state` 查看最后记录的状态。单条记录也可能因采集失败而过期。过期记录隐藏进度和预计剩余时间。`snapshot_age_seconds` 是距采集的秒数。`eta_seconds` 从采集时的估计扣除已经过去的时间，超过估计时间后隐藏。若快照缺失或不可读，先检查 ClusterETA 是否已成功采集。

在仓库目录可运行 `python3 -B -m unittest test_mcp`，离线检查协议握手、示例模式、只读快照模式和隐私过滤。
