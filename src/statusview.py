#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Shared view data for the terminal GUI and `syncdata.py status`.

Plain strings only — no textual here, so the cron paths never import the
GUI and vice versa. Reads only state/, it never syncs and never locks.
"""

import html
import os
import socket
import string
import time

import alerts
import syncstate

HEARTBEAT_STALE = syncstate.HEARTBEAT_STALE


def humanDuration(seconds):
    seconds = int(seconds)
    if seconds < 0:
        return "0 s"
    if seconds < 90:
        return "%i s" % seconds
    minutes = seconds // 60
    if minutes < 120:
        return "%i min" % minutes
    hours = minutes // 60
    if hours < 48:
        return "%i h" % hours
    return "%i d" % (hours // 24)


def humanBytes(size):
    size = float(size)
    if size < 1024:
        return "%i B" % size
    for unit in ("kB", "MB", "GB"):
        size /= 1024.0
        if size < 1024:
            return "%.1f %s" % (size, unit) if unit != "kB" else "%i %s" % (size, unit)
    return "%.1f TB" % (size / 1024.0)


def isRunning(status, now=None):
    """True when the heartbeat says this instrument runs right now."""
    return bool(status and status.get("running")) and syncstate.heartbeatFresh(
        status, now
    )


def statusLabel(status, now=None):
    """The status column for one instrument."""
    if not status:
        return "never ran"
    if status.get("running") and not syncstate.heartbeatFresh(status, now):
        return "aborted"
    if isRunning(status, now):
        return "running"
    result = status.get("result")
    return {
        "ok": "ok",
        "connection": "conn. error",
        "rsync_failed": "error",
        "partial": "partial",
        "no_new_data": "no new data",
        "locked": "locked",
        "cancelled": "cancelled",
    }.get(result, "-")


def severity(status, now=None):
    """error / warn / never / running / ok for one instrument status."""
    if not status:
        return "never"
    if status.get("running") and not syncstate.heartbeatFresh(status, now):
        return "error"  # aborted: the heartbeat stopped
    if isRunning(status, now):
        return "running"
    result = status.get("result")
    if result in ("connection", "rsync_failed", "partial", "no_new_data"):
        return "error"  # no new data is as bad as no connection
    if result in ("cancelled", "locked"):
        return "warn"
    return "ok"


REALTIME_SEVERITY = {"error": "warn", "stale": "warn"}


def realtimeLabel(config, realtimeStatus, now=None):
    """(text, kind) for the REALTIME column.

    The age is the one of the newest fetched realtime file (what alerts.py
    watches); a failed last fetch shows next to it. kind: ok, running, stale,
    error, never or none (nothing configured).
    """
    now = now or syncstate.utcNow()
    config = config or {}
    if not (config.get("realtimeFiles") or config.get("realtimeReport")):
        return "-", "none"
    age, _ = alerts.realtimeFileAge(config, now)
    ageText = humanDuration(age) if age is not None else None
    if isRunning(realtimeStatus, now):
        return "fetching", "running"
    failed = (realtimeStatus or {}).get("result") in ("connection", "rsync_failed")
    if failed:
        note = " (file %s old)" % ageText if ageText else ""
        return "fetch failed%s" % note, "error"
    if age is None:
        return "never fetched", "never"
    if age >= config.get("realtimeMaxAge", alerts.REALTIME_AGE):
        return "STALE %s" % ageText, "stale"
    return "ok %s" % ageText, "ok"


def postLabel(config, postStatus, now=None):
    """(text, kind) for the POST column: the post-processing script of the
    instrument ("postProcess" in its JSON) and how its last run ended.

    kind: ok, running, error (failed or timeout), never or none.
    """
    now = now or syncstate.utcNow()
    if not (config or {}).get("postProcess"):
        return "-", "none"
    if isRunning(postStatus, now):
        return "running", "running"
    if not postStatus:
        return "never ran", "never"
    result = postStatus.get("result")
    if result == "ok":
        finished = syncstate.parseIso(postStatus.get("finished"))
        age = humanDuration((now - finished).total_seconds()) if finished else "?"
        return "ok %s ago" % age, "ok"
    if result == "timeout":
        return "TIMEOUT", "error"
    return "FAILED (exit %s)" % postStatus.get("exitCode", "?"), "error"


def lastFileLabel(status, now=None):
    """(text, kind) for the LAST FILE column: the newest transferred file
    without its folder, and whether it came from the last sync or earlier.

    kind: "run" (this or the last sync), "earlier" or "none".
    """
    name = os.path.basename((status or {}).get("lastFile") or "")
    if not name:
        return "-", "none"
    runStart = status.get("start")
    if status.get("lastFileRun") and status.get("lastFileRun") == runStart:
        label = "this sync" if isRunning(status, now) else "last sync"
        return "%s  (%s)" % (name, label), "run"
    return "%s  (earlier)" % name, "earlier"


def currentLabel(status, now=None):
    """The CURRENT / LAST column: what runs, or what happened last."""
    if not status:
        return "never ran"
    now = now or syncstate.utcNow()
    if isRunning(status, now):
        path = status.get("currentPath") or ""
        parts = [part for part in os.path.normpath(path).split("/") if part]
        tail = "/".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else "-")
        progress = status.get("progress")
        percent = "%s %%  " % progress if progress is not None else ""
        currentFile = os.path.basename(status.get("currentFile") or "")
        label = "%s%s  %s" % (percent, tail, humanBytes(status.get("bytes") or 0))
        return "%s  %s" % (label, currentFile) if currentFile else label
    finishedAt = syncstate.parseIso(status.get("finished")) or syncstate.parseIso(
        status.get("heartbeat")
    )
    if finishedAt is None:
        return "-"
    age = humanDuration((now - finishedAt).total_seconds())
    if status.get("result") in ("connection", "rsync_failed", "partial", "no_new_data"):
        # the reason right in the table, the detail pane shows all of it
        reason = (status.get("error") or "").strip().split("\n")[0][:70]
        return "for %s  %s" % (age, reason) if reason else "for %s" % age
    return "%s ago" % age


def disturbanceLines(alertState, configs, now=None):
    """One line per host with open endpoints, like the GUI shows them."""
    now = now or syncstate.utcNow()
    openEndpoints = [
        (endpoint, entry)
        for endpoint, entry in sorted(alertState.get("endpoints", {}).items())
        if entry.get("open")
    ]
    if not openEndpoints:
        return []
    groups = {}
    for endpoint, entry in openEndpoints:
        groups.setdefault(endpoint.rsplit(":", 1)[0], []).append((endpoint, entry))

    lines = []
    for host, entries in sorted(groups.items()):
        endpoints = [endpoint for endpoint, entry in entries]
        instruments = alerts.instrumentsOnEndpoints(configs, endpoints)
        label = alerts.endpointLabel(endpoints[0], instruments)
        ports = "/".join(":%s" % endpoint.rsplit(":", 1)[1] for endpoint in endpoints)
        reason = entries[0][1].get("lastReason") or "unknown"
        reason = reason.split("\n")[0][:40]
        names = sorted(instruments)
        shown = ", ".join(names[:4]) + (", ..." if len(names) > 4 else "")
        openedAt = min(
            syncstate.parseIso(entry.get("openedAt"))
            for endpoint, entry in entries
            if syncstate.parseIso(entry.get("openedAt"))
        )
        since = humanDuration((now - openedAt).total_seconds())
        lines.append(
            "%s %s  %s  for %s  %i instr. (%s)"
            % (
                label,
                ports,
                reason,
                since,
                len(instruments),
                shown,
            )
        )
    return lines


def build(configs=None, now=None):
    """Collect everything the GUI and `syncdata.py status` show."""
    now = now or syncstate.utcNow()
    if configs is None:
        configs = _loadConfigs()
    # an instrument is its JSON: statuses without one (moved away by hand)
    # are hidden; without any JSON at all (nothing readable) all are shown
    statuses = {
        name: status
        for name, status in syncstate.allStatuses().items()
        if not configs or name in configs
    }
    realtimeStatuses = syncstate.allRealtimeStatuses()
    postStatuses = syncstate.allPostStatuses()
    alertState = alerts.loadState()
    disabled = {name for name, config in configs.items() if syncstate.cronDisabled(config)}

    rows = []
    running = 0
    lastCronAt = None
    for instrument in sorted(configs or statuses):
        status = statuses.get(instrument)
        if isRunning(status, now):
            running += 1
        if status and status.get("source") == "cron" and instrument not in disabled:
            startedAt = syncstate.parseIso(status.get("start"))
            if startedAt and (lastCronAt is None or startedAt > lastCronAt):
                lastCronAt = startedAt
        lastDataAt = syncstate.parseIso((status or {}).get("lastDataAt"))
        realtimeText, realtimeKind = realtimeLabel(
            configs.get(instrument), realtimeStatuses.get(instrument), now
        )
        postText, postKind = postLabel(
            configs.get(instrument), postStatuses.get(instrument), now
        )
        rowSeverity = severity(status, now)
        # a stale or failing realtime fetch or a failing post-processing
        # lifts a healthy row to a warning
        if rowSeverity in ("ok", "running", "never") and (
            realtimeKind in ("error", "stale") or postKind == "error"
        ):
            rowSeverity = "warn"
        isDisabled = instrument in disabled
        if isDisabled:
            rowSeverity = "paused"  # out of the cron syncs: only manual ones run
        rows.append(
            {
                "instrument": instrument,
                "disabled": isDisabled,
                "status": "paused" if isDisabled else statusLabel(status, now),
                "source": (status or {}).get("source", "-"),
                "current": currentLabel(status, now),
                "severity": rowSeverity,
                "realtime": realtimeText,
                "realtimeKind": realtimeKind,
                "post": postText,
                "postKind": postKind,
                "lastFile": lastFileLabel(status, now)[0],
                "lastFileKind": lastFileLabel(status, now)[1],
                "dataAge": (
                    humanDuration((now - lastDataAt).total_seconds())
                    if lastDataAt
                    else "-"
                ),
                "raw": status,
            }
        )

    if lastCronAt is None:
        lastCron = "-"
    else:
        lastCron = "%s (%s)" % (
            syncstate.localTime(lastCronAt, "%H:%M"),
            humanDuration((now - lastCronAt).total_seconds()),
        )

    disturbances = disturbanceLines(alertState, configs, now)
    # what belongs to no single endpoint: a dead cron and a pile-up of failures
    activeStatuses = {
        name: status for name, status in statuses.items() if name not in disabled
    }
    # instruments that stopped delivering data (alerts.checkData has opened it)
    for instrument, entry in sorted(alertState.get("noData", {}).items()):
        if entry.get("open") and instrument in configs and instrument not in disabled:
            since = syncstate.parseIso(
                (statuses.get(instrument) or {}).get("lastDataAt")
            ) or syncstate.parseIso(entry.get("openedAt"))
            disturbances.append(
                "no data: %s for %s"
                % (
                    instrument,
                    humanDuration((now - since).total_seconds()) if since else "?",
                )
            )
    # a failing post-processing script is a problem of its own
    for instrument, postStatus in sorted(postStatuses.items()):
        failed, reason = alerts.postProblem(postStatus)
        if failed and instrument in configs and instrument not in disabled:
            disturbances.append("post: %s %s" % (instrument, reason))
    cronSilent, cronText = alerts.cronProblem(activeStatuses, now)
    if cronSilent:
        disturbances.append("cron: %s" % cronText)
    for channel, bulkText, _ in alerts.bulkProblems(activeStatuses, configs):
        disturbances.append(
            "pile-up%s: %s" % (" (%s)" % channel if channel else "", bulkText)
        )
    summary = "syncdata   running: %i   disturbances: %i   last cron: %s%s" % (
        running,
        len(disturbances),
        lastCron,
        " (SILENT!)" if cronSilent else "",
    )

    return {
        "summary": summary,
        # alphabetical: the rows keep their place, the colour shows the problem
        "rows": sorted(rows, key=lambda row: row["instrument"].lower()),
        "disturbances": disturbances,
        "alertState": alertState,
        "statuses": statuses,
        "empty": not statuses and not alertState.get("endpoints"),
    }


_configCache = {"key": None, "at": 0.0, "configs": {}}
CONFIG_CACHE_SECONDS = 30


def _loadConfigs():
    """The instrument configs, cached for a while: the GUI asks every 1.5 s
    and the files live on NFS. Reading them again is only needed when the
    directory or one of the files changed (stat is cheap), so an edit in an
    editor shows up at once."""
    import syncdata

    directory = "%s/instruments" % syncdata.ROOT
    try:
        stamps = tuple(
            sorted(
                (entry.name, entry.stat().st_mtime_ns, entry.stat().st_size)
                for entry in os.scandir(directory)
                if entry.name.endswith("json")
            )
        )
        key = (directory, os.stat(directory).st_mtime_ns, stamps)
    except OSError:
        key = (directory, None, ())
    now = time.monotonic()
    if _configCache["key"] == key and now - _configCache["at"] < CONFIG_CACHE_SECONDS:
        return _configCache["configs"]
    try:
        configs = syncdata_loadInstruments()
    except Exception:
        return {}
    _configCache.update(key=key, at=now, configs=configs)
    return configs


def syncdata_loadInstruments():
    import syncdata

    return syncdata.loadInstruments("%s/instruments" % syncdata.ROOT)


# ------------------------------------------------------------------ the HTML page

HTML_COLUMNS = (
    ("INSTRUMENT", None),
    ("STATUS", "severity"),
    ("POST", "postKind"),
    ("SOURCE", None),
    ("CURRENT / LAST", "severity"),
    ("LAST FILE", "lastFileKind"),
    ("REALTIME", "realtimeKind"),
)

HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>syncdata status</title>
<style>
  :root { --fg:#1c1e21; --bg:#fff; --dim:#8a8f98; --line:#dde0e4; --error:#c62828;
          --warn:#a66f00; --ok:#2e7d32; --running:#1565c0; --paused:#8e24aa; --head:#f3f4f6; }
  @media (prefers-color-scheme: dark) {
    :root { --fg:#e6e8eb; --bg:#16181c; --dim:#8b919a; --line:#2c3037; --error:#ff6b6b;
            --warn:#f0b429; --ok:#5fd068; --running:#6cb2ff; --paused:#d28bff; --head:#20242a; }
  }
  body { margin:0; padding:16px; background:var(--bg); color:var(--fg);
         font:14px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  h1 { font-size:16px; margin:0 0 4px; }
  .summary { margin:0 0 12px; }
  .summary.bad { color:var(--error); font-weight:bold; }
  .disturbances { margin:0 0 12px; padding:0; list-style:none; color:var(--error); font-weight:bold; }
  .ok-line { color:var(--ok); margin:0 0 12px; }
  .wrap { overflow-x:auto; }
  table { border-collapse:collapse; min-width:100%; }
  th, td { text-align:left; padding:4px 10px; border-bottom:1px solid var(--line); white-space:nowrap; }
  th { background:var(--head); position:sticky; top:0; }
  .error { color:var(--error); font-weight:bold; }
  .warn, .stale { color:var(--warn); font-weight:bold; }
  .ok { color:var(--ok); }
  .running { color:var(--running); }
  .paused { color:var(--paused); }
  .never, .none, .earlier { color:var(--dim); }
  .foot { margin-top:12px; color:var(--dim); }
</style>
</head>
<body>
<h1>syncdata</h1>
<p class="summary${bad}">${summary}</p>
${disturbances}
<div class="wrap">
<table>
<thead><tr>${head}</tr></thead>
<tbody>
${rows}
</tbody>
</table>
</div>
<p class="foot">Updated ${updated} on ${host}. The page reloads every minute.</p>
</body>
</html>
"""


