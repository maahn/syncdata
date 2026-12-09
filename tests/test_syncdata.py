import datetime
import glob
import os
import subprocess
import sys
import time

import pytest
from filelock import FileLock

import syncdata
import syncstate


def historyLog(tmp_path):
    files = glob.glob(str(tmp_path / "logs" / "*.log"))
    assert len(files) == 1
    with open(files[0]) as f:
        return f.read()


# ---------------------------------------------------------------- monthStrings


@pytest.mark.parametrize(
    "now, expected",
    [
        # 30-day steps gave March, March, January here
        (datetime.datetime(2026, 3, 31), ["2026/01", "2026/02", "2026/03"]),
        (datetime.datetime(2028, 3, 30), ["2028/01", "2028/02", "2028/03"]),
        (datetime.datetime(2026, 7, 31), ["2026/05", "2026/06", "2026/07"]),
        (datetime.datetime(2026, 1, 1), ["2025/11", "2025/12", "2026/01"]),
        (datetime.datetime(2026, 2, 15), ["2025/12", "2026/01", "2026/02"]),
    ],
)
def testMonthStringsAreCalendarMonths(now, expected):
    assert syncdata.monthStrings(now, 2, "%Y/%m") == expected


def testMonthStringsWithoutMonthlyFolders():
    assert syncdata.monthStrings(datetime.datetime(2026, 3, 31), 0, "") == [""]


# ------------------------------------------------------------ parseRsyncOutput


@pytest.mark.parametrize(
    "line, expected",
    [
        ("Total transferred file size: 0 bytes", 0),
        ("Total transferred file size: 1,234,567 bytes", 1234567),
        ("Total transferred file size: 1.234.567 bytes", 1234567),
    ],
)
def testParseRsyncOutput(line, expected):
    assert syncdata.parseRsyncOutput("other line\n%s\n" % line) == expected


def testParseRsyncOutputPrefersLiteralData():
    # files only compared again (new time stamp on the server) are "Matched
    # data": no new byte although "Total transferred file size" is large
    output = (
        "Number of regular files transferred: 157\n"
        "Total transferred file size: 3.598.251.681 bytes\n"
        "Literal data: 0 bytes\n"
        "Matched data: 3.598.251.681 bytes\n"
    )
    assert syncdata.parseRsyncOutput(output) == 0
    assert syncdata.parseRsyncOutput(output.replace("Literal data: 0", "Literal data: 1,644")) == 1644


def testIgnoredFilesAreNoNewData(tmp_path, monkeypatch):
    # a dead VISSS still writes its daily status file
    monkeypatch.setenv("FAKE_RSYNC_FILES", "2026/12/x_20261207_status.txt")
    monkeypatch.setenv("FAKE_RSYNC_SIZE", "1890")
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "1,890")
    ignore = ["*_status.txt"]
    _, error, transferred, _ = syncdata.sync(
        str(tmp_path / "local"), "/remote/", "-p 2200", "user", "host.invalid", "",
        ignore=ignore,
    )
    assert error is None and transferred == 0

    # with real data next to it only the status file is taken off
    monkeypatch.setenv("FAKE_RSYNC_FILES", "2026/12/x_20261207_status.txt a.mkv")
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "10,000")
    _, _, transferred, _ = syncdata.sync(
        str(tmp_path / "local"), "/remote/", "-p 2200", "user", "host.invalid", "",
        ignore=ignore,
    )
    assert transferred == 10000 - 1890

    # without a list (the default) every file counts
    monkeypatch.setenv("FAKE_RSYNC_FILES", "2026/12/x_20261207_status.txt")
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "1,890")
    _, _, transferred, _ = syncdata.sync(
        str(tmp_path / "local"), "/remote/", "-p 2200", "user", "host.invalid", "",
    )
    assert transferred == 1890


def testOnlyAStatusFileMeansNoNewData(anySync, instrument, monkeypatch):
    import syncstate

    instrument = dict(instrument, newDataIgnore=["*_status.txt"])
    monkeypatch.setenv("FAKE_RSYNC_FILES", "x_20261207_status.txt")
    monkeypatch.setenv("FAKE_RSYNC_SIZE", "1890")
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "1,890")
    anySync(**instrument)
    assert syncstate.readStatus("testinst@site")["result"] == "no_new_data"


def testNewDataIgnoreDefaultComesFromConfig(anySync, instrument, monkeypatch):
    import syncstate

    monkeypatch.setitem(syncdata.CONFIG, "newDataIgnore", ["*.tmp"])
    monkeypatch.setenv("FAKE_RSYNC_FILES", "a.tmp")
    monkeypatch.setenv("FAKE_RSYNC_SIZE", "500")
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "500")
    anySync(**instrument)
    assert syncstate.readStatus("testinst@site")["result"] == "no_new_data"


def testGlobalRsyncOptionsComeBeforeTheInstrumentOnes(tmp_path, monkeypatch):
    monkeypatch.setitem(syncdata.CONFIG, "rsyncOptions", "--size-only")
    _, _, _, command = syncdata.sync(
        str(tmp_path / "local"), "/remote/", "-p 2200", "user", "host.invalid",
        "--exclude='*.tmp'",
    )
    assert "--size-only --exclude='*.tmp'" in command

    monkeypatch.delitem(syncdata.CONFIG, "rsyncOptions")
    _, _, _, command = syncdata.sync(
        str(tmp_path / "local"), "/remote/", "-p 2200", "user", "host.invalid", ""
    )
    assert "--size-only" not in command


def testParseRsyncOutputWithoutStats():
    assert syncdata.parseRsyncOutput("rsync: connection unexpectedly closed") == 0


# ------------------------------------------------------------------------ sync


def callSync(tmp_path, localPath=None):
    return syncdata.sync(
        localPath or str(tmp_path / "local"),
        "/remote/",
        "-p 2200",
        "user",
        "host.invalid",
        "",
    )


def testSyncSuccess(tmp_path):
    output, error, transferred, command = callSync(tmp_path)
    assert error is None
    assert transferred == 1234
    assert "user@host.invalid:/remote/" in command


