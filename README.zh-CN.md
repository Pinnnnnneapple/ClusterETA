# ClusterETA

在 Mac 菜单栏、桌面浮窗和详情窗口查看多台集群上的作业。优先显示有剩余时间预测的作业。默认每 10 分钟刷新一次，也可手动刷新。应用退出或电脑休眠期间不采集。

连接异常单独显示。同一份报告中，失败指标的 `attempt` 相同且非空时合并提醒，每次提交请使用不同的批次标识。补跑验收成功后，可用 `retryOf` 指向原指标名，`retryJobId` 填原作业号字符串。两次记录应有相同的 `retryUnit` 和不同的 `job_id`。本机通知可显示作业号，Bark 不发送作业号。

在详情窗口右键点击失败作业，可以标记为已处理或从列表移除。在 Mac 的「处理记录」或 Windows 的「失败处理记录」中撤销操作后，仍在采集范围内的作业会重新显示。操作仅在本机生效，保留服务器记录，后续新失败仍会提醒。补跑完成不代表科研结果通过验收。参见[关联改名补跑](docs/retries.md)。

补跑关系已确认、续跑正常时，桌面端会折叠旧失败，在当前作业上用黄色显示**已恢复运行**，保留进度和剩余时间。再次失败会重新标红并按设置提醒。参见[补跑配置](docs/retries.md)。

