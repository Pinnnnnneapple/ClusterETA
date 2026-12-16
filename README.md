# HPC Monitor

[简体中文](README.zh-CN.md) · [Progress adapters](docs/ADAPTERS.md) · [Optional AI clients](docs/AI.md)

HPC Monitor shows running jobs, queue states and time-to-completion estimates across clusters. It reads scheduler records and progress reported by the application. It keeps the original failure visible when a verified retry succeeds.

**0.3 development preview.** The native desktop app is for macOS. The Python CLI runs independently of the app and requires no AI account. The Windows client path is experimental. No Windows installer is included.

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
open -n ".build/HPC Monitor.app" --args --demo
```

## Connect your first cluster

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
- For live macOS monitoring, open the app without `--demo`. It refreshes every ten minutes while running. Use the menu bar to open details, toggle the desktop panel, or quit. Build output is ad hoc signed for local use.
- To uninstall, quit the app and remove the locally built bundle. The data directory is separate. Keep it if you need your settings or history.

## Understanding predictions

For ordinary progress reports the estimator needs three distinct timestamps. It uses the median of recent interval speeds. Slow or irregular work can make estimates change. A historical fallback needs at least three comparable successful durations longer than the current elapsed time. Queued jobs have no finish estimate. A scheduler time limit is used only to warn of risk. A missing job is never inferred to have succeeded.

## Privacy and verification

The collector has no submit or cancel actions. It sends a read-only Python probe via SSH. The optional job reporter writes a small progress file when explicitly called by your job. Keep snapshots, host details, project labels and SSH keys out of Git. See [Security](SECURITY.md) and [Contributing](CONTRIBUTING.md). Run offline tests with `python3 -B -m unittest` on macOS or Linux.

[MIT license](LICENSE)
