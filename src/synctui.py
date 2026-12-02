#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Terminal GUI for syncdata. Reads only state/ — it never syncs itself.

Opens with bare `syncdata` in an interactive terminal, or explicitly:

    syncdata-tui
    # or from the checkout without installing:
    python3 src/synctui.py

Requires textual; the cron paths never import this module. A click on an
instrument shows its status, the last error, events and logs in the pane below;
a sync started from here runs detached and survives closing the GUI.
"""

import json
import os
import signal
import socket
import subprocess
import sys

try:
    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.containers import VerticalScroll
    from textual.screen import ModalScreen
    from textual.widgets import Button, DataTable, Footer, Static
except ImportError:
    print("the terminal GUI needs textual: pip install textual")
    sys.exit(1)

import alerts
import syncstate
import statusview


# syncdata.py lives next to this module (src layout), not in the data root
SRC_DIR = os.path.dirname(os.path.abspath(__file__))


def handLogPath(instrument, root=None):
    return os.path.join(
        root or syncstate.ROOT, "logs", "hand_%s.log" % instrument
    )


def startSync(instrument, extraArgs, root=None, popen=None):
    """Start one instrument detached, output in its own file.

    start_new_session=True survives closing the GUI and the ssh session.
    """
    root = root or syncstate.ROOT
    popen = popen or subprocess.Popen
    logPath = handLogPath(instrument, root)
    os.makedirs(os.path.dirname(logPath), exist_ok=True)
    logFile = open(logPath, "a")
    logFile.write(
        "### START %s: syncdata.py %s %s\n"
        % (syncstate.localTime(syncstate.utcNow()), instrument, " ".join(extraArgs))
    )
    logFile.flush()
    process = popen(
        [sys.executable, os.path.join(SRC_DIR, "syncdata.py"), instrument] + list(extraArgs),
        stdout=logFile,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        cwd=root,
    )
    logFile.close()
    return process


def stopSync(raw, kill=None):
    """Stop the running sync of a status with SIGTERM; returns a message.

    syncdata.py catches the signal, kills rsync and writes the result
    "cancelled". A pid only means something on the host that wrote it.
    """
    kill = kill or os.kill
    host = raw.get("hostname")
    if host != socket.gethostname():
        return "runs on %s — stop it there" % host
    try:
        kill(int(raw["pid"]), signal.SIGTERM)
    except (KeyError, TypeError, ValueError):
        return "no process id in the status"
    except ProcessLookupError:
        return "the sync is not running anymore"
    except OSError as err:
        return "could not stop the sync: %s" % err
    return "stopping the sync"


class CloseOnce:
    """Mixin for modal screens: a second close (double click, a queued
    event, Esc right after Back) must not pop the base screen — that raises
    ScreenStackError."""

    _closeDone = False  # not _closed: textual uses that name itself

    def close(self, result=None):
        if self._closeDone:
            return
        self._closeDone = True
        self.dismiss(result)


class ViewerScreen(CloseOnce, ModalScreen):
    """A scrollable text viewer (log or events)."""

    BINDINGS = [("escape", "cancel", "Back"), ("q", "cancel", "Back")]

    def __init__(self, viewTitle, lines):
        self.viewTitle = viewTitle
        self.lines = lines
        super().__init__()

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="viewer"):
            yield Static("[b]%s[/b]\n\n%s" % (self.viewTitle, "\n".join(self.lines)))
        yield Button("Back", id="back")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.close()

    def action_cancel(self) -> None:
        self.close()


def formatEvent(event):
    return "%s  %-24s %s  %s" % (
        syncstate.localTime(event.get("time")),
        event.get("instrument") or "-",
        event.get("kind", ""),
        event.get("text", "")[:80],
    )


def instrumentEvents(instrument, limit=8):
    """The last events of one instrument, newest last."""
    events = [
        event
        for event in syncstate.readEvents(500)
        if event.get("instrument") == instrument
    ]
    return [formatEvent(event) for event in events[-limit:]]


def handLogTail(instrument, root=None, limit=8):
    """The last lines of the log of syncs started from the GUI."""
    try:
        return [line[:160] for line in tailLines(handLogPath(instrument, root), limit)]
    except OSError:
        return []


def tailLines(path, limit, chunk=256 * 1024):
    """The last lines of a file, read from the end (history logs get big)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - chunk))
        data = f.read().decode("utf-8", "replace")
    lines = data.split("\n")
    if size > chunk:
        lines = lines[1:]  # the first line may be cut in half
    lines = [line.rstrip("\r") for line in lines]
    while lines and not lines[-1]:
        lines.pop()
    return lines[-limit:]


