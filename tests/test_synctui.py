"""Tests for the terminal GUI. Skipped when textual is not installed."""

import asyncio
import json
import os
import signal
import socket

import pytest

pytest.importorskip("textual")

import alerts  # noqa: E402
import syncstate  # noqa: E402
import synctui  # noqa: E402

SIZE = (100, 40)


def status(**overrides):
    now = syncstate.utcNow().isoformat()
    base = {
        "instrument": "inst@site",
        "result": "ok",
        "running": False,
        "finished": now,
        "heartbeat": now,
        "start": now,
        "source": "cron",
        "mode": "day",
        "bytes": 1234,
        "lastDataAt": now,
    }
    base.update(overrides)
    return base


async def settle(app, pilot):
    """Wait until the background read of state/ is shown."""
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


def run(scenario):
    """Run an async scenario with the app and pilot, return its result."""

    async def main():
        app = synctui.SyncTui()
        async with app.run_test(size=SIZE) as pilot:
            await settle(app, pilot)  # the first read runs in a thread
            return await scenario(app, pilot)

    return asyncio.run(main())


def startedProcesses(monkeypatch):
    """Record what startSync would spawn, without touching real syncs."""
    processes = []

    class FakeProcess:
        def __init__(self, args):
            self.args = args
            self.pid = 4242

    def fakePopen(args, **kwargs):
        processes.append(args)
        return FakeProcess(args)

    monkeypatch.setattr(synctui.subprocess, "Popen", fakePopen)
    return processes


# --------------------------------------------------------------- the main view


def testAppRendersRowsFromStateFiles(sandbox):
    syncstate.writeStatus("inst@site", status())
    syncstate.writeStatus("other@site", status(running=True, result="running"))

    async def scenario(app, pilot):
        table = app.query_one("#instruments")
        rows = [table.get_row_at(i)[0] for i in range(table.row_count)]
        # the running instrument comes before the one that finished fine
        assert rows == ["other@site", "inst@site"]
        summary = str(app.query_one("#summary").content)
        assert "running: 1" in summary
        disturbances = str(app.query_one("#disturbances").content)
        assert "no disturbances" in disturbances

    run(scenario)


def testAppShowsDisturbances(sandbox):
    syncstate.writeStatus("inst@site", status())
    state = alerts.loadState()
    state["endpoints"]["host.invalid:2200"] = {
        "open": True,
        "consecutiveFailures": 2,
        "consecutiveSuccesses": 0,
        "openedAt": "2026-11-06T08:00:00+00:00",
        "lastFailureAt": "2026-11-06T08:00:00+00:00",
        "lastReason": "Connection refused",
        "lastMessageAt": None,
        "acknowledged": False,
    }
    alerts.saveState(state)

    async def scenario(app, pilot):
        disturbances = str(app.query_one("#disturbances").content)
        assert "host" in disturbances
        assert "for " in disturbances

    run(scenario)


# ------------------------------------------------------------- detail pane














# ------------------------------------------------------------- key bindings










def testLogAndEventViewersOpen(sandbox):
    syncstate.writeStatus("inst@site", status())
    syncstate.appendEvent("sync_done", "inst@site", "ok, 1234 bytes")
    logDir = sandbox / "logs"
    logDir.mkdir(exist_ok=True)
    (logDir / "syncdata_2026-11-06.log").write_text("2026-11-06 10:00 mode cron all\n")

    async def scenario(app, pilot):
        await pilot.press("l")
        await pilot.pause()
        viewer = str(app.screen.query_one("Static").content)
        assert "mode cron all" in viewer
        await pilot.press("escape")

        await pilot.press("e")
        await pilot.pause()
        viewer = str(app.screen.query_one("Static").content)
        assert "sync_done" in viewer
        await pilot.press("escape")

    run(scenario)


def testBackButtonClosesTheLogViewer(sandbox):
    syncstate.writeStatus("inst@site", status())

    async def scenario(app, pilot):
        await pilot.press("l")
        await pilot.pause()
        assert isinstance(app.screen, synctui.ViewerScreen)
        await pilot.click("#back")
        await pilot.pause()
        assert not isinstance(app.screen, synctui.ViewerScreen)

    run(scenario)


