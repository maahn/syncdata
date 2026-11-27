#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Terminal GUI for syncdata. Reads only state/ — it never syncs itself.

Opens with bare `syncdata` in an interactive terminal, or explicitly:

    syncdata-tui
    # or from the checkout without installing:
    python3 src/synctui.py

Requires textual; the cron paths never import this module. A click on an
instrument opens a dialog with the status, the last error and start buttons;
a sync started from here runs detached and survives closing the GUI.
"""

import os
import signal
import socket
import subprocess
import sys

try:
    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.containers import Horizontal, VerticalScroll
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
        % (syncstate.utcNow().strftime("%Y-%m-%d %H:%M:%S"), instrument, " ".join(extraArgs))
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


class StartDialog(CloseOnce, ModalScreen):
    """Status of one instrument, last error and start buttons."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, instrument, raw, running):
        self.instrument = instrument
        self.raw = raw or {}
        self.running = running
        super().__init__()

    def compose(self) -> ComposeResult:
        raw = self.raw
        lines = ["[b]%s[/b]" % self.instrument, ""]
        if raw:
            lines += [
                "Status:   %s" % statusview.statusLabel(raw),
                "Source:   %s" % (raw.get("source") or "-"),
                "Mode:     %s" % (raw.get("mode") or "-"),
                "Host:     %s" % (raw.get("hostname") or "-"),
                "Start:    %s" % (raw.get("start") or "-"),
                "Path:     %s" % (raw.get("currentPath") or "-"),
                "File:     %s" % (raw.get("currentFile") or "-"),
                "Bytes:    %s" % statusview.humanBytes(raw.get("bytes") or 0),
                "Result:   %s" % (raw.get("result") or "-"),
            ]
            if raw.get("error"):
                lines += ["", "Last error:"] + raw["error"].split("\n")[:6]
        else:
            # no status file yet: explain instead of showing "-" everywhere
            lines += [
                "Status:   never ran",
                "",
                "No sync has run for this instrument on this host yet.",
                "",
                "Start one with the buttons below (days is quick, months takes",
                "long) — the run continues even if this GUI is closed.",
                "It is only synced regularly once the cron entry exists.",
            ]
        # everything about this instrument in one place
        events = instrumentEvents(self.instrument)
        if events:
            lines += ["", "Recent events:"] + events
        handLog = handLogTail(self.instrument)
        if handLog:
            lines += ["", "Log of syncs started here:"] + handLog
        if self.running:
            lines += ["", "Already running — start is disabled; Cancel sync stops it."]
        with VerticalScroll(id="startDialog"):
            yield Static("\n".join(lines), id="dialogText")
            with Horizontal(id="dialogButtons"):
                yield Button("last 3 days", id="startDays", disabled=self.running)
                yield Button("last 2 months", id="startMonths", disabled=self.running)
                yield Button("Back", id="back")
                yield Button(
                    "Cancel sync" if self.running else "Cancel", id="cancel"
                )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if self._closeDone:  # a double click must not start a second sync
            return
        if event.button.id == "back":
            self.close()
            return
        if event.button.id == "cancel":
            # a running sync is stopped; otherwise Cancel just closes
            self.close(
                stopSync(syncstate.readStatus(self.instrument) or {})
                if statusview.isRunning(syncstate.readStatus(self.instrument))
                else None
            )
            return
        # re-check: the status may have changed since the dialog opened
        if statusview.isRunning(syncstate.readStatus(self.instrument)):
            self.app.notify("%s is already running" % self.instrument, severity="warning")
            self.close()
            return
        args = ["--days", "3"] if event.button.id == "startDays" else ["--months", "2"]
        process = startSync(self.instrument, args)
        self.close("started (PID %i)" % process.pid)

    def action_cancel(self) -> None:
        self.close()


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
        event.get("time", "")[:19].replace("T", " "),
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
        with open(handLogPath(instrument, root), errors="replace") as f:
            return [line.rstrip("\n")[:160] for line in f][-limit:]
    except OSError:
        return []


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
        with open(os.path.join(logDir, files[-1]), errors="replace") as f:
            return [line.rstrip("\n") for line in f][-limit:]
    except OSError:
        return ["could not read the log"]


def eventLines(limit=100):
    """The last events, formatted."""
    lines = [formatEvent(event) for event in syncstate.readEvents(limit)]
    return lines or ["no events"]


SEVERITY_STYLES = {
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
    #instruments { height: 1fr; }
    #dialogText { padding: 1 2; }
    #dialogButtons { height: auto; padding: 1 2; }
    #viewer { padding: 1 2; }
    """
    BINDINGS = [
        ("s", "start", "Start sync"),
        ("l", "log", "Log"),
        ("e", "events", "Events"),
        ("a", "ack", "Silence reminders"),
        ("m", "mute", "Mute"),
        ("q", "quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        yield Static("", id="summary")
        yield Static("", id="disturbances", markup=False)
        yield DataTable(id="instruments")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#instruments", DataTable)
        table.cursor_type = "row"
        for column in ("INSTRUMENT", "STATUS", "SOURCE", "CURRENT / LAST", "DATA AGE"):
            table.add_column(column, key=column)
        self.refreshData()
        self.set_interval(1.5, self.refreshData)

    def refreshData(self) -> None:
        try:
            view = statusview.build()
        except Exception as err:
            self.query_one("#summary", Static).update(
                "syncdata   cannot read state/: %s" % err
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
        table.clear()
        for row in view["rows"]:
            # problems come first (statusview sorts) and are coloured
            style = SEVERITY_STYLES[row["severity"]]
            table.add_row(
                row["instrument"],
                Text(row["status"], style=style),
                row["source"],
                Text(row["current"], style=style),
                row["dataAge"],
                key=row["instrument"],
            )

    def selectedInstrument(self):
        table = self.query_one("#instruments", DataTable)
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.openStartDialog(event.row_key.value)

    def openStartDialog(self, instrument) -> None:
        if not instrument:
            self.notify("no instrument selected", severity="warning")
            return
        raw = syncstate.readStatus(instrument)
        running = statusview.isRunning(raw)
        self.push_screen(StartDialog(instrument, raw, running), self.startDialogClosed)

    def startDialogClosed(self, result) -> None:
        if result:
            self.notify(result)
        self.refreshData()

    def action_start(self) -> None:
        self.openStartDialog(self.selectedInstrument())

    def action_log(self) -> None:
        self.push_screen(ViewerScreen("Latest log", historyTail()))

    def action_events(self) -> None:
        self.push_screen(ViewerScreen("Events", eventLines()))

    def action_ack(self) -> None:
        count = alerts.acknowledgeAll()
        self.notify(
            "%i reminder(s) silenced" % count if count else "nothing open"
        )
        self.refreshData()

    def action_mute(self) -> None:
        until = alerts.mute()
        self.notify("muted until %s" % until.replace("+00:00", " UTC"))
        self.refreshData()


def main():
    """Entry point for the syncdata-tui console script."""
    SyncTui().run()


if __name__ == "__main__":
    main()