def historyTail(root=None, limit=200):
    """The last lines of the newest history log."""
    root = root or syncstate.ROOT
    logDir = os.path.join(root, "logs")
    try:
        files = sorted(
            f for f in os.listdir(logDir) if f.startswith("syncdata_") and f.endswith(".log")
        )
    except OSError:
        return ["no log found"]
    if not files:
        return ["no log found"]
    try:
        return tailLines(os.path.join(logDir, files[-1]), limit)
    except OSError:
        return ["could not read the log"]


def eventLines(limit=100):
    """The last events, formatted."""
    lines = [formatEvent(event) for event in syncstate.readEvents(limit)]
    return lines or ["no events"]


def syncdata_alertsDryRun():
    """True while alerts.py only logs what it would send (config.json)."""
    import syncdata

    return not syncdata.alertsArmed()


def detailText(instrument):
    """Everything about one instrument for the detail pane, as rich text.

    Read from state/ and the logs; called in a thread because of NFS.
    """
    raw = syncstate.readStatus(instrument) or {}
    realtimeStatus = syncstate.readRealtimeStatus(instrument)
    realtimeText, realtimeKind = statusview.realtimeLabel(
        statusview._loadConfigs().get(instrument), realtimeStatus
    )
    postStatus = syncstate.readPostStatus(instrument)
    postText, postKind = statusview.postLabel(
        statusview._loadConfigs().get(instrument), postStatus
    )
    if postKind != "none" and postStatus:
        postText += "  (%s, %s s)" % (
            syncstate.localTime(postStatus.get("finished") or postStatus.get("start"), "%H:%M:%S"),
            postStatus.get("seconds", "?"),
        )
    if realtimeKind != "none" and realtimeStatus:
        # the last fetch: when, and what went wrong
        realtimeText += "  (fetch %s: %s%s)" % (
            syncstate.localTime(realtimeStatus.get("finished") or realtimeStatus.get("start"), "%H:%M:%S"),
            realtimeStatus.get("result") or "-",
            ", " + realtimeStatus["error"].split("\n")[0][:80] if realtimeStatus.get("error") else "",
        )
    text = Text()
    text.append("%s\n" % instrument, style="bold")
    if syncstate.cronDisabled(statusview._loadConfigs().get(instrument)):
        text.append(
            "Cron:     OUT of the cron syncs (\"cronEnabled\": false in the JSON) - "
            "only manual syncs run; [c] puts it back\n",
            style="magenta",
        )
    if not raw:
        text.append(
            "Status:   never ran\n\n"
            "No sync has run for this instrument on this host yet.\n"
            "Start one with [s] (last 3 days, quick), [S] (last 2 months) or [F] (all data);\n"
            "the run continues even if this GUI is closed.\n"
            "It is only synced regularly once the cron entry exists.\n"
        )
    else:
        style = SEVERITY_STYLES[statusview.severity(raw)]
        fields = [
            ("Status", statusview.statusLabel(raw), style),
            ("Source", raw.get("source") or "-", ""),
            ("Mode", raw.get("mode") or "-", ""),
            ("Host", raw.get("hostname") or "-", ""),
            ("Start", syncstate.localTime(raw.get("start")), ""),
            ("Finished", syncstate.localTime(raw.get("finished")), ""),
            ("Path", raw.get("currentPath") or "-", ""),
            ("File", raw.get("currentFile") or "-", ""),
            ("Bytes", statusview.humanBytes(raw.get("bytes") or 0), ""),
            ("Realtime", realtimeText, REALTIME_STYLES[realtimeKind]),
            ("Post", postText, POST_STYLES[postKind]),
            ("Last file", statusview.lastFileLabel(raw)[0], ""),
            ("File at", syncstate.localTime(raw.get("lastFileAt")), ""),
            ("Last data", syncstate.localTime(raw.get("lastDataAt")), ""),
            ("Result", raw.get("result") or "-", ""),
        ]
        for name, value, valueStyle in fields:
            text.append("%-10s " % (name + ":"))
            text.append("%s\n" % value, style=valueStyle)
        if postKind == "error" and postStatus.get("error"):
            text.append("\nPost-processing error:\n", style="bold red")
            text.append(postStatus["error"] + "\n", style="red")
        if raw.get("error"):
            text.append("\nLast error:\n", style="bold red")
            text.append("\n".join(raw["error"].split("\n")[:6]) + "\n", style="red")
        if statusview.isRunning(raw):
            text.append("\nRunning — [x] stops it.\n", style="green")
    events = instrumentEvents(instrument)
    if events:
        text.append("\nRecent events:\n", style="bold")
        text.append("\n".join(events) + "\n")
    handLog = handLogTail(instrument)
    if handLog:
        text.append("\nLog of syncs started here:\n", style="bold")
        text.append("\n".join(handLog) + "\n")
    return text


