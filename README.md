# Syncdata

Automated rsync-based data synchronization tool for scientific instruments. Syncs data from remote servers to local storage while preserving file timestamps and permissions.

## Overview

This tool synchronizes data from various VISSS (Video In Situ Snowfall Sensor) instruments and other scientific equipment deployed at different locations (Incheon, Ny-Alesund, Hyytiala, etc.) to local storage.

## Requirements

- Python 3.6+
- Required packages:
  - `requests`
  - `filelock`
  - `loguru`
  - `paramiko` (for realtimedata.py)
  - `scp` (for realtimedata.py)
  - `textual` (for the terminal GUI)

Install dependencies:
```bash
pip install requests filelock loguru paramiko scp
```

The importable code lives in `src/` (src layout per the Python packaging
guide); `config.json`, `instruments/`, `state/` and `logs/` stay in the
checkout root. The modules find the data directory by searching upwards for
`config.json`.

Install the package with all dependencies and short commands (editable):
```bash
pip install -e .          # in the syncdata directory
```
This provides the console scripts `syncdata`, `syncdata-tui`, `syncdata-alerts`
and `syncdata-realtime`. They resolve `config.json`, `instruments/` and
`state/` in the checkout, so the package must stay installed editable (or run
via `python3 src/<module>.py`, which works the same way).

## Usage

```bash
# Sync a specific instrument (syncs last 2 months)
syncdata <instrument_name>

# Sync a specific instrument - choose the range
syncdata <instrument_name> --days 3
syncdata <instrument_name> --months 2

# Sync ALL data of one instrument: the complete remote tree, no date range (can take hours)
syncdata <instrument_name> --all

# Sync all instruments - last 2 months (daily mode)
syncdata daily

# Sync all instruments - last 3 days (hourly mode)
syncdata hourly

# Cron mode - syncs based on hour-specific schedules defined in config
syncdata cron

# Print the current state without the GUI (exit 0 ok, 1 disturbance, 2 no data)
syncdata status

# Terminal GUI (reads only state/, never syncs itself);
# bare `syncdata` in a terminal opens it too
syncdata-tui

# Fetch the realtime data of all instruments (or of one)
syncdata realtime
syncdata realtime <instrument_name>

# Endpoint alerts - evaluate once (called from cron or after sync runs)
syncdata-alerts

# Check and report problems to Mattermost (only sends when something is wrong)
syncdata-alerts --overview

# Simulate the alerts on recorded history logs
syncdata-alerts --replay logs/

# List available instruments
syncdata
```

### Examples

```bash
# Sync one instrument
syncdata visss1_follower_data@icn

# Run in cron mode (typically called from crontab)
syncdata cron
```

## Configuration

Instrument configurations are stored as JSON files in the `instruments/` directory, named `<instrument_name>@<site_code>.json`. Site-specific configs are git-ignored; to add an instrument, copy the template and edit it:

```bash
cp "instruments/template@site.json.example" instruments/myinstrument@site.json
```

Files not ending in `.json` (such as the template) are ignored by the scripts. `realtime*` keys are optional.

### Configuration File Format

```json
{
  "user": "username",
  "host": "remote.server.com",
  "sshOptions": "-p 22",
  "rsyncOptions": "--exclude='*.txt' --compress",
  "CallOnComplete": "",
  "CallOnCompleteSSH": "",
  "CallOnCompleteTimeout": 1200,
  "CallOnCompleteLog": "/path/to/logfile.log",
  "CallOnCompleteWait": false,
  "remotePath": "/remote/data/path/",
  "localPath": "/local/data/path/",
  "monthString": "%Y/%m",
  "dayString": "%d",
  "hoursForDaySync": [1, 3, 5, 7, 9, 11, 13, 15, 17, 19, 21, 23],
  "hoursForMonthSync": [13],
  "channel": "",
  "chmod": "F644,D755",
  "group": "drops"
}
```

### Configuration Options