def testSyncReturnsFourValuesWhenDirectoryCannotBeCreated(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    output, error, transferred, command = callSync(tmp_path, str(blocker / "sub"))
    assert "Cannot create directory" in error
    assert transferred == 0


def testSyncKeepsBytesAndReportsErrorOnPartialFailure(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_RSYNC_EXIT", "23")
    output, error, transferred, command = callSync(tmp_path)
    assert transferred == 1234
    assert "rsync exit code 23" in error


def testSyncSurvivesExecutionFailure(tmp_path, monkeypatch):
    def fail(command, **kwargs):
        raise OSError("cannot start")

    monkeypatch.setattr(syncdata, "execute_stdout", fail)
    output, error, transferred, command = callSync(tmp_path)
    assert error == "cannot start"
    assert transferred == 0


# ------------------------------------------------------------------- progress


def testRsyncProgressSupportDetectsVersion(tmp_path, monkeypatch):
    writeScript = tmp_path / "rsync"
    writeScript.write_text('#!/bin/sh\necho "rsync version 3.2.3  protocol version 31"\n')
    writeScript.chmod(0o755)
    monkeypatch.setattr(syncdata, "RSYNC_BIN", str(writeScript))
    monkeypatch.setattr(syncdata, "_rsyncProgressSupported", None)
    assert syncdata.rsyncSupportsProgress() is True

    writeScript.write_text('#!/bin/sh\necho "rsync version 2.6.9  protocol version 30"\n')
    monkeypatch.setattr(syncdata, "_rsyncProgressSupported", None)
    assert syncdata.rsyncSupportsProgress() is False

    writeScript.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setattr(syncdata, "_rsyncProgressSupported", None)
    assert syncdata.rsyncSupportsProgress() is False


def testProgressOptOnlyWhenSupported(instrument, tmp_path):
    # without version output (the default fake) there is no progress flag
    syncdata.monthSync(2, **instrument)
    calls = (tmp_path / "rsync_calls.txt").read_text().splitlines()
    assert calls
    for call in calls:
        assert "--info=progress2" not in call


def testProgressFlagWithModernRsync(anySync, instrument, tmp_path, monkeypatch):
    writeScript = tmp_path / "bin" / "rsync"
    content = writeScript.read_text()
    writeScript.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "rsync version 3.2.3 protocol version 31"; exit 0; fi\n'
        + content.split("\n", 1)[1]
    )
    monkeypatch.setattr(syncdata, "_rsyncProgressSupported", None)
    assert anySync(**instrument) > 0
    calls = (tmp_path / "rsync_calls.txt").read_text().splitlines()
    assert calls
    for call in calls:
        assert "--info=progress2" in call
    # the sync itself still works with the flag
    assert syncstate.readStatus("testinst@site")["result"] == "ok"


def testExecute_stdoutParsesProgress(tmp_path):
    script = tmp_path / "progress.sh"
    script.write_text(
        '#!/bin/sh\nprintf " 1,234  45%%   1.2MB/s  0:00:30\\n"\nprintf "done\\n"\n'
    )
    script.chmod(0o755)
    percents = []
    code, output = syncdata.execute_stdout(
        str(script), onProgress=percents.append
    )
    assert percents == [45]
    assert "done" in output


def testExecute_stdoutHandsFilesOnAndKeepsThemOutOfTheLog(tmp_path, capsys):
    script = tmp_path / "files.sh"
    script.write_text(
        '#!/bin/sh\nprintf "FILE a/b.jpg\\n"\nprintf " 1,234  45%%   1.2MB/s  0:00:30\\n"\n'
        'printf "FILE c.jpg\\n"\nprintf "done\\n"\n'
    )
    script.chmod(0o755)
    files, percents = [], []
    code, output = syncdata.execute_stdout(
        str(script), onProgress=percents.append,
        onFile=lambda name, size: files.append((name, size)),
    )
    assert files == [("a/b.jpg", None), ("c.jpg", None)]
    assert percents == [45]
    assert "FILE" not in output
    assert "FILE" not in capsys.readouterr().out
    assert "done" in output


def testSyncPassesTheCurrentFileToTheStatus(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_RSYNC_FILES", "sub/ a/first.jpg b.jpg")

    class Tracker:
        def __init__(self):
            self.updates = []
            self.fields = {"start": "run-1"}

        def update(self, **fields):
            self.updates.append(fields)

    tracker = Tracker()
    output, error, transferred, command = syncdata.sync(
        str(tmp_path / "local"), "/remote/", "-p 2200", "user", "host.invalid", "",
        tracker=tracker,
    )
    assert error is None
    assert "--out-format='FILE %l %n'" in command
    assert "FILE" not in output
    # the directory is skipped; the first file shows at once (the next ones
    # fall into the 5 s throttle), and the folder end resets it
    first = tracker.updates[0]
    assert first["currentFile"] == first["lastFile"] == "a/first.jpg"
    assert first["lastFileRun"] == "run-1"
    last = tracker.updates[-1]
    assert (last["progress"], last["currentFile"]) == (None, None)
    assert last["lastFile"] == "b.jpg"  # the newest file stays as the last one


def testSigtermCancelsTheRunAndRecordsIt(
    anySync, instrument, posts, monkeypatch, tmp_path
):
    import signal

    import syncstate

    monkeypatch.setenv("FAKE_RSYNC_SLEEP", "30")
    before = signal.getsignal(signal.SIGTERM)
    # what Cancel in the GUI does, once rsync is running: another process
    # sends SIGTERM
    killer = subprocess.Popen(["sh", "-c", "sleep 1.5; kill -TERM %i" % os.getpid()])
    started = time.monotonic()
    try:
        anySync(**instrument)
    finally:
        killer.kill()
        killer.wait()
    assert time.monotonic() - started < 20  # rsync was killed, not awaited
    status = syncstate.readStatus("testinst@site")
    assert status["result"] == "cancelled"
    assert status["running"] is False
    assert posts == []  # a cancelled run is no failure
    assert signal.getsignal(signal.SIGTERM) == before


def testFailedRsyncRunStoresTheReasonInTheStatus(anySync, instrument, monkeypatch):
    import statusview
    import syncstate

    monkeypatch.setenv("FAKE_RSYNC_EXIT", "23")
    monkeypatch.setenv(
        "FAKE_RSYNC_ERROR", "rsync error: some files/attrs were not transferred (code 23)"
    )
    anySync(**instrument)
    status = syncstate.readStatus("testinst@site")
    assert status["result"] == "partial"
    # the rsync message first, then the exit code line
    assert status["error"].startswith("rsync error: some files/attrs")
    assert "rsync exit code 23" in status["error"]
    # and the table shows the reason, not only "partial"
    assert "rsync error: some files" in statusview.currentLabel(status)


def testProgressIsWrittenIntoTheStatus(anySync, instrument, tmp_path, monkeypatch):
    import syncstate

    writeScript = tmp_path / "bin" / "rsync"
    content = writeScript.read_text()
    # a fake rsync that prints a progress line before the stats
    writeScript.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "rsync version 3.2.3 protocol version 31"; exit 0; fi\n'
        'printf " 1,234  42%%   1.2MB/s  0:00:30\\n"\n'
        + content.split("\n", 1)[1]
    )
    monkeypatch.setattr(syncdata, "_rsyncProgressSupported", None)
    assert anySync(**instrument) > 0
    status = syncstate.readStatus("testinst@site")
    # the folder is done, so the progress is reset
    assert status["progress"] is None
    assert status["result"] == "ok"


def testStatusviewShowsThePercent(sandbox):
    import statusview

    status = {"running": True, "heartbeat": syncstate.utcNow().isoformat(),
              "progress": 42, "currentPath": "/remote/2026/11/", "bytes": 1234}
    label = statusview.currentLabel(status)
    assert "42 %" in label
    assert "2026/11" in label
    # without progress there is no percent
    status["progress"] = None
    assert "%" not in statusview.currentLabel(status)
    # the current file shows by its name
    status["currentFile"] = "2026/11/f_0001.jpg"
    assert statusview.currentLabel(status).endswith("f_0001.jpg")


def testStatusviewNamesNeverRunInstruments(sandbox):
    # no status file: say so instead of a cryptic "-"
    import statusview

    assert statusview.statusLabel(None) == "never ran"
    assert statusview.currentLabel(None) == "never ran"


# ------------------------------------------------------------- checkConnection


def testConnectionFailureReasonIsPrinted(monkeypatch, capsys):
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    monkeypatch.setenv("FAKE_SSH_MESSAGE", "Connection refused")
    with pytest.raises(syncdata.subprocess.CalledProcessError) as err:
        syncdata.checkConnection("ssh user@host.invalid exit")
    assert err.value.output == "Connection refused"
    assert "Connection refused" in capsys.readouterr().out


def testConnectionCheckDoesNotWaitForPersistentMaster(monkeypatch):
    # a ControlPersist master stays alive and keeps stdout/stderr open
    monkeypatch.setenv("FAKE_SSH_BACKGROUND", "4")
    start = time.time()
    syncdata.checkConnection("ssh user@host.invalid exit")
    assert time.time() - start < 3


def testConnectionCheckTimesOut(monkeypatch):
    monkeypatch.setenv("FAKE_SSH_HANG", "4")
    monkeypatch.setattr(syncdata, "sshTimeout", -14)  # results in a 1 s limit
    with pytest.raises(syncdata.subprocess.TimeoutExpired):
        syncdata.checkConnection("ssh user@host.invalid exit")


# ---------------------------------------------------------- monthSync / daySync


@pytest.fixture(params=["month", "day"])
def anySync(request):
    if request.param == "month":
        return lambda **kwargs: syncdata.monthSync(2, **kwargs)
    return lambda **kwargs: syncdata.daySync(3, **kwargs)


def testSyncTransfersData(anySync, instrument, posts):
    assert anySync(**instrument) > 0
    assert posts == []


def testConnectionFailureIsReportedWithReason(anySync, instrument, posts, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    monkeypatch.setenv("FAKE_SSH_MESSAGE", "Connection refused")
    assert anySync(**instrument) == 0
    assert len(posts) == 1
    assert "Connection refused" in posts[0]["text"]
    assert posts[0]["channel"] == "testchannel"


def testBusyLockIsNoProblemAndSendsNoMessage(anySync, instrument, posts, tmp_path):
    with FileLock(str(tmp_path / "syncdata.testinst@site.lock")):
        assert anySync(**instrument) == 0
    assert posts == []  # a long sync still running is not an error
    assert runStatus()["result"] == "locked"


def testPerRunMessagesStartWithError(anySync, instrument, posts, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    anySync(**instrument)
    assert posts[0]["text"].startswith("ERROR: ")


def testZeroBytesAreReportedWithRsyncError(anySync, instrument, posts, monkeypatch):
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "0")
    monkeypatch.setenv("FAKE_RSYNC_EXIT", "30")
    assert anySync(**instrument) == 0
    assert "rsync exit code 30" in posts[0]["text"]


def testPartialFailureDoesNotCountAsNoData(anySync, instrument, posts, monkeypatch):
    # e.g. the folder of the current day does not exist on the remote side yet
    monkeypatch.setenv("FAKE_RSYNC_EXIT", "23")
    assert anySync(**instrument) > 0
    assert posts == []


def testDirectoryFailureDoesNotCrash(anySync, instrument, posts, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    instrument["localPath"] = str(blocker)
    assert anySync(**instrument) == 0
    assert "Cannot create directory" in posts[0]["text"]


def testEmptyHostListDoesNotCrash(anySync, instrument, posts):
    instrument["host"] = []
    assert anySync(**instrument) == 0
    assert len(posts) == 1


def testMonthSyncVisitsEachMonthOnce(instrument, tmp_path):
    syncdata.monthSync(2, **instrument)
    calls = (tmp_path / "rsync_calls.txt").read_text().splitlines()
    assert len(calls) == 3
    expected = syncdata.monthStrings(datetime.datetime.utcnow(), 2, "%Y/%m")
    for call, month in zip(calls, expected):
        assert "/remote/%s/" % month in call


# ------------------------------------------------------------- postToMattermost


def testMattermostPostHasTimeout(posts):
    syncdata.postToMattermost("channel", "inst", "text")
    assert posts[0]["timeout"] == syncdata.mattermostTimeout


def testMattermostWithoutChannelOrUrlSendsNothing(posts, monkeypatch):
    syncdata.postToMattermost("", "inst", "text")
    monkeypatch.setattr(syncdata, "CONFIG", {})
    syncdata.postToMattermost("channel", "inst", "text")
    assert posts == []


def testMattermostOutageDoesNotRaise(posts):
    posts.exception = syncdata.requests.ConnectionError("down")
    syncdata.postToMattermost("channel", "inst", "text")


def testMattermostHttpErrorDoesNotRaise(posts, monkeypatch):
    from conftest import FakeResponse

    posts.response = FakeResponse(500)
    syncdata.postToMattermost("channel", "inst", "text")


# ------------------------------------------------------------------------ main


def twoInstruments(instrument):
    first = dict(instrument, instrument="first@site")
    second = dict(instrument, instrument="second@site")
    return first, second


def testMattermostOutageDoesNotStopRemainingInstruments(
    instrument, writeInstruments, runMain, posts, tmp_path, monkeypatch
):
    writeInstruments(*twoInstruments(instrument))
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    posts.exception = syncdata.requests.ConnectionError("down")
    runMain("hourly")
    assert [post["username"] for post in posts] == ["first@site", "second@site"]
    assert "done" in historyLog(tmp_path)


def testDirectoryFailureDoesNotStopRemainingInstruments(
    instrument, writeInstruments, runMain, tmp_path
):
    blocker = tmp_path / "file"
    blocker.write_text("")
    first, second = twoInstruments(instrument)
    first["localPath"] = str(blocker)
    writeInstruments(first, second)
    runMain("hourly")
    log = historyLog(tmp_path)
    assert "syncdata.second@site.lock" in log
    assert "done" in log


def testConnectionFailureReasonReachesHistoryLog(
    instrument, writeInstruments, runMain, tmp_path, monkeypatch
):
    writeInstruments(instrument)
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    monkeypatch.setenv("FAKE_SSH_MESSAGE", "Connection refused")
    runMain("hourly")
    assert "Connection refused" in historyLog(tmp_path)


@pytest.mark.parametrize("mode", ["hourly", "daily", "cron"])
def testCallOnCompleteRunsAlsoAfterFailedSync(
    mode, instrument, writeInstruments, runMain, monkeypatch, tmp_path
):
    # decided behaviour: post-processing also runs after failed syncs
    instrument["CallOnComplete"] = "process.sh"
    instrument["CallOnCompleteLog"] = str(tmp_path / "process.log")
    writeInstruments(instrument)
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    calls = []

    class Process:
        def wait(self):
            pass

    def fakeCallExt(*args):
        calls.append(args[0])
        return Process(), open(os.devnull, "w")

    monkeypatch.setattr(syncdata, "callExt", fakeCallExt)
    monkeypatch.setattr(syncdata, "processes", [])
    monkeypatch.setattr(syncdata, "logfiles", [])
    runMain(mode)
    assert calls == ["process.sh"]


# ----------------------------------------------------------------- run status


def runStatus():
    import syncstate

    return syncstate.readStatus("testinst@site")


def testRunStatusIsWrittenOnSuccess(anySync, instrument, posts):
    assert anySync(**instrument) > 0
    status = runStatus()
    assert status["result"] == "ok"
    assert status["bytes"] > 0
    assert status["source"] == "hand"
    assert status["mode"] in ("month", "day")
    assert status["running"] is False
    assert status["lastDataAt"]


def testRunStatusRecordsConnectionError(anySync, instrument, posts, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    monkeypatch.setenv("FAKE_SSH_MESSAGE", "Connection refused")
    assert anySync(**instrument) == 0
    status = runStatus()
    assert status["result"] == "connection"
    assert "Connection refused" in status["error"]


def testRunStatusRecordsLocked(anySync, instrument, posts, tmp_path):
    with FileLock(str(tmp_path / "syncdata.testinst@site.lock")):
        assert anySync(**instrument) == 0
    assert runStatus()["result"] == "locked"


def testRunStatusRecordsPartial(anySync, instrument, posts, monkeypatch):
    monkeypatch.setenv("FAKE_RSYNC_EXIT", "23")
    assert anySync(**instrument) > 0
    assert runStatus()["result"] == "partial"


def testRunStatusRecordsNoData(anySync, instrument, posts, monkeypatch):
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "0")
    assert anySync(**instrument) == 0
    assert runStatus()["result"] == "no_new_data"


def testMissingRemoteDirIsNoErrorOnlyTheBytesDecide(
    anySync, instrument, posts, monkeypatch
):
    # the day folder does not exist (yet): rsync complains, but the status
    # says what the bytes say
    monkeypatch.setenv("FAKE_RSYNC_EXIT", "23")
    monkeypatch.setenv(
        "FAKE_RSYNC_ERROR",
        "rsync: change_dir#3 in /remote/2026/11/06 failed: No such file or directory",
    )
    assert anySync(**instrument) > 0
    assert runStatus()["result"] == "ok"  # other folders brought data
    assert runStatus()["error"] is None
    assert posts == []
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "0")
    assert anySync(**instrument) == 0
    status = runStatus()
    assert status["result"] == "no_new_data"
    assert status["error"] == "no new data transferred"  # shown as the reason


def testStatusviewTreatsNoDataLikeALostConnection(sandbox):
    import statusview

    for result in ("no_new_data", "connection"):
        status = {"result": result, "running": False, "error": "x",
                  "finished": syncstate.utcNow().isoformat()}
        assert statusview.severity(status) == "error"
        assert statusview.currentLabel(status).startswith("for ")
    assert statusview.statusLabel({"result": "no_new_data"}) == "no new data"
    assert "remote_dir_missing" not in open(statusview.__file__).read()


def testRunStatusSurvivesABrokenStateDir(anySync, instrument, posts, monkeypatch):
    # writing the status must never stop the sync
    monkeypatch.setattr(syncstate, "ROOT", "/proc/nonexistent-syncdata-test")
    assert anySync(**instrument) > 0
    assert posts == []


def testRunStatusSourceCron(instrument, writeInstruments, runMain):
    writeInstruments(instrument)
    runMain("cron")
    assert runStatus()["source"] == "cron"


def testRsyncCommandWithoutFileLists(instrument, tmp_path):
    # the file lists made half of the history logs
    syncdata.monthSync(2, **instrument)
    calls = (tmp_path / "rsync_calls.txt").read_text().splitlines()
    assert calls
    for call in calls:
        assert "-v" not in call.split("--modify-window")[0].split()


def testNoUtcnowDeprecationWarning(anySync, instrument):
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        anySync(**instrument)
    assert not any("utcnow" in str(w.message) for w in caught)


# ------------------------------------------------------------ command line


def testInstrumentModeDefaultsToTwoMonths(instrument, writeInstruments, runMain, tmp_path):
    writeInstruments(instrument)
    runMain("testinst@site")
    calls = (tmp_path / "rsync_calls.txt").read_text().splitlines()
    assert len(calls) == 3  # the months, like before


def testDaysOptionSyncsLastDays(instrument, writeInstruments, runMain, tmp_path):
    writeInstruments(instrument)
    runMain("testinst@site", "--days", "3")
    calls = (tmp_path / "rsync_calls.txt").read_text().splitlines()
    assert len(calls) == 4
    assert runStatus()["mode"] == "day"


def testMonthsOptionSyncsLastMonths(instrument, writeInstruments, runMain, tmp_path):
    writeInstruments(instrument)
    runMain("testinst@site", "--months", "2")
    calls = (tmp_path / "rsync_calls.txt").read_text().splitlines()
    assert len(calls) == 3
    assert runStatus()["mode"] == "month"


def testAllOptionSyncsTheCompleteRemoteTree(instrument, writeInstruments, runMain, tmp_path):
    writeInstruments(instrument)
    runMain("testinst@site", "--all")
    calls = (tmp_path / "rsync_calls.txt").read_text().splitlines()
    assert len(calls) == 1  # one rsync, no month or day folders
    assert "user@host.invalid:/remote/ " in calls[0]
    assert calls[0].endswith("/data/")
    assert runStatus()["mode"] == "all"
    assert runStatus()["result"] == "ok"


def testAFullSyncIsNoHangingAlarm(sandbox, capsys):
    import alerts

    state = alerts.loadState()
    state["dryRun"] = True
    start = syncstate.utcNow() - datetime.timedelta(hours=5)
    status = {
        "running": True,
        "mode": "all",
        "start": start.isoformat(),
        "heartbeat": syncstate.utcNow().isoformat(),
    }
    alerts.checkHanging(state, {"a@site": {}}, {"a@site": status}, syncstate.utcNow())
    assert "possibly hanging" not in capsys.readouterr().out
    status["mode"] = "day"
    alerts.checkHanging(state, {"a@site": {}}, {"a@site": status}, syncstate.utcNow())
    assert "possibly hanging" in capsys.readouterr().out


def testUnknownOptionIsRejected(instrument, writeInstruments, runMain, tmp_path):
    # @logger.catch on main() logs the KeyError without re-raising; the run
    # must abort before anything is synced
    writeInstruments(instrument)
    runMain("testinst@site", "--weeks", "3")
    calls = (tmp_path / "rsync_calls.txt")
    assert not calls.exists() or calls.read_text() == ""


# ------------------------------------------------------------------- bare/GUI
def testBareSyncdataOpensTheTui(sandbox, runMain, monkeypatch):
    # bare `syncdata` in an interactive terminal opens the terminal GUI
    import types

    opened = []
    fake = types.SimpleNamespace(main=lambda: opened.append(True))
    monkeypatch.setitem(sys.modules, "synctui", fake)
    # pytest removes sys.__stdout__, hence raising=False
    tty = types.SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(sys, "__stdout__", tty, raising=False)
    monkeypatch.setattr(sys, "__stdin__", tty, raising=False)
    runMain()
    assert opened == [True]


def testBareSyncdataNeedsStdinTooAndGuiErrorsExitNonZero(
    sandbox, runMain, monkeypatch, capsys
):
    import types

    def crash():
        raise RuntimeError("boom")

    monkeypatch.setitem(sys.modules, "synctui", types.SimpleNamespace(main=crash))
    tty = types.SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(sys, "__stdout__", tty, raising=False)
    monkeypatch.setattr(
        sys, "__stdin__", types.SimpleNamespace(isatty=lambda: False), raising=False
    )
    with pytest.raises(SystemExit):  # stdin is no terminal: the list is printed
        runMain()
    assert "instruments:" in capsys.readouterr().out
    monkeypatch.setattr(sys, "__stdin__", tty, raising=False)
    with pytest.raises(SystemExit) as exc:  # the GUI crashes: exit code 1
        runMain()
    assert exc.value.code == 1


def testBareSyncdataWithoutTerminalListsInstruments(sandbox, runMain, capsys):
    # cron / pipes / CI: no TTY, so the instrument list stays
    with pytest.raises(SystemExit):
        runMain()
    assert "instruments:" in capsys.readouterr().out


def testRealtimeSubcommandDelegates(sandbox, runMain, monkeypatch):
    # `syncdata realtime [instrument]` hands the instrument over
    import types

    calls = []
    fake = types.SimpleNamespace(main=lambda instrument: calls.append(instrument))
    monkeypatch.setitem(sys.modules, "realtimedata", fake)
    runMain("realtime", "testinst@site")
    runMain("realtime")
    assert calls == ["testinst@site", None]
    # no sync run: no history log is opened
    assert not glob.glob(str(sandbox / "logs" / "syncdata_*.log"))


def testRealtimeSubcommandUnknownInstrumentExitsNonZero(
    sandbox, runMain, monkeypatch
):
    import types

    def main(instrument):
        raise KeyError("Did not find instrument %s" % instrument)

    monkeypatch.setitem(sys.modules, "realtimedata", types.SimpleNamespace(main=main))
    with pytest.raises(SystemExit) as exc:
        runMain("realtime", "nope@site")
    assert exc.value.code == 1


@pytest.mark.parametrize("code, ok", [(0, True)])
def testStatusModeExitCodes(instrument, writeInstruments, runMain, code, ok):
    import syncstate

    writeInstruments(instrument)
    runMain("hourly")  # writes a status
    with pytest.raises(SystemExit) as exc:
        runMain("status")
    assert exc.value.code == 0


def testStatusModeExitsOneOnDisturbance(instrument, writeInstruments, runMain):
    import alerts
    import syncstate

    writeInstruments(instrument)
    runMain("hourly")
    state = alerts.loadState()
    state["endpoints"]["host.invalid:2200"] = {
        "open": True,
        "consecutiveFailures": 2,
        "consecutiveSuccesses": 0,
        "openedAt": syncstate.utcNow().isoformat(),
        "lastFailureAt": syncstate.utcNow().isoformat(),
        "lastReason": "Connection refused",
        "lastMessageAt": None,
        "acknowledged": False,
    }
    alerts.saveState(state)
    with pytest.raises(SystemExit) as exc:
        runMain("status")
    assert exc.value.code == 1


def testStatusviewFlagsASilentCronAndAPileUp(sandbox):
    import statusview

    old = (syncstate.utcNow() - datetime.timedelta(hours=5)).isoformat()
    for i in range(6):
        syncstate.writeStatus(
            "i%i@site" % i,
            {"result": "rsync_failed", "running": False, "source": "cron",
             "start": old, "finished": old, "heartbeat": old},
        )
    view = statusview.build(configs={})
    assert "SILENT" in view["summary"]
    assert any(line.startswith("cron: no cron run for 5 h") for line in view["disturbances"])
    assert any("6 instruments failing at once" in line for line in view["disturbances"])
    assert {row["severity"] for row in view["rows"]} == {"error"}


def testStatusviewCachesTheConfigsUntilTheDirectoryChanges(sandbox, monkeypatch):
    import json as jsonlib

    import statusview

    statusview._configCache.update(key=None, at=0.0, configs={})
    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    (directory / "a@site.json").write_text(jsonlib.dumps({"instrument": "a@site"}))
    loads = []
    real = statusview.syncdata_loadInstruments
    monkeypatch.setattr(
        statusview, "syncdata_loadInstruments", lambda: loads.append(1) or real()
    )
    assert set(statusview._loadConfigs()) == {"a@site"}
    statusview._loadConfigs()
    assert len(loads) == 1  # the second call came from the cache
    (directory / "b@site.json").write_text(jsonlib.dumps({"instrument": "b@site"}))
    assert set(statusview._loadConfigs()) == {"a@site", "b@site"}
    assert len(loads) == 2


def testLastFileIsKeptAndTellsLastSyncFromEarlier(anySync, instrument, monkeypatch):
    import statusview
    import syncstate

    monkeypatch.setenv("FAKE_RSYNC_FILES", "sub/ 2026/11/a.jpg 2026/11/b.jpg")
    anySync(**instrument)
    status = syncstate.readStatus("testinst@site")
    # the newest file of the run; the GUI shows it without its folder
    assert status["lastFile"].endswith("b.jpg")  # the newest, not the one shown first
    assert status["lastFileRun"] == status["start"]
    label, kind = statusview.lastFileLabel(status)
    assert "/" not in label.split("  ")[0]
    assert label.endswith("(last sync)") and kind == "run"

    # the next run transfers nothing: the file stays, but it is from an earlier sync
    monkeypatch.setenv("FAKE_RSYNC_FILES", "")
    anySync(**instrument)
    later = syncstate.readStatus("testinst@site")
    assert later["lastFile"] == status["lastFile"]
    assert later["lastFileRun"] == status["start"] != later["start"]
    label, kind = statusview.lastFileLabel(later)
    assert label.endswith("(earlier)") and kind == "earlier"


def testLastFileLabelWithoutAFile():
    import statusview

    assert statusview.lastFileLabel(None) == ("-", "none")
    assert statusview.lastFileLabel({"start": "x"}) == ("-", "none")
    running = {"start": "x", "lastFile": "d/f.jpg", "lastFileRun": "x", "running": True,
               "heartbeat": syncstate.utcNow().isoformat()}
    assert statusview.lastFileLabel(running)[0] == "f.jpg  (this sync)"


def testRealtimeLabelCoversTheStates(sandbox):
    import statusview

    now = syncstate.utcNow()
    quick = sandbox / "q"
    quick.mkdir()
    config = {"realtimePath": str(quick), "realtimeFiles": ["/r/latest.jpg"]}
    assert statusview.realtimeLabel({}, None, now) == ("-", "none")
    assert statusview.realtimeLabel(config, None, now) == ("never fetched", "never")

    target = quick / "latest.jpg"
    target.write_text("x")
    age = lambda seconds: os.utime(target, (time.time() - seconds,) * 2)
    age(270)
    assert statusview.realtimeLabel(config, {"result": "ok"}, now) == ("ok 4 min", "ok")
    age(3 * 3600 + 60)
    assert statusview.realtimeLabel(config, {"result": "ok"}, now) == ("STALE 3 h", "stale")
    # the limit can be set per instrument
    assert statusview.realtimeLabel(dict(config, realtimeMaxAge=6 * 3600), {"result": "ok"}, now)[1] == "ok"
    text, kind = statusview.realtimeLabel(config, {"result": "connection"}, now)
    assert (text, kind) == ("fetch failed (file 3 h old)", "error")
    running = {"running": True, "heartbeat": now.isoformat()}
    assert statusview.realtimeLabel(config, running, now) == ("fetching", "running")


# ----------------------------------------------------------- deactivated (cron off)


def twoInstrumentsOnDisk(instrument, writeInstruments, tmp_path):
    other = dict(instrument, instrument="other@site", localPath=str(tmp_path / "data2"))
    writeInstruments(instrument, other)
    return other


def rsyncCalls(tmp_path):
    path = tmp_path / "rsync_calls.txt"
    return path.read_text().splitlines() if path.exists() else []


def testDeactivatedInstrumentSkipsTheCronAndAllModes(
    instrument, writeInstruments, runMain, tmp_path
):
    twoInstrumentsOnDisk(instrument, writeInstruments, tmp_path)
    syncstate.setCronEnabled("testinst@site", False)
    for mode in ("cron", "hourly", "daily"):
        (tmp_path / "rsync_calls.txt").write_text("")
        runMain(mode)
        calls = rsyncCalls(tmp_path)
        assert calls, mode  # the other instrument still ran
        assert not any(str(tmp_path / "data") + "/" in call for call in calls), mode
        assert any("data2" in call for call in calls), mode


def testDeactivatedInstrumentStillSyncsByHand(
    instrument, writeInstruments, runMain, tmp_path
):
    twoInstrumentsOnDisk(instrument, writeInstruments, tmp_path)
    syncstate.setCronEnabled("testinst@site", False)
    runMain("testinst@site", "--days", "1")
    calls = rsyncCalls(tmp_path)
    assert calls and all("/data/" in call for call in calls)
    assert runStatus()["result"] == "ok"
    # and it is back in the cron when re-enabled
    syncstate.setCronEnabled("testinst@site", True)
    (tmp_path / "rsync_calls.txt").write_text("")
    runMain("hourly")
    assert any("/data/" in call for call in rsyncCalls(tmp_path))


def testCronEnabledIsEditedInTheJsonAndKeepsItsLayout(sandbox):
    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    path = directory / "a@site.json"
    original = '{\n    "user": "u",\n    "host": "h",\n    "note": "ä",\n    "sshOptions": "-p 22"\n}\n'
    path.write_text(original)
    assert syncstate.setCronEnabled("a@site", False) is False
    text = path.read_text()
    import json as jsonlib

    data = jsonlib.loads(text)
    assert data["cronEnabled"] is False
    assert list(data)[:4] == ["user", "host", "note", "sshOptions"]  # order kept
    assert '\n    "user": "u",' in text and "ä" in text and text.endswith("\n}\n")
    assert syncstate.cronDisabled(data)
    # back in: the key is removed again, the file is as it was
    assert syncstate.setCronEnabled("a@site", True) is True
    assert path.read_text() == original
    assert list(directory.glob(".*tmp")) == []  # no temp file left


def testCronDisabledAcceptsWhatAnEditorWrites():
    for value in (False, "false", "False", "no", "off", 0):
        assert syncstate.cronDisabled({"cronEnabled": value}), value
    for value in (True, "true", 1, None):
        assert not syncstate.cronDisabled({"cronEnabled": value}), value
    assert not syncstate.cronDisabled({}) and not syncstate.cronDisabled(None)


def testSetCronEnabledFailsCleanly(sandbox):
    with pytest.raises(OSError):
        syncstate.setCronEnabled("missing@site", False)  # no such JSON
    directory = sandbox / "instruments"
    directory.mkdir(exist_ok=True)
    (directory / "bad@site.json").write_text("not json")
    with pytest.raises(ValueError):
        syncstate.setCronEnabled("bad@site", False)
    assert (directory / "bad@site.json").read_text() == "not json"  # untouched


def testStatusviewHidesInstrumentsWithoutAJsonAndMarksPausedOnes(sandbox):
    import statusview

    now = syncstate.utcNow().isoformat()
    for name in ("a@site", "b@site", "gone@site"):
        syncstate.writeStatus(
            name, {"result": "ok", "running": False, "finished": now, "heartbeat": now, "source": "cron", "start": now}
        )
    configs = {"a@site": {}, "b@site": {"cronEnabled": False}}
    view = statusview.build(configs=configs)
    assert [row["instrument"] for row in view["rows"]] == ["a@site", "b@site"]  # gone@site is hidden
    paused = view["rows"][1]
    assert paused["status"] == "paused" and paused["severity"] == "paused" and paused["disabled"]
    # without any JSON all statuses are shown (nothing readable at all)
    assert len(statusview.build(configs={})["rows"]) == 3


def testPausedInstrumentStaysInPlaceAndNeverRaisesAlarms(sandbox):
    import alerts
    import statusview

    old = (syncstate.utcNow() - datetime.timedelta(hours=1)).isoformat()
    failing = {"result": "rsync_failed", "running": False, "finished": old, "heartbeat": old, "start": old, "source": "cron"}
    syncstate.writeStatus("a@site", dict(failing))
    syncstate.writeStatus("b@site", dict(failing))
    view = statusview.build(configs={"a@site": {"cronEnabled": False}, "b@site": {}})
    assert [row["instrument"] for row in view["rows"]] == ["a@site", "b@site"]  # alphabetical
    assert [row["severity"] for row in view["rows"]] == ["paused", "error"]
    # pile-up counts only active instruments with a JSON
    syncdata.CONFIG["alertsBulkThreshold"] = 2
    try:
        assert not any("failing at once" in line for line in view["disturbances"])
    finally:
        syncdata.CONFIG.pop("alertsBulkThreshold", None)


def testEvaluateIgnoresDeactivatedInstrumentsAndClosesUnusedEndpoints(
    sandbox, instrument, writeInstruments, posts, monkeypatch
):
    import alerts

    monkeypatch.setitem(syncdata.CONFIG, "alertsDryRun", False)
    writeInstruments(instrument)
    configs = syncdata.loadInstruments("%s/instruments" % syncdata.ROOT)
    old = syncstate.utcNow().isoformat()
    for i in range(2):  # two failed runs open the disturbance
        syncstate.writeStatus(
            "testinst@site",
            {"result": "rsync_failed", "running": False, "finished": "k%i" % i,
             "heartbeat": old, "start": old, "source": "cron"},
        )
        alerts.evaluate(configs)
    state = alerts.loadState()
    endpoint = "host.invalid:2200"
    assert state["endpoints"][endpoint]["open"] is True
    sent = len(posts)

    syncstate.setCronEnabled("testinst@site", False)
    syncstate.writeStatus(
        "testinst@site",
        {"result": "rsync_failed", "running": False, "finished": "k9",
         "heartbeat": old, "start": old, "source": "cron"},
    )
    alerts.evaluate()
    state = alerts.loadState()
    assert state["endpoints"][endpoint]["open"] is False  # nobody active uses it
    assert len(posts) == sent  # closed silently: no resolve message either


# ------------------------------------------------------------ post-processing


def withPost(instrument, command, **extra):
    return dict(instrument, postProcess=dict({"command": command}, **extra))


def postStatus():
    return syncstate.readPostStatus("testinst@site")


def testPostProcessRunsAfterNewDataAndRecordsTheResult(
    instrument, writeInstruments, runMain, tmp_path
):
    marker = tmp_path / "ran.txt"
    writeInstruments(withPost(instrument, "echo done > %s" % marker))
    runMain("testinst@site", "--days", "1")
    assert marker.read_text().strip() == "done"
    status = postStatus()
    assert status["result"] == "ok" and status["exitCode"] == 0
    assert status["running"] is False and status["mode"] == "post"
    assert runStatus()["mode"] == "day"  # the data status is not overwritten
    assert "ran.txt" not in str(syncstate.allStatuses())


def testPostProcessSkippedWithoutNewData(
    instrument, writeInstruments, runMain, tmp_path, monkeypatch
):
    marker = tmp_path / "ran.txt"
    writeInstruments(withPost(instrument, "echo done > %s" % marker))
    monkeypatch.setenv("FAKE_RSYNC_BYTES", "0")
    runMain("testinst@site", "--days", "1")
    assert not marker.exists()
    assert postStatus() is None


def testPostProcessFailureKeepsExitCodeAndTheEndOfTheOutput(
    instrument, writeInstruments, runMain
):
    writeInstruments(withPost(instrument, "echo first; echo disk full >&2; exit 3"))
    runMain("testinst@site", "--days", "1")
    status = postStatus()
    assert status["result"] == "failed" and status["exitCode"] == 3
    assert status["error"].split("\n")[0] == "exit code 3: disk full"
    assert "first" in status["error"]
    assert runStatus()["result"] == "ok"  # the sync itself was fine


def testPostProcessTimeout(instrument, writeInstruments, runMain):
    writeInstruments(withPost(instrument, "sleep 30", timeout=1))
    started = time.monotonic()
    runMain("testinst@site", "--days", "1")
    assert time.monotonic() - started < 20
    assert postStatus()["result"] == "timeout"


def testPostProcessLogAndSshPrefix(instrument, writeInstruments, runMain, tmp_path):
    log = tmp_path / "my.log"
    writeInstruments(withPost(instrument, "hello", log=str(log), ssh="echo via-ssh;"))
    runMain("testinst@site", "--days", "1")
    text = log.read_text()
    assert "### START" in text and "via-ssh" in text


def testStatusviewPostLabels(sandbox):
    import statusview

    now = syncstate.utcNow()
    cfg = {"postProcess": {"command": "x"}}
    assert statusview.postLabel({}, None, now) == ("-", "none")
    assert statusview.postLabel(cfg, None, now) == ("never ran", "never")
    ok = {"result": "ok", "finished": (now - datetime.timedelta(minutes=5)).isoformat()}
    finished = syncstate.localTime(ok["finished"], statusview.CLOCK)
    assert statusview.postLabel(cfg, ok, now) == ("ok " + finished, "ok")
    assert statusview.postLabel(cfg, {"result": "failed", "exitCode": 2}, now) == ("FAILED (exit 2)", "error")
    assert statusview.postLabel(cfg, {"result": "timeout"}, now) == ("TIMEOUT", "error")
    running = {"running": True, "heartbeat": now.isoformat()}
    assert statusview.postLabel(cfg, running, now) == ("running", "running")


# ------------------------------------------------------------------ the HTML page


def htmlView(rows=None, disturbances=()):
    row = {
        "instrument": "a@site", "disabled": False, "status": "ok", "post": "-", "source": "cron",
        "current": "2026-11-05 13:04", "lastFile": "f.jpg  (last sync)", "realtime": "-", "severity": "ok",
        "postKind": "none", "lastFileKind": "run", "realtimeKind": "none",
    }
    return {"summary": "syncdata   running: 0", "disturbances": list(disturbances), "rows": rows or [row]}


def testHtmlPageHasTheTableTheColoursAndEscapesEverything(sandbox):
    import statusview

    bad = dict(htmlView()["rows"][0], instrument="<script>x</script>", status="error",
               severity="error", current="for 3 h  a & b")
    paused = dict(htmlView()["rows"][0], instrument="p@site", disabled=True, status="paused", severity="paused")
    page = statusview.renderHtml(htmlView([bad, paused], ["pile-up (visss1): 3 <failing>"]))
    assert '<meta http-equiv="refresh" content="60">' in page
    assert "<th>REALTIME</th>" in page and page.index("<th>INSTRUMENT</th>") < page.index("<th>STATUS</th>")
    assert "<script>x</script>" not in page and "&lt;script&gt;x&lt;/script&gt;" in page
    assert "a &amp; b" in page and "3 &lt;failing&gt;" in page
    assert '<td class="error">error</td>' in page
    assert '<td class="paused">p@site</td>' in page and '<td class="paused">paused</td>' in page
    assert 'class="summary bad"' in page and "no disturbances" not in page
    assert "no disturbances" in statusview.renderHtml(htmlView())
    # "ok" is green in the status columns; the CURRENT / LAST text stays plain
    ok = statusview.renderHtml(htmlView([dict(htmlView()["rows"][0], post="ok 2026-11-05 13:04", postKind="ok", realtime="ok 4 min", realtimeKind="ok")]))
    assert ".ok { color:var(--ok); }" in ok
    assert '<td class="ok">ok</td>' in ok  # STATUS
    assert '<td class="ok">ok 2026-11-05 13:04</td>' in ok and '<td class="ok">ok 4 min</td>' in ok
    assert "<td>2026-11-05 13:04</td>" in ok  # CURRENT / LAST of a healthy row: no class
    assert "<script" not in statusview.renderHtml(htmlView())  # no JavaScript at all


def testStatusHtmlIsWrittenAtomicallyAndOnlyWhenConfigured(sandbox, monkeypatch):
    import statusview

    assert statusview.writeStatusHtml(view=htmlView()) is None  # no setting: nothing
    target = sandbox / "web" / "status.html"
    monkeypatch.setitem(syncdata.CONFIG, "statusHtml", str(target))
    assert statusview.writeStatusHtml(view=htmlView()) == str(target)
    assert "a@site" in target.read_text(encoding="utf-8")
    assert oct(target.stat().st_mode & 0o777) == "0o644"
    assert [p.name for p in target.parent.iterdir()] == ["status.html"]  # no temp file
    # a path that cannot be written never raises
    monkeypatch.setitem(syncdata.CONFIG, "statusHtml", "/proc/nope/status.html")
    assert statusview.writeStatusHtml(view=htmlView()) is None


def testEverySyncRunWritesTheStatusPage(instrument, writeInstruments, runMain, tmp_path, monkeypatch):
    target = tmp_path / "status.html"
    monkeypatch.setitem(syncdata.CONFIG, "statusHtml", str(target))
    writeInstruments(instrument)
    runMain("testinst@site", "--days", "1")
    page = target.read_text(encoding="utf-8")
    assert "testinst@site" in page and '<td class="ok">ok</td>' in page


def testStatusCommandCanWriteThePageOnce(instrument, writeInstruments, runMain, tmp_path, capsys):
    writeInstruments(instrument)
    runMain("testinst@site", "--days", "1")
    target = tmp_path / "once.html"
    with pytest.raises(SystemExit):
        runMain("status", "--html", str(target))
    assert "testinst@site" in target.read_text(encoding="utf-8")
    assert "status page written to" in capsys.readouterr().out
