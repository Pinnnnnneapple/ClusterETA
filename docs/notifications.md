# ClusterETA 状态通知

[English](#english)

桌面通知显示在运行 ClusterETA 的电脑上。要同时在 iPhone 接收，在 iPhone 安装 Bark，把 Bark 首页复制的推送地址粘贴到 ClusterETA 的通知设置。打开 iPhone 推送开关，点一次「发送测试」，确认手机能收到。推送地址包含设备密钥，请像密码一样保管。Bark 官方服务和自建服务的地址格式均为 `https://服务域名/设备密钥`。自建服务的 HTTPS 证书须受发送端使用的 Python 运行环境信任。

默认推送失败、停滞、可能超时、已完成和已核实的恢复。可另外开启排队至少一小时的提醒。每次运行首次采集建立基线，不发送现有状态。数组子任务完成时保持静默。同一主机上的同一组如果同时发生多个变化，会合并提醒。只有采集器拿到明确的整组完成凭证时，才会推送整组完成。例如，配置了 `generation-v1` 凭证的实验可以报告调度流程完成。科研验收仍按实验自身的验收记录判断。

通知使用已配置的项目名和用途。没有适合展示的标签时只显示通用状态。作业原名、编号、集群地址、文件路径和日志不会上传。电脑睡眠、退出应用或无法连接集群时，桌面端无法及时采集。需要独立于电脑收消息时，可以在集群上使用下面的方式。

## 可选的集群端定时推送

集群端每次启动后读取本地调度器并退出。它不依赖电脑或 SSH，需要 Python 3.9 以上，且 cron 环境能运行本地调度器命令并访问 Bark 的 HTTPS 地址。只在允许使用 cron 和外部 HTTPS 的主机上设置。同一集群建议选一个 Bark 发送端。启用集群发送后，可以关闭电脑端的 iPhone 推送，同时保留桌面通知。多个发送端各自维护状态，可能重复推送。

1. 在集群上准备一份 ClusterETA 源码和一个仅账号本人可访问的目录。用 `mkdir -m 700 "$HOME/.clustereta-alerts"` 创建该目录。
2. 在目录内创建 `config.json`，使用 ClusterETA 原有配置格式。下面是 Slurm 的最小示例。LSF 或 PBS 集群分别将 `scheduler` 改成 `lsf` 或 `pbs`。如需中文项目名和用途，沿用该主机的 `projects` 规则即可。也可使用原有的本机或该主机的后台任务配置。
3. 在同一目录创建 `alerts.json`。用编辑器粘贴真实 Bark 地址。两个 JSON 文件都应通过 `chmod 600` 设置为仅账号本人可读写。地址不要放进 cron 命令、命令历史或公开目录。

`config.json`

```json
{
  "hosts": [{"name": "本集群", "target": "localhost", "scheduler": "slurm"}]
}
```

`alerts.json`

```json
{
  "enabled": true,
  "url": "https://api.day.app/ExampleOnlyKey",
  "zh": true,
  "events": ["failed", "stalled", "timeout", "completed", "resolved"]
}
```

`events` 可省略以使用默认值，或加入 `"queued"` 开启长时间排队提醒。`"zh": false` 使用英文。将 `enabled` 改成 `false` 可暂停集群端推送。

从集群运行一次，检查调度器采集和私有配置。首次成功采集只建立基线。

```sh
python3 -B /path/to/ClusterETA/alerts.py --server-once "$HOME/.clustereta-alerts"
```

确认集群允许后，可每五分钟运行一次。将示例路径换成实际的绝对路径，并在 cron 中配置集群调度器命令所需的 `PATH`。

```cron
*/5 * * * * /usr/bin/python3 -B /path/to/ClusterETA/alerts.py --server-once /home/me/.clustereta-alerts >/dev/null
```

脚本使用锁防止重叠运行，在同一私有目录保存 `alerts-state.json`。该状态不含 Bark 密钥。启用时，`{"ok":false}` 或非零退出表示配置、采集或推送失败，已采集的状态可能已保存。为避免重复通知，发送前先保存状态，网络失败后的下一轮不补发同一事件。可以手动运行一次查看结果。不要删除状态文件来补发，因为这会重新建立基线。

## English

Install Bark on your iPhone and copy the push address from its home screen into ClusterETA's notification settings. Enable iPhone notifications and send a test. Treat the address as a password since it includes the device key. The official Bark service and self-hosted servers use the format `https://server/device-key`. The sending Python runtime must trust the HTTPS certificate of a self-hosted server.

The default events are failure, stalled progress, timeout risk, completion, and verified recovery. You can opt in to alerts after an hour in the queue. The first collection establishes a baseline. Changes in the same group on one host are combined. Array children complete silently. A group completion requires verified evidence about the whole group. Bark receives configured display labels when available, plus status and available progress.

### Run on the cluster

The cluster sender uses Python 3.9 or newer and the local scheduler. It runs independently of the desktop and needs outbound HTTPS to Bark. Use a host that permits cron and outbound requests. Run one Bark sender per cluster to avoid duplicate messages. You can keep native desktop alerts enabled when switching off desktop Bark delivery.

1. Set up a private directory on the cluster with `mkdir -m 700 "$HOME/.clustereta-alerts"`. Keep a checkout of the source on that host.
2. Create `config.json` in the directory using the example above with `target` set to `localhost`. Select `slurm`, `lsf`, or `pbs`, and optionally copy the relevant project or background task settings.
3. Create `alerts.json` from the example above. Paste the real Bark address in the file and use `chmod 600` on both JSON files. Set `"zh": false` for English. Omit `events` for the defaults, or add `"queued"` for long waits.
4. Run `python3 -B /path/to/ClusterETA/alerts.py --server-once "$HOME/.clustereta-alerts"`. The first successful run establishes a baseline. See the cron example above for a five-minute schedule. Use absolute paths and include the scheduler tools in cron's `PATH`.

The sender locks its private state to prevent overlapping runs. It records transitions before sending to avoid duplicate delivery and does not retry them on the next run after a network failure. A nonzero exit or `{"ok":false}` indicates a configuration, collection, or delivery problem. Set `"enabled": false` in `alerts.json` to turn off the cluster sender.