| Option | Description |
|--------|-------------|
| `user` | SSH username for remote connection |
| `host` | Remote server hostname (can be a list for multiple hosts) |
| `sshOptions` | Additional SSH options (e.g., `-p 2201` for custom port) |
| `rsyncOptions` | Additional rsync options (e.g., `--exclude`, `--compress`); they come after the global `rsyncOptions` of config.json |
| `remotePath` | Path to data on remote server (can be a list) |
| `localPath` | Local destination path (can be a list) |
| `monthString` | strftime format for monthly subdirectories (e.g., `%Y/%m`) |
| `dayString` | strftime format for daily subdirectories (e.g., `%d`) |
| `hoursForDaySync` | List of hours (0-23) when daily sync should run in cron mode |
| `hoursForMonthSync` | List of hours (0-23) when monthly sync should run in cron mode |
| `cronEnabled` | Optional. `false` takes the instrument out of all automatic syncs (`syncdata cron`, `daily`, `hourly` for all, `syncdata-realtime` for all) and out of the alerts; manual syncs (`syncdata <instrument>`, GUI) still work. Set it with an editor or with `[c]` in the GUI; removing the key (or `true`) puts it back |
| `postProcess` | Optional block for simple instruments: `{"command": "...", "ssh": "", "timeout": 1200, "log": "logs/post_<instrument>.log"}`. `syncdata` runs the command after a sync that brought new data, waits for it, and records the exit code, duration and the end of its output in `state/post/<instrument>.json`. The GUI shows it in the POST column; a failure (exit code not 0, or timeout) lifts the row to a warning and sends a Mattermost message to the instrument's channel (repeated at `alertsReminderHours`, and one when it works again). Details below |
| `CallOnComplete` | Script to execute after successful sync |
| `CallOnCompleteSSH` | SSH command prefix for remote script execution |
| `CallOnCompleteTimeout` | Timeout in seconds for post-sync script |
| `CallOnCompleteLog` | Log file for post-sync script output |
| `CallOnCompleteWait` | Whether to wait for post-sync script to complete |
| `channel` | Mattermost channel for notifications (empty to disable) |
| `chmod` | rsync `--chmod` value for transferred files/dirs (default: `F644,D755`) |
| `group` | Local group ownership for transferred files (default: `drops`; set to `""` to disable, as in the template) |

## Realtime Data Tool

The `realtimedata.py` script fetches real-time status files and reports from instruments via SCP.

### Usage

```bash
# Fetch real-time data from all configured instruments
python realtimedata.py

# Fetch real-time data from a specific instrument
python realtimedata.py <instrument_name>
```

### Realtime Configuration Options

Add these options to instrument JSON files to enable real-time data fetching:

| Option | Description |
|--------|-------------|
| `realtimePath` | Local directory to store fetched files |
| `realtimeFiles` | List of remote file paths to fetch |
| `hangMaxHours` | Hours a sync may run before the "possibly hanging" alarm opens (default `2`). In `config.json` for all instruments, or in an instrument JSON for that one |
| `realtimeMaxAge` | Alarm threshold in s: newest fetched realtime file older than this (default 7200 = 2 h) raises a freshness alarm for the realtime files |
| `newDataIgnore` | Globs on the file name whose bytes are no new data for the no-new-data alarm, e.g. `["*_status.txt"]`; the default for all instruments can be set in config.json, without either every file counts |
| `realtimeReport` | Remote command to generate a status report (output saved as HTML) |

### Example Configuration

```json
{
  "realtimePath": "/path/to/realtime/files/",
  "realtimeFiles": ["/remote/path/status.txt", "/remote/path/latest.jpg"],
  "realtimeReport": "/home/user/scripts/generate_report.sh"
}
```

## Rsync Behavior

The tool uses rsync with the following default options:
- `-r` - Recursive
- `-l` - Copy symlinks as symlinks
- `-t` - Preserve modification times
- `--chmod=F644,D755` - Set permissions on transferred files/dirs (configurable via `chmod` key)
- `--chown=:drops` - Set group ownership on transferred files (configurable via `group` key)
- `--stats` - Show transfer statistics
- `--timeout=45` - I/O timeout in seconds