后台补跑即使漏填了前一次任务的编号，也可以凭共同工作标识和独立退出记录，在补跑成功后自动消警。[查看匹配条件](docs/retries.md#automatic)。

提前排队的保底作业也能识别。接手后有新进度才会折叠旧告警。[接力与简报去重配置](docs/retries.md#handoffs)。

## 0.7.6 下载与快速开始

下载最新版本：[macOS DMG](https://github.com/Pinnnnnneapple/ClusterETA/releases/latest/download/ClusterETA-macOS.dmg)、[Windows 安装版](https://github.com/Pinnnnnneapple/ClusterETA/releases/latest/download/ClusterETA-Windows-Setup.exe)、[Windows 便携版](https://github.com/Pinnnnnneapple/ClusterETA/releases/latest/download/ClusterETA-Windows-Portable.zip)。请用 [SHA256SUMS.txt](https://github.com/Pinnnnnneapple/ClusterETA/releases/latest/download/SHA256SUMS.txt) 核对下载文件。macOS 14 及以上支持 Intel 和 Apple Silicon，无需本机 Python 或 Xcode；打开 DMG，将 ClusterETA 拖入「应用程序」后启动。应用为临时签名，可能需要在「隐私与安全性」中允许打开。Windows 10/11 x64 版本未签名；便携版请先解压再运行。本地设置和历史保存在下述数据目录。

后台监控需要每次运行单独的状态 JSON。 Windows 本机监控请使用固定本地磁盘上自己拥有的文件，路径不得包含重解析点。Windows 安装包支持监控本机任务；命令行使用需安装 `packaging/windows/requirements.txt` 中的依赖。

从源码构建时，macOS 执行 `bash packaging/macos/build.sh`，再执行 `bash packaging/macos/verify.sh .build/release/ClusterETA-macOS.dmg`；Windows 安装固定版本依赖和 Inno Setup 后，在 PowerShell 运行 `packaging/windows/build.ps1` 和 `packaging/windows/smoke.ps1`。下文构建说明适用于源码用户。

## Windows 预览版

支持 Windows 10/11 x64。安装版运行安装程序并按提示操作；便携版解压后运行 `ClusterETA.exe`。桌面应用不需要在本机安装 Python，也不需要 AI 账户。

首次启动时输入已有 SSH 别名，或输入主机名和用户名，也可选择已有私钥路径。请先通过系统 OpenSSH 核对首次连接的主机指纹。持续监控要求严格的非交互式 SSH 登录；程序不保存密码。远端需要 Python 3.6 以上，且非交互环境的 PATH 中有调度器命令。没有服务器时也可以使用离线演示。

预览版包含系统托盘、桌面浮窗、开机启动、通知和深色模式。已有设置和历史仍保存在下述数据目录。卸载时先退出应用，再从 Windows 设置卸载；便携版先关闭开机启动，再删除解压目录。只有不再需要设置和历史时才删除独立的数据目录。

## 第一次使用

1. 输入能通过 SSH 非交互登录的服务器地址，例如 `user@login.example.edu`，也可以选择已有的 SSH 别名。
2. 点击测试并保存。应用会尝试识别调度系统，确认能读取队列后再保存。空队列也可以通过。没有服务器时可以直接看离线演示。

若配套命令仍无法区分多个调度器，在高级选项选定 Slurm、LSF 或 PBS。首次连接前，请先按集群说明确认主机指纹和登录方式。跳板机和密钥可沿用本机 OpenSSH 配置。程序不会要求你把密码写进配置。

已有用户无需重新登记。保留原数据目录和主机名称，避免丢失历史预测记录。升级时请先退出旧版，避免两个进程同时采集。

## 本机构建

需要 macOS 14 以上、Xcode 命令行工具和 /usr/bin/python3（3.9 以上）。远端需要 Python 3.6 以上及对应调度器命令。无需安装第三方 Python 库。

```sh
python3 -B -m unittest
./build.sh
open '.build/ClusterETA.app'
```

桌面浮窗由应用管理，支持拖动和隐藏。此版本为本机构建，使用临时签名，没有公证。首次打开没有配置时会显示连接页，以后从菜单栏进入。系统通知需用户允许，只对观察到的状态变化和超时风险提醒。首次采集到的历史失败不会逐条通知。

## 配置和数据

每台主机配置唯一的 name、SSH 别名 target 和 scheduler（lsf、pbs 或 slurm）。可选 identity 指向本机已有的私钥文件。首次连接请先自行确认主机指纹。采集器严格核对主机密钥，每台主机一次只读 SSH 会话，不提交、更改或终止作业。只添加信任的登录节点。主机失败保留上次快照，标为过期，移除预测。作业消失不代表成功，终态取决于集群的记账权限与保留期。

配置、snapshot.json 和 history-v1.json 默认位于 ~/Projects/HPCMonitorData，均留在本地。菜单栏和浮窗共用同一份快照。运行 `python3 -B collect.py` 可手动采集一次。请勿将含有作业信息的输出提交到仓库。

## 进度从哪里来

- WRF 自动检查可确认归属的唯一工作目录，读取 namelist.input 与最新的 d01 计时日志。可用 wrf 字典将作业 ID 映射到远程目录。
- 一般作业可将 progress.py 随脚本部署，在单个主进程中调用 `from progress import report` 和 `report(done, total, "case-v1")`，或执行 `python3 progress.py 30 100 --workload case-v1`。建议每分钟最多写一次，写入登录节点可见的 ~/.hpc-progress。需能匹配调度器 ID 和启动时间。计数可为批次、字节或已处理文件数。报告工具需由作业显式调用。
- 可配置 workloads 按完整作业名指定可比工作负载。只有同主机、同任务类别、同资源描述下有至少三条耗时超过当前耗时的成功记录时，才使用历史中位数和范围。请自行区分数据量、硬件和模型版本。
- 实时预测（包括单个 WRF 模拟）至少需要本次运行在三个不同时间点的新读数，按最近最多八个采样点的分段速度中位数估算。超过 30 分钟的旧进度不参与速度计算。三次新上报连续至少 15 分钟无变化会提示疑似停滞。排队或作业组用时无法确定时，剩余时间显示未知。申请时限仅用于超时提醒。
- 可选 cycles 按作业 ID 设置 name、group、folder、stamps（同一实验按顺序排列的最多 500 个目录名）。每轮需有 COMPLETE.json，包含对应 group、stamp 和 PASS 状态。至少有三段有效且可比的间隔才估算。间隔可来自本次运行或可比历史，部分情况下会结合两者。当前轮耗时超过近期典型用时，或证据不足时，剩余时间显示未知。结果代表最后一轮的预计时间，未计后处理。
- 可选 campaigns 数组按 name、path、size、generations、run 读取分代实验检查点，要求此前各代完整，每代工作量相近。可设 paused。顶层 summaries 数组可用 name、file 读取带 checked_bjt 和 completed、total 的项目简报。汇总行独立展示，不重复计入调度器任务数。检查点估计不能代替科研验收。

## 作业组与分代实验

桌面应用会将同一主机上可见的数组子任务合并展示。概览计入每个实际作业，包括控制作业。作业组用 ×N 显示当前可见的运行中作业数，展开可查看原始编号和状态。在主机配置中添加 `groups` 可关联一个批次或它的控制作业。以下示例采用当前批次专用的命名。

```json
{
  "groups": [{
    "name": "夏季集合模拟",
    "campaign": "夏季实验",
    "members": ["summer26-wrf"],
    "controllers": ["summer26-controller"],
    "jobIds": ["123_7"],
    "controllerIds": ["456"]
  }]
}
```

每组须有唯一 `name`。可选的 `campaign` 须与同一主机的 `campaigns[].name` 完全一致。`members` 和 `controllers` 是可选的作业名前缀列表，忽略大小写，前缀须匹配完整名称或以 `.`、`_`、`-` 为边界。`jobIds` 和 `controllerIds` 是可选的调度器作业编号列表，按原编号精确匹配。后续提交的作业可沿用本批次专用前缀。多重匹配的作业单独显示。单凭作业分组无法确定进度和用时。

兼容的 WRF 分代实验可将 `receiptLayout` 设为 `generation-v1`，并填入完全一致的运行标识字符串 `runId`。`path` 指向远端检查点，可用绝对路径或 `~/`。采集器读取实验发布的提交意图、计分和质控回执，以及验收台账。可按准确的数组编号和名称自动关联 Slurm、LSF 或 PBS 子任务。每代最多 128 个成员，最多 128 代，合计最多 4096 个成员。已计算进度包含通过回执核验的当前计分，「已验收」计数反映实验流程已登记验收的计分。科研验收另行进行。每台主机的实验共用 20 秒读取和核对回执元数据的预算。预算耗尽、证据缺失或不一致时，进度可能显示未知。

剩余时间会标明使用实时进度、可比历史，还是两者结合。有足够证据时也显示估算范围。分代实验用相邻已核实各代的实际耗时，至少有三段有效间隔才估算本代和后续各代。如果比本代当前用时更长的历史记录少于两条，总剩余时间显示未知，仍可能单独给出后续各代的估计范围。

## 状态通知

桌面应用可提醒作业状态变化。在通知设置中启用 Bark，即可同时在 iPhone 接收。推送包含已配置的展示标签、状态和可用进度。调度器作业名和编号、主机信息、文件路径和日志保留在采集端。电脑休眠时，可在集群上用 cron 定时运行独立推送脚本。[Bark 与集群端配置说明](docs/notifications.md)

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

## 命令行和 AI 工具

无需账户或 AI 工具。执行 `python3 -B hpcmon.py demo` 可使用模拟数据试用。Mac 构建后执行 `open -n ".build/ClusterETA.app" --args --demo` 可单独打开离线演示。Windows 命令行可使用 `py -3`。

首次配置可用 `python3 -B hpcmon.py init --name Lab --target lab-login --scheduler slurm`，替换为真实 SSH 别名与调度器。已有配置不会被覆盖。`check` 检查配置，`refresh` 连接集群采集一次，`list` 和 `status 12345 --host Lab` 只读取快照。命令行文本视图将超过 30 分钟的快照标为过期，JSON 保留原始时间。

可在每台主机中用 `plugins` 选择进度来源。省略时保持旧行为，空列表只读调度器。参阅[适配器说明](docs/ADAPTERS.md)和[可选 AI 接入](docs/AI.md)。退出应用后可移除编译出的应用包，配置和历史记录独立保留。

## 后台任务

本机进程使用顶层 `backgroundTasks` 列表，远程进程使用对应主机的 `hosts[].backgroundTasks`。任务状态 JSON 包含 `host`、`pid`、`started_utc`、`updated_utc`、`status`、`done`、`total` 和 `phase`。例如 `done: 25`、`total: 100` 表示 100 个单位中完成 25 个。通过 `expected` 绑定本次运行，通过 `script` 和 `args` 核对进程身份。`exitFile` 使用独立路径记录退出状态。配置 `manifest` 时，清单文件的 SHA-256 必须与状态 JSON 中的 `manifest_sha256` 一致，且状态的 `phase` 必须为 `ready`。普通重试请单独绑定新身份和路径。

ClusterETA 可在同一次采集中根据同一台主机上的回执识别恢复。如果接替任务覆盖了原状态文件，请保留原任务的 `expected` 绑定和本次启动专用的 `exitFile`。原退出文件须证明任务在接替和验收开始前已经失败。验收应配置准确的身份以及各自独立的状态和退出文件。两份回执须显示计数已满、状态已完成且清单为 `ready`，并使用相同的清单路径、SHA-256 和总量。回执还须匹配一个已配置的工作摘要或至少两个已配置的工作标识。验收完成时间不得早于接替任务完成时间，验收退出文件须在验收完成时或之后记录成功。

断点续跑可以用同一 PID 写出两份回执。两份回执的启动时间须不同，接替回执须包含 `resumed: true`，双方须记录相同且有效的 `parent_sha256`，配置的工作字段也须相容。

```json
{
  "hosts": [],
  "backgroundTasks": [
    {
      "id": "example-01",
      "name": "example task",
      "file": "/example/status.json",
      "expected": {
        "host": "example-host",
        "pid": 12345,
        "started_utc": "2026-01-01T00:00:00Z"
      },
      "script": "/example/task.py",
      "args": [
        "--batch",
        "one"
      ],
      "exitFile": "/example/exit.txt",
      "manifest": "/example/inputs.json",
      "total": 100,
      "unit": "items",
      "stallSeconds": 900
    }
  ]
}
```

没有可靠总量时，只有状态明确报告成功，且本次退出码为 0 或清单校验通过，才能标记完成。预计时间使用同一次运行的增量进度。采集器只读取指定证据并检查对应进程，不扫描其他进程，也不需要调度器作业号。任务完成状态或预计时间不代表科研结果已经验收。

## 自定义日志进度

每次运行请新建日志，最后一行以整数计数和换行符结尾，数字不加千位分隔符。已有集群可离线修改进度规则。例如训练作业名为 `train_01`，工作目录中的 `run.log` 持续写入 `Step 23 / 100`，在高级设置填入作业名模式 `train*`、文件名 `run.log` 和标记 `Step`。组件会显示 23% 的进度。需要多个时间点才能预测剩余时间。多个作业共用工作目录时不会猜测日志归属。

### 简报过期与归档

默认按 30 分钟判断简报是否过期。采集器观察到至少 3 个不同的发布间隔后，取最近最多 5 个间隔的中位数，等待两个发布周期，最短 30 分钟，最长 48 小时。超过一天的断档会重新学习。可以在每个 `summaries` 条目设置 `intervalSeconds`（1 到 86400 秒）覆盖学习结果。作业和 ETA 仍按原来的时效检查。

若一份简报每次只跟踪一个活动批次，可设置 `"singleActiveBatch": true`。只在简报中有唯一明确运行的批次时，才把其他带有不同 `attempt`、`state: "unverified"` 和 `running_verified: false` 的非绑定指标移入归档。同一批次还没起步的零进度指标显示待启动。并行批次不要启用此选项。已归档指标按批次保留最后一份记录，可通过归档筛选和搜索查找。重新运行时回到正常列表。归档不表示验收成功。

`produced_awaiting_review` 表示待验收。已结束只表示当前能查到的组成员已退出，子作业的失败仍可查看。已核实的简报补跑可以在同一个简报条目中设置 `"replacements": [{"failed":"旧指标","failedId":"101","retry":"补跑指标","retryId":"102"}]`。两条记录的 `job_id` 和分母须匹配配置与工作范围，补跑须达到总量且明确为 `accepted` 或 `verified`。
