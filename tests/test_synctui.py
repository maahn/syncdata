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


# ------------------------------------------------------------- start dialog


def testClickOnRowOpensTheStartDialog(sandbox):
    syncstate.writeStatus("inst@site", status())

    async def scenario(app, pilot):
        # first data row: header is row 0 of the table region
        await pilot.click("#instruments", offset=(10, 1))
        dialog = app.screen
        assert isinstance(dialog, synctui.StartDialog)
        text = str(dialog.query_one("#dialogText").content)
        assert "inst@site" in text
        await pilot.press("escape")
        assert not isinstance(app.screen, synctui.StartDialog)

    run(scenario)


def testDialogExplainsNeverRunInstruments(sandbox):
    # no status file: the dialog explains instead of showing "-" everywhere
    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    (directory / "inst@site.json").write_text('{"instrument": "inst@site"}')

    async def scenario(app, pilot):
        await pilot.click("#instruments", offset=(10, 1))
        dialog = app.screen
        assert isinstance(dialog, synctui.StartDialog)
        text = str(dialog.query_one("#dialogText").content)
        assert "never ran" in text
        assert "No sync has run" in text
        assert "Source:" not in text  # no "-"-noise without a status
        # starting is still possible
        assert dialog.query_one("#startDays").disabled is False

    run(scenario)


def testStartButtonsSpawnTheRightArguments(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status())
    processes = startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        await pilot.click("#instruments", offset=(10, 1))
        await pilot.click("#startDays")
        await pilot.pause()
        assert len(processes) == 1
        args = processes[0]
        assert args[-3:] == ["inst@site", "--days", "3"]

        await pilot.click("#instruments", offset=(10, 1))
        await pilot.click("#startMonths")
        await pilot.pause()
        assert processes[1][-3:] == ["inst@site", "--months", "2"]

    run(scenario)


def testStartWritesIntoTheHandLog(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status())
    startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        await pilot.click("#instruments", offset=(10, 1))
        await pilot.click("#startDays")
        await pilot.pause()
        log = sandbox / "logs" / "hand_inst@site.log"
        assert log.exists()
        assert "syncdata.py inst@site --days 3" in log.read_text()

    run(scenario)


def testRunningInstrumentDisablesTheButtons(sandbox):
    syncstate.writeStatus("inst@site", status(running=True, result="running"))

    async def scenario(app, pilot):
        await pilot.click("#instruments", offset=(10, 1))
        dialog = app.screen
        assert isinstance(dialog, synctui.StartDialog)
        assert dialog.query_one("#startDays").disabled is True
        assert dialog.query_one("#startMonths").disabled is True
        text = str(dialog.query_one("#dialogText").content)
        assert "Already running" in text

    run(scenario)


def testStartIsRefusedWhenTheStatusChanged(sandbox, monkeypatch):
    # the dialog opened while the instrument was idle; it is running now
    syncstate.writeStatus("inst@site", status())
    processes = startedProcesses(monkeypatch)

    async def scenario(app, pilot):
        dialog = synctui.StartDialog("inst@site", status(), running=False)
        app.push_screen(dialog)
        await pilot.pause()
        syncstate.writeStatus("inst@site", status(running=True, result="running"))
        await pilot.click("#startDays")
        await pilot.pause()
        assert processes == []

    run(scenario)


# ------------------------------------------------------------- key bindings


def testAcknowledgeKeyWritesTheState(sandbox):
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
        await pilot.press("a")
        await pilot.pause()
        assert alerts.loadState()["endpoints"]["host.invalid:2200"]["acknowledged"] is True

    run(scenario)


def testMuteKeyWritesMutedUntil(sandbox):
    async def scenario(app, pilot):
        await pilot.press("m")
        await pilot.pause()
        assert alerts.loadState()["mutedUntil"]

    run(scenario)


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


