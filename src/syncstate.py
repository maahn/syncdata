#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Run status and events for syncdata, stored under state/.

One JSON file per instrument (state/<instrument>.json) holds the latest run
status, state/events.jsonl appends one line per event. The directory lives
on NFS, so:

- status files are written atomically: temporary file with hostname and pid
  in the same folder, flush, fsync, then os.replace,
- no SQLite,
- a PID is only meaningful together with its hostname,
- readers must tolerate delays: changes can become visible late across hosts.

A status problem is printed but never raised: writing the status must never
stop a sync. The syncs run on a single host, so one shared events file with
append-mode writes is enough.
"""

import datetime
import glob
import json
import os
import re
import signal
import socket
import threading

HEARTBEAT_INTERVAL = 20  # s, well below the GUI's staleness threshold
HEARTBEAT_STALE = 150  # s; a heartbeat older than this is not an active run
MAX_EVENTS_BYTES = 20 * 1024 * 1024  # rotate the events file beyond this
EVENTS_TAIL_BYTES = 262144  # how much of the events file readers look at

# Error kinds stored in the status files. A remote day folder that does not
# exist yet shortly after midnight is not an error (see syncdata.errorKind).
ERROR_KINDS = (
    "connection",
    "rsync_failed",
    "partial",
    "no_new_data",
    "locked",
    "remote_dir_missing",
    "cancelled",
)

def findRoot():
    """The directory holding config.json, instruments/ and state/.

    The modules live in <checkout>/src with the src layout, so search upwards
    from this file until config.json turns up. Falls back to the module
    directory when there is no config.json at all.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    dir_ = here
    while True:
        if os.path.exists(os.path.join(dir_, "config.json")):
            return dir_
        parent = os.path.dirname(dir_)
        if parent == dir_:
            return here
        dir_ = parent


ROOT = findRoot()


def utcNow():
    """Current UTC time as an aware datetime (utcnow() is deprecated)."""
    return datetime.datetime.now(datetime.timezone.utc)


def stateDir():
    return os.path.join(ROOT, "state")


def statePath(instrument):
    return os.path.join(stateDir(), "%s.json" % instrument)


def eventsPath():
    return os.path.join(stateDir(), "events.jsonl")


def parseIso(text):
    """Parse an ISO timestamp written by isoformat(); None when unusable."""
    try:
        return datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def localTime(value, fmt="%Y-%m-%d %H:%M:%S"):
    """An ISO string or aware datetime in the local time zone, no fractions.

    "-" when there is nothing usable. Naive values count as UTC.
    """
    when = parseIso(value) if isinstance(value, str) else value
    if when is None:
        return "-"
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when.astimezone().strftime(fmt)


def heartbeatAge(status, now=None):
    """Seconds since the heartbeat of a status, or None when unknown."""
    if not status:
        return None
    heartbeat = parseIso(status.get("heartbeat"))
    if heartbeat is None:
        return None
    now = now or utcNow()
    return max(0.0, (now - heartbeat).total_seconds())


def heartbeatFresh(status, now=None, stale=HEARTBEAT_STALE):
    """True when the status was written recently, tolerating NFS delays."""
    age = heartbeatAge(status, now)
    return age is not None and age <= stale


def writeJson(path, data):
    """Atomically write a JSON file: temp file in the same folder, fsync,
    then os.replace. Never raises."""
    directory = os.path.dirname(path)
    hostname = socket.gethostname()
    try:
        os.makedirs(directory, exist_ok=True)
        tmp = os.path.join(
            directory,
            ".%s.%s.%i.tmp" % (
                os.path.basename(path),
                hostname,
                os.getpid(),
            ),
        )
        try:
            with open(tmp, "w") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception as err:
        print("failed to write %s: %s" % (path, err))


def writeStatus(instrument, fields):
    """Atomically write the status of one instrument. Never raises."""
    base = dict(fields)
    base.setdefault("instrument", instrument)
    base.setdefault("hostname", socket.gethostname())
    base.setdefault("pid", os.getpid())
    writeJson(statePath(instrument), base)


def readStatus(instrument):
    """Read the status of one instrument; None when there is none."""
    try:
        with open(statePath(instrument)) as f:
            return json.load(f)
    except Exception:
        return None