POST_STYLES = {
    "ok": "",
    "running": "green",
    "error": "bold red",
    "never": "dim",
    "none": "dim",
}

REALTIME_STYLES = {
    "ok": "",
    "running": "green",
    "stale": "bold yellow",
    "error": "bold yellow",
    "never": "dim",
    "none": "dim",
}

SEVERITY_STYLES = {
    "paused": "magenta",
    "error": "bold red",
    "warn": "yellow",
    "never": "dim",
    "running": "green",
    "ok": "",
}


class SyncTui(App):
    TITLE = "syncdata"
    CSS = """
    #summary { height: 1; padding: 0 1; background: $surface; }
    #disturbances { height: auto; max-height: 40%; padding: 0 1; }
    #instruments { height: 45%; }
    #detail { height: 1fr; border-top: solid $primary; padding: 0 1; }
    #viewer { padding: 1 2; }
    """
    BINDINGS = [
        ("s", "start", "Sync 3 days"),
        ("S", "start_months", "Sync 2 months"),
        ("F", "start_all", "Sync ALL data"),
        ("x", "stop", "Stop sync"),
        ("c", "cron", "Cron on/off"),
        ("R", "resend", "Resend warnings"),
        ("l", "log", "Log"),
        ("e", "events", "Events"),
        ("q", "quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        yield Static("", id="summary")
        yield Static("", id="disturbances", markup=False)
        yield DataTable(id="instruments")
        with VerticalScroll(id="detail"):
            yield Static("", id="detailText")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#instruments", DataTable)
        table.cursor_type = "row"
        for column in ("INSTRUMENT", "STATUS", "POST", "SOURCE", "CURRENT / LAST", "LAST FILE", "REALTIME"):
            table.add_column(column, key=column)
        self.refreshData()
        self.set_interval(1.5, self.refreshData)
        self.set_interval(1.5, self.refreshDetail)

    _refreshing = False

    def refreshData(self) -> None:
        """Read state/ in a thread (it lives on NFS), show it when done.

        Nothing is read while the log viewer is open: the main
        screen is hidden anyway, and the GUI stays responsive for Back.
        """
        if self._refreshing or len(self.screen_stack) > 1:
            return
        self._refreshing = True
        self.run_worker(self._loadView, thread=True, group="refresh")

    def _loadView(self) -> None:
        try:
            view, error = statusview.build(), None
        except Exception as err:
            view, error = None, err
        self.call_from_thread(self.showView, view, error)

    def showView(self, view, error) -> None:
        self._refreshing = False
        if error is not None:
            self.query_one("#summary", Static).update(
                "syncdata   cannot read state/: %s" % error
            )
            return
        self.query_one("#summary", Static).update(
            Text(view["summary"], style="bold red" if view["disturbances"] else "")
        )
        self.query_one("#disturbances", Static).update(
            Text("\n".join(view["disturbances"]), style="bold red")
            if view["disturbances"]
            else Text("no disturbances", style="green")
        )
        table = self.query_one("#instruments", DataTable)
        # keep the cursor on the same instrument although the rows are re-sorted
        try:
            selected = self.selectedInstrument()
        except Exception:
            selected = None
        table.clear()
        for row in view["rows"]:
            # problems come first (statusview sorts) and are coloured
            style = SEVERITY_STYLES[row["severity"]]
            table.add_row(
                # a deactivated instrument is magenta all along the row
                Text(row["instrument"], style=style) if row["disabled"] else row["instrument"],
                Text(row["status"], style=style),
                Text(row["post"], style=POST_STYLES[row["postKind"]]),
                row["source"],
                Text(row["current"], style=style),
                # dim when it came from an earlier sync, not the last one
                Text(row["lastFile"], style="dim" if row["lastFileKind"] != "run" else ""),
                Text(row["realtime"], style=REALTIME_STYLES[row["realtimeKind"]]),
                key=row["instrument"],
            )
        if selected is not None:
            try:
                table.move_cursor(row=table.get_row_index(selected))
            except Exception:
                pass
        self.refreshDetail()

    def selectedInstrument(self):
        table = self.query_one("#instruments", DataTable)
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.refreshDetail()

    def refreshDetail(self) -> None:
        """Show the selected instrument in the pane below (read in a thread).

        Runs on every cursor move and with the 1.5 s timer, so the status,
        events and log of the selected instrument update live.
        """
        if len(self.screen_stack) > 1:
            return
        try:
            instrument = self.selectedInstrument()
        except Exception:
            return  # no rows yet
        self.run_worker(
            lambda: self._loadDetail(instrument),
            thread=True,
            group="detail",
            exclusive=True,
        )

    def _loadDetail(self, instrument) -> None:
        try:
            text = detailText(instrument)
        except Exception as err:
            text = Text("cannot read %s: %s" % (instrument, err), style="red")
        self.call_from_thread(self.showDetail, instrument, text)

    def showDetail(self, instrument, text) -> None:
        try:
            if instrument != self.selectedInstrument():
                return  # the cursor moved on in the meantime
        except Exception:
            return
        self.query_one("#detailText", Static).update(text)

    def screenClosed(self, result=None) -> None:
        """The log viewer is gone: show the state right away."""
        self.call_after_refresh(self.refreshData)
        self.call_after_refresh(self.refreshDetail)

    def startSelected(self, args) -> None:
        try:
            instrument = self.selectedInstrument()
        except Exception:
            self.notify("no instrument selected", severity="warning")
            return
        # the status may have changed since the last refresh
        if statusview.isRunning(syncstate.readStatus(instrument)):
            self.notify("%s is already running" % instrument, severity="warning")
            return
        process = startSync(instrument, args)
        self.notify("%s started (PID %i)" % (instrument, process.pid))
        self.refreshData()
        self.refreshDetail()

    def action_start(self) -> None:
        self.startSelected(["--days", "3"])

    def action_start_months(self) -> None:
        self.startSelected(["--months", "2"])

    def action_start_all(self) -> None:
        """The complete remote tree of the selected instrument (can take hours)."""
        self.startSelected(["--all"])

    def action_resend(self) -> None:
        """Send every open warning to Mattermost again (a way to test it)."""
        self.notify("Sending all open warnings to Mattermost again ...")
        self.run_worker(self._resend, thread=True, group="resend")

    def _resend(self) -> None:
        try:
            count = alerts.resendAll()
        except Exception as err:
            self.call_from_thread(self.notify, "resend failed: %s" % err, severity="error")
            return
        if count is None:
            message, severity = "Another alert evaluation is running, try again.", "warning"
        elif count == 0:
            message, severity = "No open warnings.", "information"
        elif syncdata_alertsDryRun():
            message, severity = (
                "%i open warning(s) logged only: alertsDryRun is on in config.json." % count,
                "warning",
            )
        else:
            message, severity = "%i open warning(s) sent to Mattermost again." % count, "information"
        self.call_from_thread(self.notify, message, severity=severity)

    def action_cron(self) -> None:
        """Take the selected instrument out of the automatic syncs, or back in."""
        try:
            instrument = self.selectedInstrument()
        except Exception:
            self.notify("no instrument selected", severity="warning")
            return
        try:
            with open(syncstate.instrumentFile(instrument)) as f:
                currentlyOut = syncstate.cronDisabled(json.load(f))
            # out of the cron -> put it back; in the cron -> take it out
            enabled = syncstate.setCronEnabled(instrument, currentlyOut)
        except (OSError, ValueError) as err:
            self.notify("cannot change %s.json: %s" % (instrument, err), severity="error")
            return
        self.notify(
            "%s is back in the cron syncs" % instrument
            if enabled
            else "%s is out of the cron syncs now (manual syncs still work); "
            '[c] puts it back ("cronEnabled": false in its JSON)' % instrument
        )
        self.refreshData()
        self.refreshDetail()

    def action_stop(self) -> None:
        try:
            instrument = self.selectedInstrument()
        except Exception:
            self.notify("no instrument selected", severity="warning")
            return
        raw = syncstate.readStatus(instrument) or {}
        if not statusview.isRunning(raw):
            self.notify("%s is not running" % instrument, severity="warning")
            return
        self.notify("%s: %s" % (instrument, stopSync(raw)))
        self.refreshDetail()

    def action_log(self) -> None:
        self.push_screen(ViewerScreen("Latest log", historyTail()), self.screenClosed)

    def action_events(self) -> None:
        self.push_screen(ViewerScreen("Events", eventLines()), self.screenClosed)


def main():
    """Entry point for the syncdata-tui console script."""
    SyncTui().run()


if __name__ == "__main__":
    main()