`rsyncOptions` in `config.json` adds options for every instrument (before the instrument's own `rsyncOptions`). Here it is `"--size-only"`: the NFS file server behind /projekt1 overwrites the modification time of freshly written files 20-40 s after rsync set it, so the time check rewrote the files of the last days at every run. With the size alone a file of the right size only gets its time set, which stays. A remote change that keeps the size is not fetched.
- `--info=progress2` - Transfer progress in percent (only when the local rsync supports it, >= 3.1.0; the progress is written into the run status and shown in the GUI)

Verbose output (`-v`) was removed on purpose: the file lists made up about half of the history logs (4.76 M lines in 59 days). The live view of a running sync comes from `state/` instead.

## Lock Files

The tool creates lock files (`syncdata.<instrument>.lock`) to prevent concurrent syncs of the same instrument. Lock files are automatically managed using the `filelock` library.

## Notifications

### Per-run messages (legacy)

Failed syncs or zero-byte transfers can be reported to a Mattermost channel. Configure the `channel` option in the instrument JSON file to enable notifications. Set `mattermostWebhookUrl` in `config.json`; it is not stored in the repository.

### Endpoint alerts (alerts.py)

One disturbance per endpoint (host and port) instead of one message per instrument and run:

- opens after 2 failed runs in a row, closes after 2 successful ones
- messages start with `ERROR:` (a problem, also the reminders) or `RESOLVED:` (the end of a problem), so they can be told apart in the channel
- reminds every 24 h while open (`alertsReminderHours` in `config.json`, `0` = no reminders, only the open and resolve messages), with the duration in the message
- a busy lock means "already running" and is never a disturbance
- no new data is handled like a lost connection: a run that transferred no new bytes has the result `no_new_data` (red in the GUI). After 2 such runs in a row the instrument gets an `ERROR:` message ("without new data for ..."), reminders at `alertsReminderHours`, and `RESOLVED:` after 2 runs with data. It assumes that every instrument delivers new data at every run (hourly). A remote folder that does not exist is no error of its own, only the bytes count. New bytes are rsync's `Literal data` (files that rsync only compares again, e.g. after a changed time stamp on the server, bring none), without the files matching `newDataIgnore` (e.g. `["*_status.txt"]` for the daily status file a VISSS writes also while it does not record). Many instruments without data at once also count for the pile-up alarm
- a run hanging much longer than usual (2 h) is an alarm of its own
- realtime files that stopped updating are an alarm of their own: newest fetched file older than 2 h (per-instrument override `realtimeMaxAge`, s). Catches frozen sensors that still accept scp connections without producing new files. Resolves on its own when new files arrive
- the realtime fetches (realtimedata.py) feed the same endpoints

`syncdata-alerts --resend` announces every problem that is currently open again (it clears the "last announced" times and evaluates), which is handy for testing the Mattermost messages. Until `"alertsDryRun": false` is set in `config.json`, messages that would be sent are only printed into the history log. `alerts.py --replay logs/` simulates the new logic on recorded history logs, so the message count can be compared before arming. There are no mute or acknowledge keys: to pause an instrument for a while press `c` in the GUI (no cron syncs, no alerts, manual syncs still work); to remove one that is gone for longer, move its JSON file out of `instruments/` (manually), and it disappears from the GUI; to stop all of them, set `"alertsDryRun": true`; to get fewer reminders, set `alertsReminderHours` (`0` = none).

`alerts.py --overview` reports problems to Mattermost - only when something is wrong (an open disturbance or no new data for a day); everything fine means no message.

## Run Status (state/)

Every sync writes its status to `state/<instrument>.json`, every realtime fetch to `state/realtime/<instrument>.json` (a status of its own, so a fetch does not overwrite the status of the data sync), and one line per event goes to `state/events.jsonl`. The status files are written atomically (temporary file, fsync, rename), and a status problem never stops a sync. A PID is only meaningful together with its hostname, and readers have to tolerate delays because `state/` lives on NFS. The terminal GUI and `syncdata.py status` read only this directory.

## Post-processing and workers

Two ways to process new data (quicklooks and the like). Both only react to **new data**.

- **Simple instruments:** put a `postProcess` block into the instrument JSON (see the table above). `syncdata` runs it after the sync, waits for it, and shows and alerts its result.
- **Complicated instruments:** run your own worker and let it watch the status file `state/<instrument>.json`, which `syncdata` writes anyway. `syncdata` does not care what the worker does afterwards, and nothing about the worker is shown or alerted. The fields a worker can rely on:

| Field | Meaning |
|-------|---------|
| `lastDataAt` | ISO time (UTC) when data last arrived. **Changes whenever new data was transferred**: compare it with the value you processed last |
| `running` | `true` while a sync of this instrument runs (the file is rewritten every 20 s then). Wait for `false` before you process, so the sync is complete |
| `result` | How the last run ended (`ok`, `partial`, `no_new_data`, ...) |
| `lastFile`, `lastFileAt`, `lastFileRun` | The newest transferred file (path relative to the synced folder), when, and the `start` of the run that transferred it |

Poll the file every few seconds and compare `lastDataAt` (its modification time changes with every heartbeat, so do not watch that; `inotify` is unreliable on NFS anyway). Do not rely on a list of files: scan the data yourself for what is newer than your last run. The status files are replaced atomically, so reading never sees half a file.

## Terminal GUI (synctui.py)

Run it on the server via ssh (`pip install -e .` first, then `syncdata-tui` — bare `syncdata` in a terminal opens it too). It reads only `state/` every 1.5 s and never syncs itself:

![syncdata terminal GUI](docs/syncdata-tui.png)

Schematic view with a few disturbances:

```
syncdata   running: 2   disturbances: 2   last cron: 13:04 (11 min)
hyy :2204/:2205  Connection refused  for 23 h  5 instr. (visss1.., visss2..)  reported
pile-up: 6 instruments failing at once: visss1_.., visss2_.., ...
INSTRUMENT            STATUS       POST      SOURCE  CURRENT / LAST                    LAST FILE                  REALTIME
visss3_leader_data    conn. error  -         cron    for 14 h  Connection refused      f_0031.jpg  (earlier)    STALE 3 h
visss2_leader_data    running      ok 2026-11-05 13:04 cron 2026/11/05  142 MB  f_0042.jpg    f_0042.jpg  (this sync)  ok 4 min
─ visss3_leader_data ───────────────────────────────────────
Status:   conn. error    Result: connection
Last error: Connection refused
Recent events: ...
[s] Sync 3 days [S] 2 months [x] Stop [l] Log [e] Events [q] Quit
```

The rows are alphabetical and coloured by state (red error, yellow warning, green running, magenta paused); the disturbances (one line per endpoint with the affected instruments, a silent cron, a pile-up of failures) stand above the table. The detail pane below the list follows the cursor and updates every 1.5 s: status, current file, the whole last error, the instrument's recent events and the log of syncs started from the GUI. The REALTIME column (the last one) shows the last realtime fetch together with the age of the newest fetched realtime file: `ok 4 min`, `STALE 3 h` (older than `realtimeMaxAge`, default 2 h), `fetch failed (file 3 h old)`, `fetching`, `never fetched`, or `-` when the instrument has no realtime configuration; a stale or failing fetch turns a healthy row yellow. The POST column shows the post-processing script of the instrument (`postProcess`): `ok 2026-11-05 13:04`, `FAILED (exit 1)`, `TIMEOUT`, `running`, `never ran`, or `-`; a failure turns the row yellow, is listed above the table and is alerted. The LAST FILE column shows the newest transferred file without its folder; "(last sync)" / "(this sync)" means it came from the latest run, "(earlier)" (dimmed) from a previous one. All times are shown in the local time zone of the machine; finished runs and post-processing results show the clock time (`2026-11-05 13:04`), not "x ago".

| Key | Action |
|-----|--------|
| `s` / `S` | Sync the selected instrument: last 3 days / last 2 months |
| `F` | Sync ALL data of the selected instrument (complete remote tree, can take hours); starts at once |
| `R` | Resend all open warnings to Mattermost (same as `syncdata-alerts --resend`; with `alertsDryRun` on they are only logged, and the notice says so) |
| `c` | Take the selected instrument out of the cron syncs, or put it back (it sets or removes `"cronEnabled": false` in the instrument JSON, so an editor works too). A deactivated instrument is shown magenta as "paused", is skipped by `syncdata cron`, `daily`, `hourly` (for all) and `syncdata-realtime` (for all), raises no alerts, and can still be synced by hand (`s`, `S`, `F`, or `syncdata <instrument>`) |
| `x` | Stop its running sync (result `cancelled`, only on the host the sync runs on) |
| `l` / `e` | Full history log / events (Back button or Esc closes) |
| `q` | Quit |

Syncs started from the GUI run detached and survive closing the GUI; the output goes to `logs/hand_<instrument>.log`.

## Global Configuration

Global settings (webhook, SMTP) live in `config.json` in the repository root. It is git-ignored because it contains secrets; copy the template and edit it:

```bash
cp config.json.example config.json
```

| Key | Description |
|-----|-------------|
| `mattermostWebhookUrl` | Mattermost incoming webhook for failure notifications (empty/missing disables them) |
| `smtpServer`, `smtpPort` | SMTP server for e-mail notifications (default: `localhost`, `25`) |
| `senderEmail`, `smtpPassword` | Sender address and optional SMTP password |
| `root` | Base directory containing `instruments/` and `logs/` (default: found by searching upwards from the modules for `config.json`) |
| `alertsReminderHours` | Hours between reminders for a disturbance that stays open (default `24`; `0` = no reminders, only the open and resolve messages) |
| `statusHtml` | Path of an HTML page with the status table (same summary, disturbances, rows and colours as the GUI; plain, no scripts, reloads itself every minute). Written after every `syncdata` run and every `syncdata-alerts` run, atomically; nothing is written when the key is missing. `syncdata status --html FILE` writes it once |
| `alertsDryRun` | `true` (default): alerts.py only logs what it would send and the per-run messages stay active. `false`: arm the endpoint alerts |
| `cronMaxAge` | Seconds without any cron run before the cron alarm opens (default `7200`; only when cron statuses exist) |
| `alertsBulkThreshold` | Number of instruments failing at once that count as a pile-up and send one summary message (default `5`, `0` switches it off) |
| `overviewChannel` | Mattermost channel for the problem report (`alerts.py --overview`, only sends when something is wrong); without it the report is only logged. It is also where an instrument without a `channel` reports a pile-up; a dead cron goes to it, or to every instrument channel when it is not set. Everything else stays in the channel of its instrument |

All keys are optional; the file itself is optional.

## Crontab Setup

After `pip install -e .` the console scripts replace the old `python3 <module>.py` calls. Use the full path to the script if it is not on cron's PATH (e.g. `~/.local/bin/syncdata` for a user install):

Example crontab entry to run the data sync every hour (at minute 2):
```cron
2 * * * * /path/to/syncdata cron >> /path/to/syncdata/logs/syncdata.log 2>&1
```

Example crontab entry to fetch real-time data every 10 minutes (at minutes 1, 11, 21, ...):
```cron
1-59/10 * * * * /path/to/syncdata-realtime > /path/to/syncdata/logs/realtimedata.log 2>&1
```

Recommended extra entries for the alerts (the time-based alarms also run when nothing syncs) and the daily problem check. They run at :10 and :40, away from the sync start at :02: the sync evaluates the alerts itself at its end, and both write `state/alerts.json`; a lock (`syncdata.alerts.lock`) keeps them apart, and an evaluation that cannot get it within 60 s is skipped, so the offset only avoids waiting:
```cron
10,40 * * * * /path/to/syncdata-alerts >> /path/to/syncdata/logs/alerts.log 2>&1
10 7 * * * /path/to/syncdata-alerts --overview >> /path/to/syncdata/logs/alerts.log 2>&1
```

## Directory Structure

```
syncdata/
├── src/                  # Importable code (src layout)
│   ├── syncdata.py       # Main synchronization engine
│   ├── syncstate.py      # Run status and events under state/
│   ├── alerts.py         # Endpoint alerts, replay, problem report
│   ├── statusview.py     # Shared view data for the GUI and `syncdata status`
│   ├── synctui.py        # Terminal GUI (textual)
│   └── realtimedata.py   # Real-time data handling (separate tool)
├── tests/                # pytest suite (ssh/rsync/Mattermost replaced by fakes)
├── pyproject.toml        # Package metadata, console scripts, dependencies
├── config.json.example   # Template for global settings (copy to config.json)
├── instruments/          # Instrument configuration files (git-ignored)
│   ├── template@site.json.example   # Template to copy
│   └── <name>@<site>.json           # Your configs
├── state/                # Run status per instrument, events, alerts state (auto-generated)
├── logs/                 # Timestamped logs (auto-generated)
├── *.lock                # Lock files (auto-generated)
└── *.log                 # Log files
```

## Troubleshooting

### Files synced but timestamps not preserved
Ensure rsync completes without interruption. The `-t` flag requires rsync to finish properly to set modification times.

### Lock file errors
If a sync is interrupted, lock files may remain. Check for stale lock files:
```bash
ls -la *.lock
```
Remove stale locks manually if needed (ensure no sync is running).

### Connection errors
- Verify SSH connectivity: `ssh -o ConnectTimeout=45 user@host -p port exit`
- Check SSH key authentication is configured
- Verify network/firewall settings

## Tests

```bash
pip install pytest
python3 -m pytest tests -q
```

The tests replace `ssh`, `rsync` and Mattermost with fakes, so no real instrument or webhook is touched. The terminal GUI tests need `textual` (`pip install textual`) and are skipped when it is missing.

## Authors

(c) M. Maahn, 2012-2026

University of Leipzig - Meteorology Department

## License

GNU General Public License v3.0, see [LICENSE](LICENSE).