def cronDisabled(config):
    """True when the instrument JSON says "cronEnabled": false.

    Such an instrument is skipped by every automatic run (cron, and
    daily/hourly/realtime for all); naming it still syncs it by hand.
    """
    value = (config or {}).get("cronEnabled", True)
    if isinstance(value, str):
        return value.strip().lower() in ("false", "no", "off", "0")
    return isinstance(value, (bool, int)) and not value


def instrumentFile(instrument):
    return os.path.join(ROOT, "instruments", "%s.json" % instrument)


def setCronEnabled(instrument, enabled):
    """Switch an instrument in or out of the automatic syncs by editing its
    JSON: "cronEnabled": false, or the key removed again. Other keys, their
    order and the indentation stay; the file is replaced atomically, so a
    running cron never reads half a file. Raises OSError/ValueError when the
    file is missing, unreadable or not writable. Returns the new state."""
    path = instrumentFile(instrument)
    with open(path) as f:
        text = f.read()
    data = json.loads(text)
    if enabled:
        data.pop("cronEnabled", None)
    else:
        data["cronEnabled"] = False
    match = re.search(r"\n([ \t]+)\"", text)  # the indentation the file uses
    indent = match.group(1) if match else (2 if "\n" in text.strip() else None)
    out = json.dumps(data, indent=indent, ensure_ascii=False)
    if text.endswith("\n"):
        out += "\n"
    tmp = os.path.join(
        os.path.dirname(path),
        ".%s.%s.%i.tmp" % (os.path.basename(path), socket.gethostname(), os.getpid()),
    )
    try:
        with open(tmp, "w") as f:
            f.write(out)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return not cronDisabled(data)


def readRealtimeStatus(instrument):
    """The status of the last realtime fetch of one instrument, or None."""
    return readStatus("realtime/%s" % instrument)


def readPostStatus(instrument):
    """The status of the last post-processing run of one instrument, or None."""
    return readStatus("post/%s" % instrument)


def allPostStatuses():
    """The post-processing statuses, by instrument (state/post/*.json)."""
    return _allIn("post")


def _allIn(subdir):
    statuses = {}
    for path in glob.glob(os.path.join(stateDir(), subdir, "*.json")):
        instrument = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path) as f:
                statuses[instrument] = json.load(f)
        except Exception:
            continue
    return statuses


def allRealtimeStatuses():
    """The realtime fetch statuses, by instrument (state/realtime/*.json)."""
    return _allIn("realtime")


def allStatuses():
    """Read every instrument status. alerts.json and disabled.json are not.

    Files that cannot be read (for example a delayed write seen over NFS)
    are skipped; the GUI has to cope with that anyway.
    """
    statuses = {}
    for path in glob.glob(os.path.join(stateDir(), "*.json")):
        instrument = os.path.splitext(os.path.basename(path))[0]
        if instrument in ("alerts", "disabled"):  # not instrument statuses ("disabled": an older version)
            continue
        try:
            with open(path) as f:
                statuses[instrument] = json.load(f)
        except Exception:
            continue
    return statuses


def appendEvent(kind, instrument="", text="", **extra):
    """Append one event to the shared events file. Never raises."""
    try:
        os.makedirs(stateDir(), exist_ok=True)
        _trimEvents()
        event = {
            "time": utcNow().isoformat(),
            "kind": kind,
            "instrument": instrument,
            "text": text,
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
        }
        event.update(extra)
        with open(eventsPath(), "a") as f:
            f.write(json.dumps(event) + "\n")
    except Exception as err:
        print("failed to write event: %s" % err)


def _trimEvents():
    """Keep the events file from growing without bound. Best effort."""
    path = eventsPath()
    try:
        if not os.path.exists(path):
            return
        size = os.path.getsize(path)
        if size <= MAX_EVENTS_BYTES:
            return
        with open(path, "rb") as f:
            f.seek(max(0, size - EVENTS_TAIL_BYTES))
            tail = f.read()
        lines = tail.split(b"\n", 1)[-1]
        tmp = "%s.tmp" % path
        with open(tmp, "wb") as f:
            f.write(lines)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception as err:
        print("failed to trim events: %s" % err)


