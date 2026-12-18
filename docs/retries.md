# 关联改名补跑 · Linking a renamed retry

如果补跑更换了名称或命令，请先确认两次作业属于同一批次的同一项工作。在本机配置文件中对应的主机对象内添加 `retryLinks`。下面是虚构的例子。请使用调度器的工作目录和采集记录中的 Unix 秒时间戳。两个时间落在同一分钟时，另从调度器详细记录查到精确的失败结束时间和补跑提交时间，填入 `finishedExact` 和 `submittedExact`。无法确认时可手动标为已处理。

If the retry changed its name or command, check that it repeats the same unit of work in the same batch. Add the following field to the matching host in your private configuration. Use the scheduler working directory and snapshot submission times in Unix seconds. For overlapping minute timestamps, supply both exact timestamps from detailed accounting records. Never infer order from job numbers. If unsure, mark the original handled locally.

```json
{
  "retryLinks": [{
    "unit": "forecast-2026-04-15-tile-03",
    "cwd": "/work/forecast",
    "failed": {"id": "301", "name": "tile03", "submitted": 1800000000, "finishedExact": 1800000316},
    "retry": {"id": "307", "name": "tile03_fast", "submitted": 1800000300, "submittedExact": 1800000334}
  }]
}
```

作业仍有原始失败记录。成功接替后，原告警解除。手动处理不会改变调度器的状态，也不会同步到独立的服务器推送端。

The original failure remains in scheduler history. A confirmed successful retry clears its warning. Manual actions apply only on the local desktop and leave independent server notifications unchanged.