def renderHtml(view, now=None):
    """The status as one self-contained HTML page: the summary, the
    disturbances and the table, coloured like the terminal GUI. Plain,
    no scripts; every text from the state files is escaped."""
    now = now or syncstate.utcNow()
    esc = html.escape

    rows = []
    for row in view["rows"]:
        severityKind = "paused" if row["disabled"] else row["severity"]
        kinds = {
            "severity": severityKind,
            "postKind": row["postKind"],
            "lastFileKind": row["lastFileKind"],
            "realtimeKind": row["realtimeKind"],
        }
        values = [
            row["instrument"],
            row["status"],
            row["post"],
            row["source"],
            row["current"],
            row["lastFile"],
            row["realtime"],
        ]
        cells = []
        for (name, kindKey), value in zip(HTML_COLUMNS, values):
            if kindKey:
                kind = kinds[kindKey]
                # the CURRENT / LAST text of a healthy row stays plain; the
                # status columns (STATUS, POST, REALTIME) show "ok" in green
                if name == "CURRENT / LAST" and kind == "ok":
                    kind = ""
            else:  # instrument and source: only a paused instrument is coloured
                kind = "paused" if row["disabled"] and name == "INSTRUMENT" else ""
            cells.append(
                '<td%s>%s</td>' % (' class="%s"' % esc(kind) if kind else "", esc(str(value)))
            )
        rows.append("<tr>%s</tr>" % "".join(cells))

    if view["disturbances"]:
        disturbances = '<ul class="disturbances">%s</ul>' % "".join(
            "<li>%s</li>" % esc(line) for line in view["disturbances"]
        )
    else:
        disturbances = '<p class="ok-line">no disturbances</p>'
    return string.Template(HTML_PAGE).substitute(
        bad=" bad" if view["disturbances"] else "",
        summary=esc(view["summary"]),
        disturbances=disturbances,
        head="".join("<th>%s</th>" % esc(name) for name, _ in HTML_COLUMNS),
        rows="\n".join(rows),
        updated=esc(syncstate.localTime(now, "%Y-%m-%d %H:%M:%S %Z")),
        host=esc(socket.gethostname()),
    )


def writeStatusHtml(path=None, view=None, now=None):
    """Write the HTML page; atomically, so a web server never serves half a
    page. path defaults to "statusHtml" in config.json (none: nothing is
    written). Never raises: the page must not stop a sync. Returns the path
    that was written, or None."""
    try:
        import syncdata

        path = path or syncdata.CONFIG.get("statusHtml", "")
        if not path:
            return None
        page = renderHtml(view or build(now=now), now)
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        tmp = os.path.join(
            directory,
            ".%s.%s.%i.tmp" % (os.path.basename(path), socket.gethostname(), os.getpid()),
        )
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(page)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o644)  # a web server of another user reads it
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return path
    except Exception as err:
        print("could not write the status page: %s" % err)
        return None