def readEvents(limit=100, tailBytes=EVENTS_TAIL_BYTES):
    """Read the last events, newest last. Tolerates a torn final line."""
    try:
        with open(eventsPath(), "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - tailBytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = data.split("\n")
    if size > tailBytes:
        lines = lines[1:]  # first line may be cut in half
    lines = [line for line in lines if line.strip()]
    events = []
    for line in lines[-limit:]:
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events


class StatusTracker:
    """Writes the status of one running sync and keeps the heartbeat alive.

    The heartbeat is refreshed by a daemon thread, so the GUI can tell an
    active run from a finished one even when a single rsync takes longer
    than the staleness threshold.
    """

    def __init__(self, instrument, source="", mode="", namespace=""):
        self.instrument = instrument
        # the realtime fetch and the post-processing have a status of their
        # own (state/realtime/, state/post/), so they do not overwrite the
        # status of the data sync
        self.statusName = "%s/%s" % (namespace, instrument) if namespace else instrument
        self.fields = {"source": source, "mode": mode, "running": False}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def begin(self):
        """Write the running status and start the heartbeat thread."""
        carried = readStatus(self.statusName) or {}
        self.fields.update(
            {
                "start": utcNow().isoformat(),
                "heartbeat": utcNow().isoformat(),
                "finished": None,
                "running": True,
                "result": "running",
                "error": None,
                "bytes": 0,
                "currentPath": None,
                "currentFile": None,
                "lastDataAt": carried.get("lastDataAt"),
                # the last transferred file and the run that transferred it
                "lastFile": carried.get("lastFile"),
                "lastFileAt": carried.get("lastFileAt"),
                "lastFileRun": carried.get("lastFileRun"),
            }
        )
        appendEvent(
            "sync_start",
            self.instrument,
            "%s %s" % (self.fields["source"], self.fields["mode"]),
        )
        self._write()
        self._thread = threading.Thread(target=self._heartbeat, daemon=True)
        # SIGTERM (Cancel in the GUI) must reach the main thread, which is
        # blocked reading rsync: the heartbeat thread gets it blocked
        blocked = hasattr(signal, "pthread_sigmask")
        if blocked:
            old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            self._thread.start()
        finally:
            if blocked:
                signal.pthread_sigmask(signal.SIG_SETMASK, old)
        return self

    def _heartbeat(self):
        while not self._stop.wait(HEARTBEAT_INTERVAL):
            with self._lock:
                self._write()

    def _write(self):
        fields = dict(self.fields)
        fields["heartbeat"] = utcNow().isoformat()
        writeStatus(self.statusName, fields)

    def update(self, **fields):
        with self._lock:
            self.fields.update(fields)
            self._write()

    def noteBytes(self):
        """Record that this run transferred data."""
        with self._lock:
            self.fields["lastDataAt"] = utcNow().isoformat()
            self._write()

    def finish(self, bytes=None, result="ok", error=None):
        """Stop the heartbeat and write the final status."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=HEARTBEAT_INTERVAL + 5)
        with self._lock:
            self.fields.update(
                {
                    "running": False,
                    "finished": utcNow().isoformat(),
                    "result": result,
                    "error": error,
                }
            )
            if bytes is not None:
                self.fields["bytes"] = bytes
            self._write()
        appendEvent(
            "sync_done",
            self.instrument,
            "%s, %s bytes"
            % (self.fields["result"], self.fields.get("bytes", 0)),
            result=self.fields["result"],
        )

    def locked(self):
        """Write a finished status because the lock was busy.

        Never hides an active run: another process may hold the lock, and
        its status must stay visible in the GUI.
        """
        carried = readStatus(self.statusName) or {}
        if carried.get("running") and heartbeatFresh(carried):
            appendEvent("locked", self.instrument, "already running")
            return
        writeStatus(
            self.statusName,
            {
                "source": self.fields.get("source"),
                "mode": self.fields.get("mode"),
                "start": utcNow().isoformat(),
                "finished": utcNow().isoformat(),
                "running": False,
                "result": "locked",
                "error": None,
                "bytes": 0,
                "lastDataAt": carried.get("lastDataAt"),
                "lastFile": carried.get("lastFile"),
                "lastFileAt": carried.get("lastFileAt"),
                "lastFileRun": carried.get("lastFileRun"),
            },
        )
        appendEvent("locked", self.instrument, "lock busy")