def testBackButtonsCloseTheScreens(sandbox):
    syncstate.writeStatus("inst@site", status())

    async def scenario(app, pilot):
        # the status dialog: Back sits next to Cancel
        await pilot.click("#instruments", offset=(10, 1))
        assert isinstance(app.screen, synctui.StartDialog)
        assert app.screen.query_one("#back")
        assert app.screen.query_one("#cancel")
        await pilot.click("#back")
        await pilot.pause()
        assert not isinstance(app.screen, synctui.StartDialog)

        # the log viewer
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
        assert "rsync: boom" in table.get_row_at(0)[3]

    run(scenario)


def testDisturbancesSitAboveTheTable(sandbox):
    async def scenario(app, pilot):
        disturbances = app.query_one("#disturbances").region
        table = app.query_one("#instruments").region
        assert disturbances.y < table.y

    run(scenario)


def testDialogShowsEventsAndTheHandLog(sandbox):
    syncstate.writeStatus("inst@site", status(result="partial", error="rsync: a\nrsync error: b"))
    syncstate.appendEvent("sync_done", "inst@site", "partial, 12 bytes")
    syncstate.appendEvent("sync_done", "other@site", "ok, 1 bytes")
    logDir = sandbox / "logs"
    logDir.mkdir(exist_ok=True)
    (logDir / "hand_inst@site.log").write_text("### START x\nsomething happened\n")

    async def scenario(app, pilot):
        await pilot.click("#instruments", offset=(10, 1))
        text = str(app.screen.query_one("#dialogText").content)
        assert "rsync error: b" in text  # the whole error, not the first line
        assert "Recent events:" in text and "partial, 12 bytes" in text
        assert "ok, 1 bytes" not in text  # only this instrument's events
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
        syncstate.appendEvent("sync_done", "inst@site", "ok")

        async def scenario(app, pilot):
            await pilot.click("#instruments", offset=(10, 1))
            text = str(app.screen.query_one("#dialogText").content)
            assert "Start:    2026-11-27 11:00:00" in text  # CET, not UTC
            assert "Finished: 2026-11-27 11:05:09" in text
            assert ".123" not in text and "+00:00" not in text

        run(scenario)
        assert syncstate.localTime("2026-07-01T10:00:00+00:00") == "2026-07-01 12:00:00"  # CEST
        assert syncstate.localTime(None) == "-"
        assert syncstate.localTime("2026-11-27T10:00:00") == "2026-11-27 11:00:00"  # naive = UTC
    finally:
        monkeypatch.undo()
        time.tzset()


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


def testDialogShowsTheCurrentFile(sandbox):
    syncstate.writeStatus(
        "inst@site",
        status(running=True, result="running", currentFile="2026/11/05/f_0001.jpg"),
    )

    async def scenario(app, pilot):
        await pilot.click("#instruments", offset=(10, 1))
        text = str(app.screen.query_one("#dialogText").content)
        assert "File:     2026/11/05/f_0001.jpg" in text
        table = app.query_one("#instruments")
        assert "f_0001.jpg" in table.get_row_at(0)[3]

    run(scenario)


def runningStatus(**overrides):
    return status(
        running=True,
        result="running",
        hostname=socket.gethostname(),
        pid=4242,
        **overrides
    )


def testCancelStopsARunningSync(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", runningStatus())
    killed = []
    monkeypatch.setattr(synctui.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    async def scenario(app, pilot):
        await pilot.click("#instruments", offset=(10, 1))
        assert str(app.screen.query_one("#cancel").label) == "Cancel sync"
        await pilot.click("#cancel")
        await pilot.pause()
        assert not isinstance(app.screen, synctui.StartDialog)

    run(scenario)
    assert killed == [(4242, signal.SIGTERM)]


def testCancelOnAFinishedInstrumentOnlyCloses(sandbox, monkeypatch):
    syncstate.writeStatus("inst@site", status(result="partial"))
    killed = []
    monkeypatch.setattr(synctui.os, "kill", lambda pid, sig: killed.append(pid))

    async def scenario(app, pilot):
        await pilot.click("#instruments", offset=(10, 1))
        await pilot.click("#cancel")
        await pilot.pause()
        assert not isinstance(app.screen, synctui.StartDialog)

    run(scenario)
    assert killed == []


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
