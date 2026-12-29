# ClusterETA

[简体中文](README.zh-CN.md) · [Progress adapters](docs/ADAPTERS.md) · [Optional AI clients](docs/AI.md)

ClusterETA shows running jobs, queue states and time-to-completion estimates across clusters. It reads scheduler records and progress reported by the application. It keeps the original failure visible when a verified retry succeeds.

**0.7.6 preview.** Desktop apps are available for macOS 14+ and Windows 10/11 x64. The Python CLI runs independently and requires no AI account.

Connection errors appear separately. In one report, failed metrics with the same nonempty `attempt` share one alert. Use a unique value per batch attempt. For an accepted retry, supply `retryOf` (original metric name), `retryJobId` (original job ID as a string), matching `retryUnit` values and distinct `job_id` values. Desktop notifications may include job IDs. Bark omits them.

Right-click a failed job in the details window to mark it handled or remove it. History lets you undo either action while the scheduler still reports the attempt. These choices stay on this device and keep new failures visible. They do not change server history or verify research outputs. See [linking a renamed retry](docs/retries.md).

While a linked retry is running normally, both desktops show a yellow retry label on the active job and fold the original failure. The new attempt keeps its progress and ETA. A fresh failure can alert again. See [retry configuration](docs/retries.md).

If a background retry finishes successfully without an explicit link to its registered predecessor, both desktops can clear the old warning using a shared work ID and verified exit records. [Automatic matching](docs/retries.md#automatic).

Pre-submitted backups can take over after a verified failure. A fresh progress receipt confirms the handoff. [Configure handoffs and duplicate summaries](docs/retries.md#handoffs).

## Download and quick start

Download the latest release: [macOS DMG](https://github.com/Pinnnnnneapple/ClusterETA/releases/latest/download/ClusterETA-macOS.dmg), [Windows installer](https://github.com/Pinnnnnneapple/ClusterETA/releases/latest/download/ClusterETA-Windows-Setup.exe), [Windows portable ZIP](https://github.com/Pinnnnnneapple/ClusterETA/releases/latest/download/ClusterETA-Windows-Portable.zip). Verify downloads against [SHA256SUMS.txt](https://github.com/Pinnnnnneapple/ClusterETA/releases/latest/download/SHA256SUMS.txt). macOS 14+ supports Intel and Apple Silicon, without local Python or Xcode. Open the DMG, drag ClusterETA to Applications, then launch it. The app is ad hoc signed; Gatekeeper may require approval in Privacy & Security. Windows 10/11 x64 builds are unsigned. Unzip the portable package before running it. Local settings and history stay in the data directory below.

Background monitoring needs a separate status JSON for each attempt. On Windows, use files you own on a fixed local drive, without reparse points. Windows local monitoring works in the installed bundle; CLI use requires the dependencies in `packaging/windows/requirements.txt`.

For source builds, run `bash packaging/macos/build.sh` and `bash packaging/macos/verify.sh .build/release/ClusterETA-macOS.dmg` on macOS; on Windows run `packaging/windows/build.ps1` and `packaging/windows/smoke.ps1` in PowerShell after installing the pinned requirements and Inno Setup. The build instructions below are for source users.

## Windows preview

Run the installer and follow the prompts, or unzip the portable package and run `ClusterETA.exe`. The desktop app needs no local Python or AI account.

On first launch, enter an existing SSH alias or a hostname and username; optionally select an existing private key. Verify the first host fingerprint with system OpenSSH. Monitoring requires a working, strict non-interactive SSH login; passwords are not stored. The remote host needs Python 3.6+ and scheduler commands on its non-interactive PATH. You can also try the offline demo without a host.

The preview includes a system tray, floating panel, launch at login, notifications and dark mode. Existing settings and history remain in the data directory described below. To uninstall, quit the app and uninstall it through Windows settings, or disable launch at login before deleting the unzipped portable folder. Remove the separate data directory only if you no longer need its settings and history.

## First launch on Mac

Enter a working OpenSSH alias or a target such as `student@login.example.edu`. Choose **Test & Save**. ClusterETA checks for a scheduler and reads the queue before saving, even if the queue is empty. When several queue commands coexist, the app checks companion tools. If the result is ambiguous, select the scheduler under advanced options. You can also start the offline demo without entering a host.

Use your existing SSH setup for keys or jump hosts. Verify the host key before connecting. No password is stored. Upgrading from HPC Monitor preserves the original settings and history. Quit the previous app before starting this one to avoid duplicate polling.

## Try it offline

Use Python 3.9 or newer. On Windows substitute `py -3` for `python3`.

```sh
python3 -B hpcmon.py demo
python3 -B hpcmon.py demo --json
```

These commands use synthetic observations and the same rate estimator as the live collector. They do not contact a cluster or load a personal config. The two running examples have 55 minutes and 4 hours 30 minutes remaining.

On macOS 14 or later with Xcode command line tools installed, build and launch a separate offline instance.

```sh
./build.sh
open -n ".build/ClusterETA.app" --args --demo
```

## Command-line setup

Use a trusted SSH alias. Verify its host key and noninteractive login outside the app. Check site policy before polling a login node. The remote host needs Python 3.6+ and the scheduler client on its noninteractive PATH.

```sh
python3 -B hpcmon.py init --name Lab --target lab-login --scheduler slurm
python3 -B hpcmon.py check
python3 -B hpcmon.py refresh
python3 -B hpcmon.py list
python3 -B hpcmon.py status 12345 --host Lab
```

- Replace the example alias, scheduler and job ID with your own. Supported schedulers are Slurm, LSF and PBS. Site-specific command variants and accounting permissions affect coverage.
- Only `refresh` in the example opens SSH. It performs one collection. The local views read the last snapshot and mark old data stale after 30 minutes. JSON output contains raw observations and the snapshot timestamp. Check freshness before using it.
- `init` creates the first config and refuses to overwrite an existing file. Extend the hosts list using [example.json](example.json). Set `HPC_DATA` to select an alternate private directory. The default is `~/Projects/HPCMonitorData`. Existing configurations and history stay in place.
- For live macOS monitoring, open the app without `--demo`. By default it refreshes every ten minutes while running. Use the menu bar to open details, toggle the desktop panel, or quit. Build output is ad hoc signed for local use.
- To uninstall, quit the app and remove the locally built bundle. The data directory is separate. Keep it if you need your settings or history.

## Understanding predictions

Desktop estimates identify the evidence used. You may see live progress, comparable history, or both, with an observed range when the evidence supports one. A live estimate for an individual WRF simulation needs three fresh readings at distinct times in the same attempt. Ordinary jobs can use a historical estimate with at least three comparable successful durations longer than the current elapsed time.

For jobs tracked by cycle receipts, the collector needs at least three valid comparable intervals from the current attempt or compatible history. It can combine historical intervals with compatible current intervals. Estimates cover the remaining recorded cycles. Queued jobs, unavailable or stale evidence, and unusually long current cycles can leave the ETA unknown. Scheduler time limits support timeout warnings. A missing job is never inferred to have succeeded.

## Job groups and campaigns

The desktop apps group visible members of a scheduler array on the same host. The overview counts individual jobs, including controllers. The ×N badge shows the number of visible running members in a group. Expand a group to see their job IDs and states. Add `groups` inside a host to link a batch or attach its controller jobs. This example uses run-specific names.

```json
{
  "groups": [{
    "name": "Summer ensemble",
    "campaign": "Summer study",
    "members": ["summer26-wrf"],
    "controllers": ["summer26-controller"],
    "jobIds": ["123_7"],
    "controllerIds": ["456"]
  }]
}
```

Each group needs a unique `name`. The optional `campaign` matches a `campaigns[].name` on this host exactly. `members` and `controllers` are optional lists of case-insensitive job name prefixes that must end at the full name or before `.`, `_`, or `-`. `jobIds` and `controllerIds` are optional lists of exact scheduler IDs. Use stable, run-specific prefixes for future jobs. Ambiguous matches stay separate. Grouping alone leaves progress and duration unknown.

Campaigns can still read legacy checkpoints with `name`, `path`, `size`, `generations` and `run`. Set `receiptLayout` to `generation-v1` and set `runId` to the exact run string to read compatible WRF campaign receipts. `path` points to the remote checkpoint and uses an absolute path or `~/`. The format needs the campaign's intents, score and QC receipts, and acceptance ledgers. Receipt-based worker linking uses exact Slurm, LSF, or PBS array IDs and names. Each dimension is capped at 128 and the product at 4,096. Computed progress includes current scores backed by verified receipts. The accepted count tracks scores recorded by the campaign as accepted. Scientific acceptance remains a separate assessment. Progress can be unknown if evidence is missing or inconsistent, or if receipt replay uses up the 20-second metadata budget shared by campaigns on the host.

Campaign ETA uses elapsed wall time between verified generations. With at least three valid intervals, it estimates the time left in the current generation and the time for later planned generations. If fewer than two past durations exceed the current generation's elapsed time, total ETA is unknown. A separate projection may still describe the later generations.

## Notifications

The desktop apps can notify you about status changes. Enable Bark in notification settings to also receive them on an iPhone. Bark gets configured display labels, status, and available progress. Scheduler names and IDs, host details, file paths, and logs stay in the collector. To receive alerts while your computer is asleep, you can run the one-shot sender on the cluster with cron. [Bark and cluster sender setup](docs/notifications.md#english)

## Privacy and verification

The collector has no submit or cancel actions. It sends a read-only Python probe via SSH. The optional job reporter writes a small progress file when explicitly called by your job. Keep snapshots, host details, project labels and SSH keys out of Git. See [Security](SECURITY.md) and [Contributing](CONTRIBUTING.md). Run offline tests with `python3 -B -m unittest` on macOS or Linux.

[MIT license](LICENSE)

## Background tasks

Use the top-level `backgroundTasks` list for local processes and `hosts[].backgroundTasks` for remote processes. A task reports a JSON status file containing `host`, `pid`, `started_utc`, `updated_utc`, `status`, `done`, `total`, and `phase`. The values `done: 25` and `total: 100` report 25 of 100 units. Configure `expected` to bind the status to the intended run, and `script` and `args` to verify its process identity. Use a separate `exitFile` path for the exit status. When `manifest` is configured, the file’s SHA-256 must match `manifest_sha256` in the status JSON and the status `phase` must be `ready`. For ordinary retries, bind the new identity and paths separately.

ClusterETA can recognize recovery from receipts collected on one host in a single poll. If a replacement overwrites the original status file, keep the original task’s `expected` binding and its launch-specific `exitFile`. That exit must show failure before both the replacement and verification start. Configure verification with its exact identity and its own status and exit files. Both receipts must report completion with full counts and the same `ready` manifest path, SHA-256 and total. They must agree on a configured work digest or at least two configured work identifiers. Verification must finish at or after replacement completion, and its exit file must record success at or after verification finishes.

A resumed run can publish both receipts with the same PID if their start timestamps differ, its replacement receipt reports `resumed: true`, both receipts carry the same valid `parent_sha256`, and their configured work fields are compatible.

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

Without a reliable total, mark a run complete only when it explicitly reports success and either its exit code is 0 or its manifest passes validation. ETA uses incremental progress from the same run. The collector reads only the specified evidence and checks the identified process; it does not scan other processes or require a scheduler job ID. A completed status or an ETA is not scientific acceptance of the results.

### Report freshness and archive

Reports start with a 30-minute freshness window. After three distinct publication intervals the collector uses twice the median of the last five or fewer gaps, bounded to 30 minutes through 48 hours. A gap over a day resets learning. Set `intervalSeconds` (1–86400) on a `summaries` entry to specify its cadence. This does not extend scheduler or ETA freshness.

For a report with only one active batch at a time, set `"singleActiveBatch": true`. With exactly one verified running batch, unbound metrics from other attempts marked `state: "unverified"` and `running_verified: false` go to the searchable archive. Zero-count inactive steps in that running attempt show as pending. Leave this off for parallel batches. The archive retains the last record per retired metric and attempt locally. A returning live record takes precedence. Archival does not establish acceptance.

Use `produced_awaiting_review` for pending review. Ended groups describe observed members only. Their failures remain visible. To link a known report retry, add `"replacements": [{"failed":"old","failedId":"101","retry":"new","retryId":"102"}]` to that summary source. Both job IDs must match the report's `job_id` fields for the same workload and denominator. The replacement must have full counts and an explicit `accepted` or `verified` verdict.