def testProblemsComeFirstAndAreColoured(sandbox):
    syncstate.writeStatus("a_ok@site", status())
    syncstate.writeStatus("b_run@site", status(running=True, result="running"))
    syncstate.writeStatus("c_bad@site", status(result="rsync_failed", error="rsync: boom"))
    syncstate.writeStatus("d_warn@site", status(result="no_new_data"))

    async def scenario(app, pilot):
        table = app.query_one("#instruments")
        rows = [table.get_row_at(i)[0] for i in range(table.row_count)]
        assert rows == ["c_bad@site", "d_warn@site", "b_run@site", "a_ok@site"]
        statusCell = table.get_row_at(0)[1]
        assert statusCell.style == "bold red"
        # the reason is in the table, not only in the dialog
        assert "rsync: boom" in table.get_row_at(0)[4]

    run(scenario)


def testLastFileColumnReplacesTheDataAge(sandbox):
    run_ = status(start="2026-11-27T10:00:00+00:00")
    syncstate.writeStatus(
        "a@site", dict(run_, lastFile="2026/11/f_0042.jpg", lastFileRun=run_["start"])
    )
    syncstate.writeStatus(
        "b@site", dict(run_, lastFile="2026/11/old.jpg", lastFileRun="2026-11-26T10:00:00+00:00")
    )

    async def scenario(app, pilot):
        table = app.query_one("#instruments")
        labels = [str(c.label) for c in table.columns.values()]
        assert labels[-1] == "REALTIME" and labels[-2] == "LAST FILE"
        cells = {table.get_row_at(i)[0]: table.get_row_at(i)[5] for i in range(table.row_count)}
        assert str(cells["a@site"]) == "f_0042.jpg  (last sync)"  # no folder
        assert str(cells["b@site"]) == "old.jpg  (earlier)"
        assert cells["a@site"].style == "" and cells["b@site"].style == "dim"
        assert "Last file: f_0042.jpg  (last sync)" in detail(app)

    run(scenario)


def testDisturbancesSitAboveTheTable(sandbox):
    async def scenario(app, pilot):
        disturbances = app.query_one("#disturbances").region
        table = app.query_one("#instruments").region
        assert disturbances.y < table.y

    run(scenario)






def testTailLinesReadsFromTheEnd(tmp_path):
    path = tmp_path / "big.log"
    path.write_text("".join("line %i\n" % i for i in range(100000)))
    lines = synctui.tailLines(str(path), 3)
    assert lines == ["line 99997", "line 99998", "line 99999"]
    small = tmp_path / "small.log"
    small.write_text("a\nb\n")
    assert synctui.tailLines(str(small), 10) == ["a", "b"]


def testNothingIsReadWhileAScreenIsOpen(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status())
    reads = []
    real = synctui.statusview.build
    monkeypatch.setattr(synctui.statusview, "build", lambda *a, **k: reads.append(1) or real(*a, **k))

    async def scenario(app, pilot):
        await pilot.press("l")
        await pilot.pause()
        before = len(reads)
        app.refreshData()
        app.refreshData()
        await app.workers.wait_for_complete()
        assert len(reads) == before  # the viewer is open: no read
        await pilot.click("#back")
        await settle(app, pilot)
        assert len(reads) == before + 1  # shown right after Back

    run(scenario)


def testCursorStaysOnTheSameInstrument(sandbox):
    syncstate.writeStatus("a@site", status())
    syncstate.writeStatus("b@site", status())
    syncstate.writeStatus("c@site", status())

    async def scenario(app, pilot):
        await pilot.press("down", "down")
        assert app.selectedInstrument() == "c@site"
        # c fails: the sort moves it to the top, the cursor follows it
        syncstate.writeStatus("c@site", status(result="rsync_failed"))
        app.refreshData()
        await settle(app, pilot)
        assert app.selectedInstrument() == "c@site"

    run(scenario)


def testClosingTwiceDoesNotPopTheBaseScreen(sandbox):
    syncstate.writeStatus("inst@site", status())

    async def scenario(app, pilot):
        await pilot.press("l")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, synctui.ViewerScreen)
        # a double click or a queued event closes twice: no ScreenStackError
        screen.close()
        screen.close()
        await pilot.pause()
        assert not isinstance(app.screen, synctui.ViewerScreen)

    run(scenario)








def testStopSyncMessages():
    sent = []
    raw = {"hostname": socket.gethostname(), "pid": 7}
    assert synctui.stopSync(raw, kill=lambda p, s: sent.append((p, s))) == (
        "stopping the sync"
    )
    assert sent == [(7, signal.SIGTERM)]
    # a pid from another host means nothing here
    other = {"hostname": "elsewhere.invalid", "pid": 7}
    assert "elsewhere.invalid" in synctui.stopSync(other, kill=sent.append)
    assert len(sent) == 1

    def gone(pid, sig):
        raise ProcessLookupError

    assert "not running anymore" in synctui.stopSync(raw, kill=gone)
    assert "no process id" in synctui.stopSync({"hostname": raw["hostname"]})


