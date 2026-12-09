# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

This is an automated rsync-based synchronization tool for scientific instrument data. It syncs data from remote VISSS (Video In Situ Snowfall Sensor) instruments and other equipment at various field sites to local storage, tracks the run status under `state/`, sends endpoint alerts to Mattermost and offers a terminal GUI.

## Core Architecture

### Main Scripts

1. **syncdata.py** - Main synchronization engine
   - Uses rsync over SSH to pull data from remote servers
   - Supports monthly sync (last 2 months) and daily sync (last 3 days); a single instrument can choose its range with `--days N` / `--months N`, or `--all` for the complete remote tree (`allSync`, status mode `all`; no hanging alarm)
   - Bare `syncdata` in an interactive terminal (stdin and stdout) opens the terminal GUI; with piped output it prints help and the instrument list
   - `syncdata realtime [instrument]` delegates to `realtimedata.main(instrument)` before the history log and the instrument load (no sync run); the console script `syncdata-realtime` uses `realtimedata.cli()`, which reads the command line
   - Implements file locking to prevent concurrent syncs of same instrument
   - Writes the run status of every run to `state/` (via syncstate.py)
   - Posts failure notifications to Mattermost (per-run messages, replaced by the endpoint alerts once armed)
   - Can execute post-processing scripts after every sync (also after failed ones)

2. **syncstate.py** - Run status and events
   - One JSON status per instrument under `state/<instrument>.json`, one event per line in `state/events.jsonl`
   - Atomic writes (temp file with hostname+pid, fsync, `os.replace`) because `state/` lives on NFS
   - A status problem is printed but never raised: writing the status must never stop a sync
   - `StatusTracker` keeps a heartbeat alive from a daemon thread, so the GUI can tell an active run from a finished one

3. **alerts.py** - Endpoint alerts, replay and problem report
   - One disturbance per endpoint (host:port) instead of one message per instrument and run
   - Opens after 2 failed runs in a row, closes after 2 successes, reminds every `alertsReminderHours` (default 24, `0` = never) with the duration; there is no acknowledge or mute (move the instrument JSON away to stop its alerts)
   - Channels stay apart: every message goes to the channel of its instrument (`channel` in the instrument JSON) and names only the instruments of that channel. A pile-up (`alertsBulkThreshold`, default 5, instruments failing at once) is counted and sent per channel (`bulkGroups`, `state["bulk"][channel]`); a dead cron (no run for `cronMaxAge`, default 2 h) goes to `overviewChannel` or, without it, to every instrument channel; the overview report only goes to `overviewChannel` (no guessing from instrument channels). They remind at the reminder interval and resolve with a message
   - No new data (`checkData`): opens after 2 runs in a row with result `no_new_data`, resolves after 2 runs with data, reminds at the reminder interval, like a lost connection; every run is counted once; it assumes every instrument delivers at each run. Runs hanging longer than 2 h (`hangMaxHours`, in config.json or per instrument) and realtime files older than 2 h (`realtimeMaxAge` override) are alarms of their own
   - State in `state/alerts.json` so cron runs survive; `evaluate` holds `syncdata.alerts.lock` (a long sync overlaps the alerts cron), an evaluation that cannot get it within 60 s is skipped
   - `--resend` and the GUI key `R` (`resendAll`) clear the "last announced" time of every open problem (`resetMessages`) and evaluate, so all of them are sent again (for testing)
   - `--replay logs/` simulates the logic on recorded history logs; `--overview` reports problems to Mattermost (only when something is wrong, not daily)
   - Mattermost messages start with `ERROR: ` (problems) or `RESOLVED: ` (the end of a problem), see `deliver`; a busy lock (a long sync still running) sends no message
   - Until `"alertsDryRun": false` is set in config.json, alerts.py only logs what it would send

4. **statusview.py** - Shared view data (plain strings, no textual)
   - The POST column (`postLabel`): result of the instrument's `postProcess` script (state/post/<instrument>.json, written by `runPostProcess`); a failure lifts the row, shows in the disturbances and is alerted (`checkPost`, kind `post`, to the instrument channel)
   - The REALTIME column (`realtimeLabel`): last fetch result plus the age of the newest realtime file against `realtimeMaxAge` (ok / STALE / fetch failed / fetching / never fetched / -); a stale or failing fetch lifts a healthy row to a warning
   - `renderHtml`/`writeStatusHtml`: the same view as one static HTML page (`statusHtml` in config.json), written atomically after every `syncdata` run and every `syncdata-alerts` run, never raising; `syncdata status --html FILE` writes it once
   - Builds the summary, per-instrument rows (alphabetical, with a `severity` that the GUI colours) and disturbance lines (endpoints with their instruments, silent cron, pile-up) used by the GUI and `syncdata.py status`

