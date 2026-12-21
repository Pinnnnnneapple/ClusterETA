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

## 后台任务续跑 · Background retries

在同一主机的 `backgroundTasks` 列表内，给原任务和续跑分别登记独立的进程身份、状态文件和完成凭据。本机任务使用顶层列表。下面的字段合入两条已有记录。新记录的 `retryOf` 指向原始配置中的 ID，无需加界面里的 `bg-` 前缀。两条记录使用同一个 `retryUnit`，只代表同一批次内同一个工作单元。每次补跑都要登记自己的启动记录。

Register each attempt separately in the same host’s background task list, or in the top-level list for local processes. Merge the fields below into the respective task definitions. Use distinct process bindings, status files and completion evidence. The shared work unit must identify one specific batch and scope. Use the configured ID without the display prefix.

```json
[
  {"id": "stage-a", "retryUnit": "archive-2026-04-batch-03"},
  {"id": "stage-b", "retryUnit": "archive-2026-04-batch-03", "retryOf": "stage-a"}
]
```

只有证据充分、当前仍在正常运行的续跑才会折叠旧失败。排队、失联或停滞时不显示「已恢复运行」。再次失败会标红。通过完成核验后才解除原告警。采集器不提交或重启任何作业。

Only a confirmed, healthy running retry folds the past failure. Queued, stale and stalled attempts do not qualify. A failed retry is flagged again. Completion requires the configured checks. The monitor never submits or restarts a job.

<a id="automatic"></a>
### 自动识别成功补跑 · Automatic matching after success

如果忘了填 `retryOf`，最简单的做法是给同一项目、同一批次、同一工作单元的两次后台运行填写相同的 `retryUnit`。每次运行仍需独立的进程身份、状态文件和退出文件。不要把整个项目共用的名字当作工作单元。

If you omitted `retryOf`, give the two background attempts the same `retryUnit` for one specific batch and unit of work within a project. Each launch needs its own process identity, status file and exit file. For example, merge these fields into the two registrations.

```json
[
  {"id": "download-a", "project": "Forecast", "retryUnit": "archive-2026-04-batch-03"},
  {"id": "download-b", "project": "Forecast", "retryUnit": "archive-2026-04-batch-03"}
]
```

两条记录都没有 `retryUnit` 时，采集器也能核对 `expected` 中的 `input_sha256`、`work_sha256` 或 `batch_sha256`。至少一个指纹须代表实际工作范围，且项目、脚本、参数、用途和工作字段一致。不能仅凭名称或代码版本消警。

Without a unit, both receipts must match the same work fields in `expected`, including at least one of `input_sha256`, `work_sha256` or `batch_sha256`. Use a digest specific to the work. Project, script, arguments and nonempty purpose must match as well.

同一主机上必须恰好有两条匹配记录。首次非零退出须早于补跑启动，补跑须达到总量且随后以零退出。失败报告可在补跑最后一次更新前补写。若补跑仍在运行、有多个候选或缺少凭据，旧告警保留。需要在运行中折叠告警或关联多次补跑时，请明确填写 `retryOf`。

Exactly two matching registrations on the same host are required. The first nonzero exit must precede the second launch, even if the failure report was backfilled by the final retry update. The retry must reach its total and exit successfully at or after its final update. Missing evidence or multiple candidates leave the warning visible. Use explicit links for ongoing retries or longer chains.

<a id="handoffs"></a>
## 提前排队的保底作业 · Pre-submitted backups

同一批次、同一工作单元的保底作业可以提前提交。LSF 上，同一项目、工作目录、轮次目录、组和轮次清单只有两条匹配记录时，采集器会尝试读取直接的 `ended(ID)` 或 `exit(ID)` 依赖。只靠名字、作业号顺序或普通下游依赖不能消警。时间精度不足时，请按下例登记。

For LSF, automatic detection checks for a direct `ended(ID)` or `exit(ID)` dependency between two jobs registered for the same project, working directory and exact cycle sequence. A bounded read-only query runs inside the existing SSH session. If the scheduler cannot show the dependency or the order is ambiguous, use an explicit binding.

在 LSF、Slurm 或 PBS 的主机配置中，`dependency` 表示已从提交回执或调度记录核实的直接前置作业 ID。只登记真正接续原任务的作业。两次提交都用快照中的提交时间。同一分钟交接时，另从详细记录填写精确到秒的结束和启动时间，允许同秒交接。没有精确记录时省略这两个字段，只有时间范围能证明先后顺序才会关联。

For LSF, Slurm and PBS, use `dependency` to attest that the backup directly depends on the failed job and continues its work. Verify this in submission or accounting records first. Use both snapshot submission timestamps. When the displayed times overlap, include both exact Unix times from detailed accounting. A handoff at the same second is allowed. Otherwise omit both exact fields.

```json
{
  "retryLinks": [{
    "unit": "batch-3-tile-5",
    "cwd": "/work/forecast",
    "dependency": "301",
    "failed": {"id": "301", "name": "tile05", "submitted": 1800000000, "finishedExact": 1800000316},
    "retry": {"id": "307", "name": "tile05_resume", "submitted": 1800000000, "startedExact": 1800000316}
  }]
}
```

接手后须有新进度。排队、缺少新回执、停滞或时间矛盾时保留告警。成功退出还须有本次运行期间的满额进度。科研验收仍然独立。

A running backup needs a positive progress receipt after its start, at most two hours old. Stricter source freshness checks still apply. A successful exit needs full progress recorded during that attempt. Independent result acceptance stays separate.

### 简报去重 · Duplicate summaries

在对应的 `summaries` 条目里加入以下字段。只映射已核实使用相同单位、同一工作范围的计数。简报的 `attempt` 写作 `lab/301` 或 `lab/307`。如果简报只计第 21 轮起的进度，实时值为 35/100，设置 `offset` 为 -20，简报应为 15/80。仅在实时进度可靠、相同或有更新的进展时折叠重复项。验收结果、冲突记录和原始文件保留。

Add this field to the corresponding `summaries` entry. Bind only equivalent counters. The report must identify its `attempt` as `lab/301` or `lab/307`. The optional fixed offset applies to both numerator and denominator. For example, an offset of -20 maps live progress of 35/100 to 15/80. Fresh matching or newer progress suppresses the duplicate in shared snapshots. Conflicts, accepted results and original files are preserved.

```json
{
  "bindings": {
    "Rounds": {
      "host": "lab", "project": "Forecast", "total": 100, "offset": -20,
      "attempts": [
        {"id": "301", "name": "tile05", "submitted": 1800000000},
        {"id": "307", "name": "tile05_resume", "submitted": 1800000000}
      ]
    }
  }
}
```

终态核实需要可留存的进度文件或轮次回执。仅在运行中读取的 WRF 或日志进度无法单独证明成功退出。结束时间只精确到分钟时，该分钟内新出现的回执不能单独证明在退出前已经完成。

Terminal verification requires a persistent progress file or cycle receipts. Live-only WRF and log samples cannot establish completion after exit. With minute-resolution finish times, a receipt later than the earliest possible exit is insufficient.
