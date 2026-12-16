# HPC Monitor

在 Mac 菜单栏、桌面浮窗和详情窗口查看多台集群上的作业。优先显示有剩余时间预测的作业。每 10 分钟刷新一次，也可手动刷新。应用退出或电脑休眠期间不采集。

## 本机构建

需要 macOS 14 以上、Xcode 命令行工具和 /usr/bin/python3（3.9 以上）。远端需要 Python 3.6 以上及对应调度器命令。无需安装第三方 Python 库。

```sh
python3 -B -m unittest
mkdir -p -m 700 ~/Projects/HPCMonitorData
cp -n example.json ~/Projects/HPCMonitorData/config.json
# 编辑配置，保留已授权且能通过 SSH 非交互登录的主机
./build.sh
open '.build/HPC Monitor.app'
```

桌面浮窗由应用管理，支持拖动和隐藏。此版本为本机构建，使用临时签名，没有公证。首次打开显示详情，以后从菜单栏进入。系统通知需用户允许，只对观察到的状态变化和超时风险提醒。首次采集到的历史失败不会逐条通知。

## 配置和数据

每台主机配置唯一的 name、SSH 别名 target 和 scheduler（lsf、pbs 或 slurm）。可选 identity 指向本机已有的私钥文件。首次连接请先自行确认主机指纹。采集器严格核对主机密钥，每台主机一次只读 SSH 会话，不提交、更改或终止作业。只添加信任的登录节点。主机失败保留上次快照，标为过期，移除预测。作业消失不代表成功，终态取决于集群的记账权限与保留期。

配置、snapshot.json 和 history-v1.json 默认位于 ~/Projects/HPCMonitorData，均留在本地。菜单栏和浮窗共用同一份快照。运行 `python3 -B collect.py` 可手动采集一次。请勿将含有作业信息的输出提交到仓库。

## 进度从哪里来

- WRF 自动检查可确认归属的唯一工作目录，读取 namelist.input 与最新的 d01 计时日志。可用 wrf 字典将作业 ID 映射到远程目录。
- 一般作业可将 progress.py 随脚本部署，在单个主进程中调用 `from progress import report` 和 `report(done, total, "case-v1")`，或执行 `python3 progress.py 30 100 --workload case-v1`。建议每分钟最多写一次，写入登录节点可见的 ~/.hpc-progress。需能匹配调度器 ID 和启动时间。计数可为批次、字节或已处理文件数。报告工具需由作业显式调用。
- 可配置 workloads 按完整作业名指定可比工作负载。只有同主机、同任务类别、同资源描述下有至少三条耗时超过当前耗时的成功记录时，才使用历史中位数和范围。请自行区分数据量、硬件和模型版本。
- 进度预测至少需要三个不同时间点，按最近最多八个采样点的分段速度中位数估算。超过 30 分钟的旧进度不参与速度计算。三次新上报连续至少 15 分钟无变化会提示疑似停滞。排队不推测结束时间，申请时限仅用于超时提醒。
- 可选 cycles 按作业 ID 设置 name、group、folder、stamps（同一实验按顺序排列的最多 500 个目录名）。每轮需有 COMPLETE.json，包含对应 group、stamp 和 PASS 状态。进度包含本实验断点续跑前的连续回执，速度仅用本次启动后最近最多七段回执间隔。超过典型轮长时暂停预测。结果代表最后一轮的预计时间，未计后处理。
- 可选 campaigns 数组按 name、path、size、generations、run 读取分代实验检查点，要求此前各代完整，每代工作量相近。可设 paused。顶层 summaries 数组可用 name、file 读取带 checked_bjt 和 completed、total 的项目简报。汇总行独立展示，不重复计入调度器任务数。检查点估计不能代替科研验收。

## 识别项目与补跑（0.2）

在每个主机的配置内可添加以下字段。示例中的两个检查名称表示同一批实验的同一个步骤，合并步骤是另一个独立任务。

```json
{
  "projects": [
    {"prefix":"lab7","project":"区域降水实验",
     "purposes":{"lab7_gate":"输入检查","lab7_check":"输入复核","lab7_join":"数据合并"}}
  ],
  "retryUnits": {
    "lab7_gate":"batch7-input",
    "lab7_check":"batch7-input",
    "lab7_join":"batch7-join"
  }
}
```

项目匹配选择最长且边界清晰的前缀，未匹配时可从工作目录末级、作业名前缀和常用步骤词推断。原名保留在详情和搜索里。用途无法确定时显示原名。项目标签和耗时预测的 workloads 均不能单独消除报警。

每个 retryUnits 值必须只代表一项具体工作，勿跨日期、参数或并行副本共用。识别要求同一集群、同一工作目录、唯一失败和唯一成功接替。接替须在失败结束后 24 小时内提交。LSF 支持完整命令时，在远端计算命令指纹，同命令且配置了同一工作单元的任务可以原名或改名补跑。没有配置工作单元时，要求同命令加明确的补跑后缀，例如 forecast_retry1 对应 forecast。缺少命令指纹时须同时有明确后缀和配置的工作单元。时间不明、顺序不清、数组作业或多个候选时保留告警。识别依赖调度器可见的历史记录，无法保证覆盖所有批次。

原始失败状态保留在快照中。界面把已确认的失败尝试归入「已解决」，不再标红或触发失败通知。详情中可点击关联编号查看另一条记录。成功记录离开队列后，在原失败仍可见且身份未变化时，最多保留已确认关联 30 天。项目配置只保存在本机，勿提交实际主机名、目录、任务清单及快照。

## 0.3 预览版

无需账户或 AI 工具。执行 `python3 -B hpcmon.py demo` 可使用模拟数据试用。Mac 构建后执行 `open -n ".build/HPC Monitor.app" --args --demo` 可单独打开离线演示。Windows 可尝试用 `py -3` 运行命令行，尚未发布 Windows 图形版。

首次配置可用 `python3 -B hpcmon.py init --name Lab --target lab-login --scheduler slurm`，替换为真实 SSH 别名与调度器。已有配置不会被覆盖。`check` 检查配置，`refresh` 连接集群采集一次，`list` 和 `status 12345 --host Lab` 只读取快照。命令行文本视图将超过 30 分钟的快照标为过期，JSON 保留原始时间。

可在每台主机中用 `plugins` 选择进度来源。省略时保持旧行为，空列表只读调度器。参阅[适配器说明](docs/ADAPTERS.md)和[可选 AI 接入](docs/AI.md)。退出应用后可移除编译出的应用包，配置和历史记录独立保留。