5. **synctui.py** - Terminal GUI (textual)
   - Reads only `state/` every 1.5 s, never syncs and never locks
   - List on top, detail pane below that follows the cursor and refreshes every 1.5 s (status, current file, whole error, the instrument's recent events, log of GUI-started syncs); the log and events viewers are modal with a Back button
   - Key bindings: s sync 3 days, S sync 2 months, F sync all data (starts at once, can take hours), x stop (SIGTERM to the run, which kills rsync and writes the result `cancelled`; only on the host that runs it), R resend warnings (`alerts.resendAll`, in a worker thread), c cron on/off (`"cronEnabled": false` in the instrument JSON, set by `syncstate.setCronEnabled`, which rewrites the file atomically and keeps key order and indentation, or by hand: skipped by cron/daily/hourly for all and by realtime for all, no alerts, shown magenta "paused"; manual syncs still work), l log, e events, q quit; started syncs run detached (`start_new_session=True`)
   - state/ is read in worker threads (NFS) and not while a viewer is open; the cursor stays on the same instrument when rows are re-sorted
   - An instrument is its JSON: statuses without a file in `instruments/` are hidden (all are shown when no JSON is readable at all)
   - Disturbances sit above the table

6. **realtimedata.py** - Real-time status fetcher
   - Runs standalone (`syncdata-realtime`, own 10-min cron) or via `syncdata realtime [instrument]`
   - Uses SCP (via paramiko) to fetch status files and reports
   - Writes its run status to `state/realtime/<instrument>.json` (a status of its own, so the data status is not overwritten; `StatusTracker(..., realtime=True)`), and the GUI shows it in the REALTIME column; its outcomes still feed the endpoint alerts (counted as `<instrument>#realtime`)
   - Loads the instrument configs via the shared `syncdata.loadInstruments` (unreadable ones are reported and skipped); keeps its own `ROOT` module global
   - `scp.get(..., preserve_times=True)`: the stale check reads the mtime of the fetched files, the fetch time would hide a frozen camera
   - Configured via optional `realtimeFiles`, `realtimeReport`, and `realtimePath` keys in instrument JSON

### Configuration System

Instrument configurations live in `instruments/*.json`. Each file defines:
- SSH connection parameters (user, host, sshOptions including port)
- Paths (remotePath, localPath - can be lists for multiple sources/destinations)
- Directory structure patterns (monthString, dayString using strftime format)
- Sync scheduling (hoursForDaySync, hoursForMonthSync arrays)
- Post-processing hooks (CallOnComplete, CallOnCompleteSSH, etc.)
- Mattermost channel for error notifications
- Optional `"postProcess": {"command", "ssh", "timeout", "log"}`: run by `runPostProcess` after a sync with new data only, waited for, result in `state/post/`; complicated instruments use their own worker that watches `lastDataAt` and `running` in the status file (no trigger file, the worker's result is not our business; see README "Post-processing and workers")
- Optional `"cronEnabled": false`: out of every automatic run and of the alerts, manual syncs still work (`syncstate.cronDisabled`)

File naming convention: `<instrument_name>@<site_code>.json` (e.g., `visss1_leader_data@icn.json`)

### Sync Modes

- **daily mode**: Syncs last 2 months for all or specified instrument
- **hourly mode**: Syncs last 3 days for all or specified instrument
- **cron mode**: Syncs based on current hour and instrument's hoursForDaySync/hoursForMonthSync schedules
- **instrument mode**: Syncs specific instrument (same as daily for that instrument), with optional `--days N` / `--months N` to choose the range
- **status mode**: Prints the current state from `state/` and exits (0 ok, 1 disturbance open, 2 no status data)

### Key Behavior Details

**Rsync command structure** (in `sync()`):
- Uses `/usr/bin/rsync -rlt --modify-window=2 --chmod=... --chown=:... --stats --timeout=45`, then `rsyncOptions` of config.json (all instruments), then those of the instrument JSON
- config.json sets `"rsyncOptions": "--size-only"`: the NFS file server behind /projekt1 overwrites the mtime of freshly written files with "now" 20-40 s after rsync set it (all files of a batch get the same ns; no cron, no permissions). The time check then rewrote the files of the last days at every run, endlessly. With `--size-only` a file of the right size only gets its time set (`.f..t`, no data write), which the server keeps; a remote change that keeps the size is not fetched
- `--info=progress2` is added when the local rsync supports it (>= 3.1.0, version-checked once); the percent is throttled into the run status (at most one write every 5 s)
- No `-v`: the file lists made up about half of the history logs (4.76 M lines in 59 days). Instead `--info=name1 --out-format='FILE %l %n'` marks the file names (with their length); `execute_stdout` keeps those lines out of the log and the status gets `currentFile` (throttled with the percent, reset when the folder is done), shown in the GUI table and detail pane; `lastFile`/`lastFileAt`/`lastFileRun` keep the newest transferred file across runs (`lastFileRun` = the `start` of the run, so the GUI can tell "last sync" from "earlier")
- SSH connection test performed before sync to validate multiplexing
- Empty directories are removed after sync

**Lock file mechanism**:
- Lock files named `syncdata.<instrument>.lock` in repository root
- Uses `filelock` library with 1-second timeout
- A busy lock writes a "locked" status snapshot and is never a disturbance; it never hides the active run's status

**Error handling**:
- Connection failures: Sends Mattermost notification with traceback (per-run, until armed)
- Zero-byte transfers: Sends Mattermost notification with rsync output (per-run, until armed)
- New bytes = rsync `Literal data` (not `Total transferred file size`, which also counts files only compared again after a changed time stamp on the server: a dead VISSS looked like GBs per run), minus the length of transferred files matching `newDataIgnore` (globs on the file name, in the instrument JSON or as default in config.json, otherwise none; the VISSS JSONs set `["*_status.txt"]`, the daily status file a VISSS writes also while it does not record); ignored files are not shown as the last file either
- Error kinds in the status: `connection`, `rsync_failed`, `partial`, `no_new_data`, `locked`, `cancelled` (SIGTERM; alerts ignore it)
- A remote folder that does not exist (rsync `change_dir` failure, e.g. the new day) is no error of its own: only the new bytes decide, so a run without them is `no_new_data`, which counts like a lost connection (red, in the pile-up, alert after 2 runs in a row)

**Directory structure syncing**:
- Monthly sync: constructs paths as `{remotePath}/{YYYY/MM}/`
- Daily sync: constructs paths as `{remotePath}/{YYYY/MM}/{DD}/`
- If both monthString and dayString are empty, sync the base path directly

## Common Commands

With the package installed (`pip install -e .`), the console scripts replace the old `python3 src/<module>.py` calls:

```bash
# Sync specific instrument (last 2 months)
syncdata visss1_follower_data@icn

# Sync specific instrument - last 3 days or last 2 months
syncdata visss1_follower_data@icn --days 3
syncdata visss1_follower_data@icn --months 2

# Sync ALL data of one instrument (complete remote tree, no date range)
syncdata visss1_follower_data@icn --all

# Sync all instruments - last 2 months
syncdata daily

# Sync all instruments - last 3 days
syncdata hourly

# Cron mode - hour-based scheduling
syncdata cron

# Print the current state (exit 0 ok, 1 disturbance, 2 no data)
syncdata status

# Terminal GUI
syncdata-tui

# Endpoint alerts (evaluate once), problem report, replay on old logs
syncdata-alerts
syncdata-alerts --overview
syncdata-alerts --replay logs/

# Fetch real-time status from all instruments
syncdata-realtime

# Fetch real-time status from specific instrument
syncdata-realtime visss1_leader_data@icn

# Fetch real-time status via the main command
syncdata realtime
syncdata realtime visss1_leader_data@icn

# Bare syncdata: opens the terminal GUI in an interactive terminal,
# lists the instruments when stdout/stdin is not a terminal (cron, pipes)
syncdata
```

## Dependencies

```bash
pip install requests filelock loguru paramiko scp textual
```

Or install the package: `pip install -e .`. The src
layout puts the importable code in `src/`; `pyproject.toml` defines the console
scripts `syncdata`, `syncdata-tui`, `syncdata-alerts` and `syncdata-realtime`.
Keep it editable: `findRoot()` in syncstate.py searches upwards from the
modules until `config.json` turns up (data stays in the checkout root), so a
site-packages install would break it. `tests/conftest.py` inserts `src/` into
`sys.path`, so the tests run from the checkout without an install.

## Testing Approach

Run the tests with `python3 -m pytest tests -q`. `tests/conftest.py` replaces ssh, rsync and Mattermost, so no real instrument or webhook is touched. The TUI tests need `textual` and are skipped when it is missing; the realtimedata tests stub paramiko when it is not installed.

When modifying the sync logic, be aware that:
- The tool is designed to run in cron and should handle transient failures gracefully
- Changes to rsync command construction (in `sync()`) affect all instruments
- Lock file handling is critical for preventing data corruption
- monthString/dayString parsing uses standard strftime - verify with edge cases like month boundaries
- Writing the status must never stop a sync: syncstate helpers never raise
- The alert state machine counts one outcome per run (deduplicated by the status timestamp)