def testQuitKeyEndsTheApp(sandbox):
    async def scenario(app, pilot):
        await pilot.press("q")

    # run() leaves the context when the app exits; a clean exit is the assert
    assert run(scenario) is None


# ----------------------------------------------------------------- startSync


def testStartSyncRunsDetached(sandbox, monkeypatch):
    calls = {}

    class FakeProcess:
        pid = 4242

    def fakePopen(args, **kwargs):
        calls["args"] = args
        calls["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr(synctui.subprocess, "Popen", fakePopen)
    process = synctui.startSync("inst@site", ["--days", "3"], root=str(sandbox))
    assert process.pid == 4242
    assert calls["kwargs"]["start_new_session"] is True  # survives closing the GUI
    assert calls["args"][-3:] == ["inst@site", "--days", "3"]
    assert os.path.isfile(calls["args"][-4])  # the script exists (src layout)
    log = (sandbox / "logs" / "hand_inst@site.log").read_text()
    assert "### START" in log


# ------------------------------------------------------------- detail pane


def detail(app):
    return str(app.query_one("#detailText").content)


def testDetailPaneSitsBelowTheListAndFollowsTheCursor(sandbox):
    syncstate.writeStatus("a@site", status(result="rsync_failed", error="rsync: boom"))
    syncstate.writeStatus("b@site", status(source="hand"))

    async def scenario(app, pilot):
        assert app.query_one("#instruments").region.y < app.query_one("#detail").region.y
        assert "a@site" in detail(app) and "rsync: boom" in detail(app)
        await pilot.press("down")
        await settle(app, pilot)
        assert "b@site" in detail(app) and "rsync: boom" not in detail(app)

    run(scenario)


def testDetailPaneExplainsNeverRunInstruments(sandbox):
    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    (directory / "inst@site.json").write_text('{"instrument": "inst@site"}')

    async def scenario(app, pilot):
        text = detail(app)
        assert "never ran" in text
        assert "No sync has run" in text
        assert "Source:" not in text  # no "-"-noise without a status

    run(scenario)


def testDetailPaneUpdatesLive(sandbox):
    syncstate.writeStatus("inst@site", status(running=True, result="running", currentFile="a.jpg"))

    async def scenario(app, pilot):
        assert "a.jpg" in detail(app)
        syncstate.writeStatus(
            "inst@site", status(running=True, result="running", currentFile="b.jpg")
        )
        syncstate.appendEvent("sync_start", "inst@site", "cron day")
        app.refreshDetail()  # what the 1.5 s timer does
        await settle(app, pilot)
        assert "b.jpg" in detail(app) and "a.jpg" not in detail(app)
        assert "sync_start" in detail(app)

    run(scenario)


def testDetailPaneShowsEventsAndTheHandLogOfThisInstrumentOnly(sandbox):
    syncstate.writeStatus("inst@site", status(result="partial", error="rsync: a\nrsync error: b"))
    syncstate.appendEvent("sync_done", "inst@site", "partial, 12 bytes")
    syncstate.appendEvent("sync_done", "other@site", "ok, 1 bytes")
    logDir = sandbox / "logs"
    logDir.mkdir(exist_ok=True)
    (logDir / "hand_inst@site.log").write_text("### START x\nsomething happened\n")

    async def scenario(app, pilot):
        text = detail(app)
        assert "rsync error: b" in text  # the whole error, not the first line
        assert "Recent events:" in text and "partial, 12 bytes" in text
        assert "ok, 1 bytes" not in text
        assert "something happened" in text

    run(scenario)


def testTimesAreLocalAndWithoutFractions(sandbox, monkeypatch):
    import time

    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    try:
        syncstate.writeStatus(
            "inst@site",
            status(start="2026-11-27T10:00:00.123456+00:00", finished="2026-11-27T10:05:09.999999+00:00"),
        )

        async def scenario(app, pilot):
            text = detail(app)
            assert "Start:     2026-11-27 11:00:00" in text  # CET, not UTC
            assert "Finished:  2026-11-27 11:05:09" in text
            assert ".123" not in text and "+00:00" not in text

        run(scenario)
        assert syncstate.localTime("2026-07-01T10:00:00+00:00") == "2026-07-01 12:00:00"  # CEST
        assert syncstate.localTime(None) == "-"
        assert syncstate.localTime("2026-11-27T10:00:00") == "2026-11-27 11:00:00"  # naive = UTC
    finally:
        monkeypatch.undo()
        time.tzset()


def testStartKeysSpawnTheRightArguments(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status())
    processes = startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        await pilot.press("s")
        await pilot.pause()
        assert processes[0][-3:] == ["inst@site", "--days", "3"]
        await pilot.press("S")
        await pilot.pause()
        assert processes[1][-3:] == ["inst@site", "--months", "2"]
        log = sandbox / "logs" / "hand_inst@site.log"
        assert "syncdata.py inst@site --days 3" in log.read_text()

    run(scenario)


def testStartIsRefusedWhileRunning(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status(running=True, result="running"))
    processes = startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        assert "Running" in detail(app)
        await pilot.press("s")
        await pilot.pause()
        assert processes == []

    run(scenario)


def testSyncAllStartsAtOnce(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status())
    processes = startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        await pilot.press("F")
        await pilot.pause()
        assert len(processes) == 1
        assert processes[0][-2:] == ["inst@site", "--all"]

    run(scenario)


def testSyncAllIsRefusedWhileRunning(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status(running=True, result="running"))
    processes = startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        await pilot.press("F")
        await pilot.pause()
        assert processes == []

    run(scenario)


def runningStatus(**overrides):
    return status(running=True, result="running", hostname=socket.gethostname(), pid=4242, **overrides)


def testStopKeyStopsARunningSync(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", runningStatus())
    killed = []
    monkeypatch.setattr(synctui.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    async def scenario(app, pilot):
        await pilot.press("x")
        await pilot.pause()

    run(scenario)
    assert killed == [(4242, signal.SIGTERM)]


def testStopKeyDoesNothingWhenNotRunning(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status(result="partial"))
    killed = []
    monkeypatch.setattr(synctui.os, "kill", lambda pid, sig: killed.append(pid))

    async def scenario(app, pilot):
        await pilot.press("x")
        await pilot.pause()

    run(scenario)
    assert killed == []


def testKeysWithoutInstruments(sandbox, monkeypatch):
    processes = startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        for key in ("s", "S", "x"):
            await pilot.press(key)
        await pilot.pause()

    run(scenario)  # a notice, no crash
    assert processes == []


def testRealtimeColumnAndDetail(sandbox):
    import json
    import time as timemod

    quick = sandbox / "quicklooks"
    quick.mkdir()
    newest = quick / "latest.jpg"
    newest.write_text("x")
    old = timemod.time() - 3 * 3600
    os.utime(newest, (old, old))  # three hours old: stale
    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    (directory / "inst@site.json").write_text(
        json.dumps(
            {
                "instrument": "inst@site",
                "user": "u",
                "host": "h.invalid",
                "sshOptions": "-p 22",
                "realtimePath": str(quick),
                "realtimeFiles": ["/remote/latest.jpg"],
            }
        )
    )
    syncstate.writeStatus("inst@site", status())
    syncstate.writeStatus(
        "realtime/inst@site",
        status(source="realtime", result="ok", error=None),
    )

    async def scenario(app, pilot):
        table = app.query_one("#instruments")
        cell = table.get_row_at(0)[6]
        assert str(cell).startswith("STALE 3 h")
        # a stale fetch lifts the healthy row to a warning
        assert table.get_row_at(0)[1].style == "yellow"
        text = detail(app)
        assert "Realtime:" in text and "STALE 3 h" in text and "fetch" in text

    run(scenario)


def testNoAcknowledgeOrMuteKeys(sandbox):
    syncstate.writeStatus("inst@site", status())

    async def scenario(app, pilot):
        keys = {binding[0] for binding in synctui.SyncTui.BINDINGS}
        assert not keys & {"a", "m", "u"}
        for key in ("a", "m", "u"):
            await pilot.press(key)  # nothing happens
        await pilot.pause()
        assert "MUTED" not in str(app.query_one("#summary").content)

    run(scenario)


def testCronKeyDeactivatesAndReactivates(sandbox):
    import json

    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    for name in ("a@site", "b@site"):
        (directory / ("%s.json" % name)).write_text(json.dumps({"instrument": name}))
        syncstate.writeStatus(name, status())
    syncstate.writeStatus("gone@site", status())  # no JSON: not listed

    async def scenario(app, pilot):
        table = app.query_one("#instruments")
        assert [table.get_row_at(i)[0] for i in range(table.row_count)] == ["a@site", "b@site"]
        await pilot.press("c")
        await settle(app, pilot)
        assert json.loads((directory / "a@site.json").read_text())["cronEnabled"] is False
        first = table.get_row_at(table.get_row_index("a@site"))
        assert str(first[1]) == "paused" and first[1].style == "magenta"
        assert first[0].style == "magenta"  # the name is coloured too
        assert "OUT of the cron syncs" in detail(app)
        # paused rows sit at the end; manual sync still works for them
        assert [str(table.get_row_at(i)[0]) for i in range(table.row_count)] == ["b@site", "a@site"]
        await pilot.press("c")
        await settle(app, pilot)
        assert "cronEnabled" not in json.loads((directory / "a@site.json").read_text())

    run(scenario)


def testPausedInstrumentCanStillBeStartedByHand(sandbox, monkeypatch):
    import json

    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    (directory / "a@site.json").write_text(json.dumps({"instrument": "a@site"}))
    syncstate.writeStatus("a@site", status())
    syncstate.setCronEnabled("a@site", False)
    processes = startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        await pilot.press("s")
        await pilot.pause()
        assert processes[0][-3:] == ["a@site", "--days", "3"]

    run(scenario)


def testAnEditorChangeShowsUpAndAWriteErrorIsReported(sandbox, monkeypatch):
    import json

    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    path = directory / "a@site.json"
    path.write_text(json.dumps({"instrument": "a@site"}))
    syncstate.writeStatus("a@site", status())

    async def scenario(app, pilot):
        table = app.query_one("#instruments")
        assert str(table.get_row_at(0)[1]) != "paused"
        # edited in place (the directory itself does not change)
        path.write_text(json.dumps({"instrument": "a@site", "cronEnabled": False}))
        app.refreshData()
        await settle(app, pilot)
        assert str(table.get_row_at(0)[1]) == "paused"

        def refuse(instrument, enabled):
            raise PermissionError("read-only file system")

        monkeypatch.setattr(synctui.syncstate, "setCronEnabled", refuse)
        await pilot.press("c")  # an error notice, no crash
        await pilot.pause()
        assert str(table.get_row_at(0)[1]) == "paused"

    run(scenario)


def testPostColumnShowsTheScriptResult(sandbox):
    import json

    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    for name in ("a@site", "b@site", "c@site"):
        config = {"instrument": name}
        if name != "c@site":
            config["postProcess"] = {"command": "true"}
        (directory / ("%s.json" % name)).write_text(json.dumps(config))
        syncstate.writeStatus(name, status())
    now = syncstate.utcNow().isoformat()
    syncstate.writeStatus(
        "post/a@site",
        status(result="failed", exitCode=3, error="exit code 3: no space left\nsecond line", finished=now),
    )
    syncstate.writeStatus("post/b@site", status(result="ok", finished=now))

    async def scenario(app, pilot):
        table = app.query_one("#instruments")
        cells = {str(table.get_row_at(i)[0]): table.get_row_at(i)[2] for i in range(table.row_count)}
        assert str(cells["a@site"]) == "FAILED (exit 3)" and cells["a@site"].style == "bold red"
        assert str(cells["b@site"]).startswith("ok ") and str(cells["b@site"]).endswith("ago")
        assert str(cells["c@site"]) == "-"  # no postProcess configured
        # a failed script lifts the row, which sorts to the top; the detail pane has the error
        assert str(table.get_row_at(0)[0]) == "a@site"
        assert "no space left" in detail(app) and "Post-processing error" in detail(app)
        summary = str(app.query_one("#disturbances").content)
        assert "post: a@site failed: exit code 3: no space left" in summary

    run(scenario)


def testResendKeyAnnouncesOpenWarningsAgain(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status())
    state = alerts.loadState()
    now = syncstate.utcNow().isoformat()
    state["cron"] = {"open": True, "openedAt": now, "lastMessageAt": now}
    alerts.saveState(state)
    calls = []
    real = alerts.resendAll
    monkeypatch.setattr(alerts, "resendAll", lambda: calls.append(real()) or calls[-1])

    async def scenario(app, pilot):
        await pilot.press("R")
        await app.workers.wait_for_complete()
        await pilot.pause()

    run(scenario)
    assert calls == [1]  # one open warning was announced again
