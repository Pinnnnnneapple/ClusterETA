# Built-in adapters

A host selects one scheduler. Run `python3 -B hpcmon.py plugins` to list the supported names. The following fragment shows an example host.

```json
{"name":"Lab","target":"lab-login","scheduler":"slurm","plugins":["wrf","progress"]}
```

Omit plugins to preserve all existing readers. An empty list uses only the scheduler. When two readers match, later readers may supply more specific progress. Configuration cannot import arbitrary executable plugins.

| Order | Reader | Evidence |
| --- | --- | --- |
| 1 | wrf | Model clock from rank-zero domain 1 log and simulation length from namelist.input in a unique work directory |
| 2 | progress | Timestamped counters from the optional progress.py reporter |
| 3 | campaigns | Configured generation checkpoint with fixed size and generation count |
| 4 | cycles | Ordered COMPLETE.json receipts for one named job and campaign |

For custom work, copy progress.py to the remote project and call `from progress import report`, then `report(completed, total, "case-v1")` from one rank after a unit finishes. Keep updates at most once per minute. The reporter must share its home directory with the login host. Supply a distinct workload key for different inputs, resources or model versions.

For a new scheduler, add a read-only function to probe.py and register it in SCHEDULERS. A job must have a string id, name and state. Preserve array indices. A command failure must raise ProbeError, whereas a verified empty queue returns an empty list. Return elapsed time and limits in seconds when known. Never send raw command lines, credentials, or log contents back to the local snapshot.

For a new progress reader, add a function accepting rows and config to sources.py and register it in READERS. Use only the Python 3.6 standard library on the remote side. Return counters as done and total, and stamp as Unix seconds. Validate identity, ownership and freshness, bound file reads and keep unknown values absent. Mirror supported identifiers in settings.py. Test missing files, stale or corrupt input, restarts and ambiguous IDs with synthetic fixtures.

## Optional log rule

For a job that writes `Step 23 / 100` or `Step: 23/100`, add this field to its host configuration or use advanced settings.

```json
{"logRule":{"pattern":"train*", "file":"run.log", "marker":"Step"}}
```

The pattern matches the case-sensitive scheduler name using `*` and `?`. File is a single filename in the job's working directory. The marker is literal. Use a fresh log for each run. End the last line with the counter (plain integers without grouping separators) and a newline. Existing rules can be edited offline. The reader cannot independently prove which run produced an old line in a reused file. A shared or uncertain directory, old file, or unrecognized format leaves progress unknown. The rule is independent of the built-in plugin list. Cycle receipts take priority, followed by explicit progress reports, WRF and then this rule.
