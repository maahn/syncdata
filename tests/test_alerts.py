import datetime
import json
import os
import time

import pytest

import alerts
import syncdata
import syncstate

NOW = datetime.datetime(2026, 11, 6, 12, 0, 0, tzinfo=datetime.timezone.utc)


def later(hours=0, minutes=0):
    return NOW + datetime.timedelta(hours=hours, minutes=minutes)


@pytest.fixture(autouse=True)
def dryRun(sandbox, monkeypatch):
    monkeypatch.setattr(syncdata, "CONFIG", {"mattermostWebhookUrl": "https://x.invalid/hook"})
    return sandbox


def config(**overrides):
    base = {
        "instrument": "visss3_leader_data@hyy",
        "user": "user",
        "host": "hyy.invalid",
        "sshOptions": "-p 2204",
        "rsyncOptions": "",
        "remotePath": "/remote",
        "localPath": "data",
        "monthString": "%Y/%m",
        "dayString": "%d",
        "channel": "testchannel",
        "group": "",
        "CallOnComplete": "",
        "CallOnCompleteLog": "",
        "CallOnCompleteWait": False,
        "CallOnCompleteSSH": "",
        "CallOnCompleteTimeout": 0,
        "hoursForDaySync": list(range(24)),
        "hoursForMonthSync": [],
    }
    base.update(overrides)
    return base


def outcome(endpoint, ok, key, reason="Connection refused", instrument="a@site"):
    return {
        "endpoint": endpoint,
        "ok": ok,
        "reason": reason,
        "instrument": instrument,
        "key": key,
    }


def status(result, **overrides):
    base = {
        "instrument": "a@site",
        "result": result,
        "running": False,
        "finished": NOW.isoformat(),
        "heartbeat": NOW.isoformat(),
        "lastDataAt": NOW.isoformat(),
    }
    base.update(overrides)
    return base


# ------------------------------------------------------------ state machine


def testOneFailureDoesNotOpenADisturbance():
    state = alerts.loadState()
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    assert state["endpoints"]["hyy.invalid:2204"]["open"] is False


def testTwoFailuresInARowOpenADisturbance():
    state = alerts.loadState()
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    assert state["endpoints"]["hyy.invalid:2204"]["open"] is True
    assert state["endpoints"]["hyy.invalid:2204"]["openedAt"] == later(minutes=5).isoformat()


def testAnOutcomeIsCountedOnlyOnce():
    state = alerts.loadState()
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], later(minutes=1))
    assert state["endpoints"]["hyy.invalid:2204"]["consecutiveFailures"] == 1


def testTwoSuccessesCloseADisturbanceWithDuration():
    state = alerts.loadState()
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    resolves = alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", True, "3")], later(hours=14))
    resolves += alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", True, "4")], later(hours=14, minutes=1))
    assert state["endpoints"]["hyy.invalid:2204"]["open"] is False
    assert len(resolves) == 1
    # opened 5 min after NOW, resolved 14 h after NOW -> 13 h floored
    assert "13 h" in resolves[0][1]


def testPartialCountsAsFailureAndRemoteDirMissingAsSuccess():
    state = alerts.loadState()
    alerts.applyOutcomes(
        state, [outcome("hyy.invalid:2204", False, "1", reason="rsync exit code 30")], NOW
    )
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", True, "2", reason="ok")], NOW)
    assert state["endpoints"]["hyy.invalid:2204"]["consecutiveFailures"] == 0


def testLockedIsNeverADisturbance():
    state = alerts.loadState()
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", True, "1", reason="locked")], NOW)
    assert state["endpoints"]["hyy.invalid:2204"]["consecutiveFailures"] == 0


# ----------------------------------------------------------------- messages


def testMessagesAreOnlyLoggedInDryRun(sandbox, capsys, posts):
    state = alerts.loadState()
    state["dryRun"] = True
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    alerts.sendDueMessages(state, {"a@site": config()}, later(minutes=5))
    assert posts == []
    assert "[alerts dry-run] would send to testchannel" in capsys.readouterr().out
    assert state["endpoints"]["hyy.invalid:2204"]["lastMessageAt"]


def testArmedAlertsPostToMattermost(sandbox, monkeypatch, posts, capsys):
    monkeypatch.setattr(
        syncdata, "CONFIG", {"alertsDryRun": False, "mattermostWebhookUrl": "https://x.invalid/hook"}
    )
    state = alerts.loadState()
    state["dryRun"] = False
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    alerts.sendDueMessages(state, {"a@site": config()}, later(minutes=5))
    assert len(posts) == 1
    assert posts[0]["channel"] == "testchannel"
    assert "unreachable for" in posts[0]["text"]
    assert "instruments affected" in posts[0]["text"]
    assert posts[0]["username"] == "syncdata"


def testReminderOnlyEvery24Hours(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    alerts.sendDueMessages(state, {"a@site": config()}, later(minutes=5))
    assert "would send" in capsys.readouterr().out
    alerts.sendDueMessages(state, {"a@site": config()}, later(hours=1))
    assert "would send" not in capsys.readouterr().out
    alerts.sendDueMessages(state, {"a@site": config()}, later(hours=25))
    assert "would send" in capsys.readouterr().out








def testMessageWithoutChannelIsLoggedOnly(sandbox, capsys, posts):
    state = alerts.loadState()
    state["dryRun"] = False
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    alerts.sendDueMessages(state, {"a@site": config(channel="")}, later(minutes=5))
    assert posts == []
    assert "<no channel>" in capsys.readouterr().out


def testEndpointsOfOneHostAreGroupedInOneMessage(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    for i in range(2):
        alerts.applyOutcomes(
            state,
            [outcome("hyy.invalid:2204", False, "%ia" % i), outcome("hyy.invalid:2205", False, "%ib" % i)],
            later(minutes=5 * i),
        )
    alerts.sendDueMessages(
        state,
        {
            "visss3_leader_data@hyy": config(sshOptions="-p 2204"),
            "visss3_sonic_data@hyy": config(sshOptions="-p 2205"),
        },
        later(minutes=10),
    )
    out = capsys.readouterr().out
    assert "hyy :2204/:2205" in out


# ------------------------------------------------------------- no data / hang


def dataRun(result, minutes, **overrides):
    """The status of one finished run at NOW + minutes."""
    when = later(minutes=minutes).isoformat()
    return {"a@site": status(result, finished=when, heartbeat=when, **overrides)}


def testNoDataOpensAfterTwoRunsLikeALostConnection(sandbox, posts):
    state = armedState()
    configs = {"a@site": config()}
    alerts.checkData(state, configs, dataRun("ok", 0, lastDataAt=NOW.isoformat()), later(minutes=1))
    alerts.checkData(state, configs, dataRun("no_new_data", 60, lastDataAt=NOW.isoformat()), later(minutes=61))
    assert posts == []  # one run without data is not yet a problem
    alerts.checkData(state, configs, dataRun("no_new_data", 120, lastDataAt=NOW.isoformat()), later(minutes=121))
    assert len(posts) == 1
    assert posts[0]["text"].startswith("ERROR: a@site without new data for 2 h")
    assert posts[0]["channel"] == "testchannel"


def testNoDataRunsAreCountedOnce(sandbox, posts):
    state = armedState()
    configs = {"a@site": config()}
    statuses = dataRun("no_new_data", 60)
    for minute in (61, 62, 63, 64):  # the same run, evaluated again and again
        alerts.checkData(state, configs, statuses, later(minutes=minute))
    assert posts == []
    assert state["noData"]["a@site"]["consecutiveFailures"] == 1


def testNoDataRemindsAtTheIntervalAndResolvesAfterTwoRunsWithData(sandbox, posts):
    state = armedState()
    configs = {"a@site": config()}
    for minute in (60, 120):
        alerts.checkData(state, configs, dataRun("no_new_data", minute), later(minutes=minute))
    assert len(posts) == 1
    alerts.checkData(state, configs, dataRun("no_new_data", 180), later(minutes=180))
    assert len(posts) == 1  # not again before the reminder interval
    alerts.checkData(state, configs, dataRun("no_new_data", 24 * 60 + 200), later(minutes=24 * 60 + 200))
    assert len(posts) == 2

    alerts.checkData(state, configs, dataRun("ok", 1700), later(minutes=1701))
    assert len(posts) == 2  # one run with data is not yet enough
    alerts.checkData(state, configs, dataRun("ok", 1760), later(minutes=1761))
    assert len(posts) == 3
    assert posts[2]["text"].startswith("RESOLVED: a@site new data again")
    assert state["noData"]["a@site"]["open"] is False


def testOnlyRunsWithAVerdictCountForTheDataAlarm(sandbox, posts):
    state = armedState()
    configs = {"a@site": config()}
    alerts.checkData(state, configs, dataRun("no_new_data", 60), later(minutes=61))
    # a lost connection, a lock or a cancel say nothing about the data
    for minute, result in ((120, "connection"), (180, "locked"), (240, "cancelled")):
        alerts.checkData(state, configs, dataRun(result, minute), later(minutes=minute + 1))
    assert state["noData"]["a@site"]["consecutiveFailures"] == 1
    assert posts == []
    alerts.checkData(state, configs, dataRun("no_new_data", 300), later(minutes=301))
    assert len(posts) == 1


def testNoDataAlarmSparesARunningSync(sandbox, posts):
    state = armedState()
    configs = {"a@site": config()}
    running = {
        "a@site": status("running", running=True, heartbeat=later(minutes=130).isoformat())
    }
    alerts.checkData(state, configs, running, later(minutes=130))
    assert state["noData"].get("a@site", {}).get("consecutiveFailures", 0) == 0
    assert posts == []


def testNoDataAlarmAlsoForInstrumentsThatNeverHadData(sandbox, posts):
    state = armedState()
    configs = {"a@site": config()}
    for minute in (60, 120):
        alerts.checkData(state, configs, dataRun("no_new_data", minute, lastDataAt=None), later(minutes=minute))
    assert len(posts) == 1 and "last data -" in posts[0]["text"]


def testNoDataCountsForThePileUp(sandbox):
    statuses = {"i%i@site" % i: status("no_new_data") for i in range(5)}
    assert len(alerts.bulkProblems(statuses)) == 1


# ------------------------------------------------------------ realtime age

def realLater(hours=0):
    """Real current time plus hours (realtime tests compare real mtimes)."""
    return syncstate.utcNow() + datetime.timedelta(hours=hours)


def freshQuicklook(sandbox, ageHours=0):
    """Create a fetched realtime file with a controllable age."""
    dir_ = sandbox / "quicklooks"
    dir_.mkdir(exist_ok=True)
    target = dir_ / "latest.jpg"
    target.write_text("jpg")
    stamp = time.time() - ageHours * 3600
    os.utime(target, (stamp, stamp))
    return dir_


def realtimeConfig(sandbox, **overrides):
    return config(
        realtimePath=str(sandbox / "quicklooks"),
        realtimeFiles=["/remote/latest.jpg", "/remote/status.txt"],
        **overrides,
    )


def testRealtimeAlarmWhenQuicklooksAreStale(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    freshQuicklook(sandbox, ageHours=3)
    configs = {"a@site": realtimeConfig(sandbox)}
    statuses = {"a@site": status("ok")}
    alerts.checkRealtimeAge(state, configs, statuses, realLater())
    assert "without new realtime files" in capsys.readouterr().out
    assert state["realtime"]["a@site"]["open"] is True


def testRealtimeIsQuietWhenQuicklooksAreFresh(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    freshQuicklook(sandbox, ageHours=0.5)
    configs = {"a@site": realtimeConfig(sandbox)}
    statuses = {"a@site": status("ok")}
    alerts.checkRealtimeAge(state, configs, statuses, realLater())
    assert "would send" not in capsys.readouterr().out
    assert state["realtime"]["a@site"]["open"] is False


def testRealtimeResolveWhenQuicklooksReturn(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    configs = {"a@site": realtimeConfig(sandbox)}
    statuses = {"a@site": status("ok")}
    freshQuicklook(sandbox, ageHours=3)
    alerts.checkRealtimeAge(state, configs, statuses, realLater())
    capsys.readouterr()
    freshQuicklook(sandbox, ageHours=0.1)  # new fetch updates the mtime
    alerts.checkRealtimeAge(state, configs, statuses, realLater(hours=0.1))
    assert "new realtime files again" in capsys.readouterr().out
    assert state["realtime"]["a@site"]["open"] is False


def testRealtimeAlarmSparesARunningFetch(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    freshQuicklook(sandbox, ageHours=5)
    configs = {"a@site": realtimeConfig(sandbox)}
    statuses = {
        "a@site": status(
            "running",
            running=True,
            heartbeat=realLater().isoformat(),
            start=realLater().isoformat(),
        )
    }
    alerts.checkRealtimeAge(state, configs, statuses, realLater())
    assert "would send" not in capsys.readouterr().out


def testRealtimeAlarmIgnoresMissingFiles(sandbox, capsys):
    # nothing fetched yet: nothing to compare against
    state = alerts.loadState()
    state["dryRun"] = True
    configs = {"a@site": realtimeConfig(sandbox)}
    statuses = {"a@site": status("ok")}
    alerts.checkRealtimeAge(state, configs, statuses, realLater())
    assert "would send" not in capsys.readouterr().out


def testRealtimeMaxAgeIsConfigurable(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    freshQuicklook(sandbox, ageHours=1)
    configs = {"a@site": realtimeConfig(sandbox, realtimeMaxAge=1800)}  # 30 min
    alerts.checkRealtimeAge(state, configs, {"a@site": status("ok")}, realLater())
    assert "without new realtime files" in capsys.readouterr().out


def testRealtimeAlarmIsOnlyLoggedInDryRun(sandbox, capsys, posts):
    state = alerts.loadState()
    state["dryRun"] = True
    freshQuicklook(sandbox, ageHours=3)
    alerts.checkRealtimeAge(
        state, {"a@site": realtimeConfig(sandbox)}, {"a@site": status("ok")}, realLater()
    )
    assert posts == []
    assert "[alerts dry-run]" in capsys.readouterr().out


def testHangingRunAlarm(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    configs = {"a@site": config()}
    statuses = {
        "a@site": status(
            "running",
            running=True,
            heartbeat=later(hours=3).isoformat(),
            start=NOW.isoformat(),
        )
    }
    alerts.checkHanging(state, configs, statuses, later(hours=3))
    assert "possibly hanging" in capsys.readouterr().out


def testNormalRunDoesNotHang(sandbox, capsys):
    state = alerts.loadState()
    state["dryRun"] = True
    configs = {"a@site": config()}
    statuses = {
        "a@site": status(
            "running",
            running=True,
            heartbeat=later(minutes=30).isoformat(),
            start=NOW.isoformat(),
        )
    }
    alerts.checkHanging(state, configs, statuses, later(minutes=30))
    assert "would send" not in capsys.readouterr().out


# ------------------------------------------------------------------- evaluate


def writeStatusFile(name, fields):
    syncstate.writeStatus(name, fields)


def testEvaluateReadsStatusesAndStates(dryRun):
    writeStatusFile(
        "a@site",
        status("connection", error="Connection refused", instrument="a@site"),
    )
    (dryRun / "instruments").mkdir(exist_ok=True)
    import json

    (dryRun / "instruments" / "a@site.json").write_text(json.dumps(config()))
    state = alerts.evaluate({"a@site": config()}, now=NOW)
    assert state["counted"]["a@site"]
    # a single failed outcome does not open the disturbance yet
    assert state["endpoints"]["hyy.invalid:2204"]["open"] is False


def testEvaluateOpensAfterSecondFailure(dryRun):
    import json

    (dryRun / "instruments").mkdir(exist_ok=True)
    (dryRun / "instruments" / "a@site.json").write_text(json.dumps(config()))
    writeStatusFile(
        "a@site",
        status("connection", error="Connection refused", instrument="a@site"),
    )
    alerts.evaluate({"a@site": config()}, now=NOW)
    second = NOW + datetime.timedelta(hours=1)
    writeStatusFile(
        "a@site",
        status(
            "connection",
            error="Connection refused",
            instrument="a@site",
            finished=second.isoformat(),
            heartbeat=second.isoformat(),
        ),
    )
    state = alerts.evaluate({"a@site": config()}, now=second)
    assert state["endpoints"]["hyy.invalid:2204"]["open"] is True


# --------------------------------------------------------------------- replay


def testParseHistoryLogsDetectsFailuresByMissingOk(sandbox):
    logsDir = sandbox / "logs"
    logsDir.mkdir()
    (logsDir / "syncdata_2026-11-05.log").write_text(
        "[2026-11-05 10:00:00 UTC] connecting to ssh -o ConnectTimeout=45 user@hyy.invalid -p 2204 exit, lockfile /x/syncdata.a.lock\n"
        "[2026-11-05 10:00:02 UTC] connection o.k.\n"
        "[2026-11-05 11:00:00 UTC] connecting to ssh -o ConnectTimeout=45 user@hyy.invalid -p 2204 exit, lockfile /x/syncdata.a.lock\n"
        "[2026-11-05 11:00:31 UTC] connecting to ssh -o ConnectTimeout=45 user@hyy.invalid -p 2205 exit, lockfile /x/syncdata.b.lock\n"
        "[2026-11-05 11:00:33 UTC] connection failed: Connection refused\n"
    )
    events = alerts.parseHistoryLogs(str(logsDir))
    assert len(events) == 3
    assert events[0]["ok"] is True
    assert events[1]["ok"] is False  # no "connection o.k." in between
    assert events[1]["port"] == 2204
    assert events[2]["ok"] is False
    assert events[2]["port"] == 2205
    assert "Connection refused" in events[2]["reason"]


def testReplayCountsMessages(sandbox, capsys):
    import json

    logsDir = sandbox / "logs"
    logsDir.mkdir()
    lines = []
    t = datetime.datetime(2026, 11, 1, 10, 0, 0)
    for i in range(3):  # 3 failed runs -> one disturbance opens after 2
        stamp = (t + datetime.timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S UTC")
        lines.append(
            "[%s] connecting to ssh -o ConnectTimeout=45 user@hyy.invalid -p 2204 exit, lockfile /x/syncdata.a.lock\n" % stamp
        )
    lines.append("[2026-11-05 10:00:00 UTC] connecting to ssh -o ConnectTimeout=45 user@hyy.invalid -p 2204 exit, lockfile /x/syncdata.a.lock\n")
    lines.append("[2026-11-05 10:00:02 UTC] connection o.k.\n")
    (logsDir / "syncdata_2026-11-01.log").write_text("".join(lines))
    (sandbox / "instruments").mkdir(exist_ok=True)
    (sandbox / "instruments" / "a@site.json").write_text(json.dumps(config()))
    sent = alerts.replay(str(logsDir))
    assert sent["open"] == 1
    assert sent["resolve"] == 0  # the single success does not close yet
    assert "3" in capsys.readouterr().out


# ---------------------------------------------------------------------- misc


def testParsePort():
    assert alerts.parsePort("-p 2204") == 2204
    assert alerts.parsePort("") == 22
    assert alerts.parsePort("-o BatchMode=yes -p 22") == 22


def testConfigEndpointsWithHostList():
    endpoints = alerts.configEndpoints(config(host=["a.invalid", "b.invalid"], sshOptions="-p 2204"))
    assert endpoints == ["a.invalid:2204", "b.invalid:2204"]


def testEndpointLabelPrefersTheSiteCode():
    assert alerts.endpointLabel("ftp.meteo.example:2204", {"a@hyy", "b@hyy"}) == "hyy"
    assert alerts.endpointLabel("ftp.meteo.example:2204", {"a@hyy", "b@nya"}) == "ftp"


def testSaveAndLoadStateRoundTrip():
    state = alerts.loadState()
    state["endpoints"]["hyy.invalid:2204"] = {"open": True}
    alerts.saveState(state)
    assert alerts.loadState()["endpoints"]["hyy.invalid:2204"]["open"] is True
    # alerts state is not an instrument status
    assert syncstate.allStatuses() == {}


# -------------------------------------------------------------------- overview


def writeOverviewFixtures(sandbox):
    """A status and its instrument config for the overview."""
    (sandbox / "instruments").mkdir(exist_ok=True)
    (sandbox / "instruments" / "a@site.json").write_text(
        json.dumps(config(instrument="a@site"))
    )
    syncstate.writeStatus(
        "a@site",
        {
            "instrument": "a@site",
            "result": "ok",
            "running": False,
            "finished": NOW.isoformat(),
            "heartbeat": NOW.isoformat(),
            "start": NOW.isoformat(),
            "source": "cron",
            "mode": "day",
            "bytes": 5000,
            "lastDataAt": NOW.isoformat(),
        },
    )


def _addDisturbance(sandbox):
    """An open disturbance, so the overview has something to report."""
    state = alerts.loadState()
    state["endpoints"]["hyy.invalid:2204"] = {
        "open": True,
        "consecutiveFailures": 2,
        "consecutiveSuccesses": 0,
        "openedAt": (NOW - datetime.timedelta(hours=14)).isoformat(),
        "lastFailureAt": NOW.isoformat(),
        "lastReason": "Connection refused",
        "lastMessageAt": None,
        "acknowledged": False,
    }
    alerts.saveState(state)


def testOverviewTextListsInstrumentsAndDisturbances(sandbox):
    writeOverviewFixtures(sandbox)
    state = alerts.loadState()
    state["endpoints"]["hyy.invalid:2204"] = {
        "open": True,
        "consecutiveFailures": 2,
        "consecutiveSuccesses": 0,
        "openedAt": (NOW - datetime.timedelta(hours=14)).isoformat(),
        "lastFailureAt": NOW.isoformat(),
        "lastReason": "Connection refused",
        "lastMessageAt": None,
        "acknowledged": False,
    }
    alerts.saveState(state)
    text, configs, problems = alerts.overviewText(now=NOW)
    assert problems is True
    assert "a@site" in text
    assert "instruments" in text
    assert "site :2204" in text  # the disturbance line
    assert "Affected: a@site" in text
    assert "Disturbance" in text
    assert configs["a@site"]["channel"] == "testchannel"


def testOverviewWithoutProblemsSendsNothing(sandbox, monkeypatch, posts, capsys):
    # decided behaviour: the overview only reports errors, not daily
    writeOverviewFixtures(sandbox)
    monkeypatch.setattr(
        syncdata,
        "CONFIG",
        {"alertsDryRun": False, "mattermostWebhookUrl": "https://x.invalid/hook"},
    )
    alerts.overview(now=NOW)
    assert posts == []
    assert "all ok, no message" in capsys.readouterr().out


def testStaleDataIsAProblem(sandbox):
    # no new data for more than a day counts as a problem
    writeOverviewFixtures(sandbox)
    old = NOW - datetime.timedelta(hours=30)
    syncstate.writeStatus(
        "a@site",
        {
            "instrument": "a@site",
            "result": "ok",
            "running": False,
            "finished": old.isoformat(),
            "heartbeat": old.isoformat(),
            "start": old.isoformat(),
            "source": "cron",
            "mode": "day",
            "lastDataAt": old.isoformat(),
        },
    )
    text, configs, problems = alerts.overviewText(now=NOW)
    assert problems is True
    assert "last data >24 h" in text
    assert "a@site" in text


def testOverviewDryRunOnlyLogs(sandbox, capsys, posts):
    writeOverviewFixtures(sandbox)
    _addDisturbance(sandbox)
    alerts.overview(now=NOW)
    assert posts == []
    assert "[overview dry-run]" in capsys.readouterr().out


def testOverviewPostsWhenArmed(sandbox, monkeypatch, posts, capsys):
    writeOverviewFixtures(sandbox)
    _addDisturbance(sandbox)
    monkeypatch.setattr(
        syncdata,
        "CONFIG",
        {"alertsDryRun": False, "mattermostWebhookUrl": "https://x.invalid/hook", "overviewChannel": "ops"},
    )
    alerts.overview(now=NOW)
    assert len(posts) == 1
    assert posts[0]["channel"] == "ops"
    assert "overview" in posts[0]["text"]
    assert posts[0]["username"] == "syncdata"


def testOverviewNeverGuessesAnInstrumentChannel(sandbox, capsys, posts):
    writeOverviewFixtures(sandbox)
    _addDisturbance(sandbox)
    alerts.overview(now=NOW)
    assert "[overview dry-run] would send to <no channel>" in capsys.readouterr().out


def testOverviewCountsAlertsOfTheLast24h(sandbox):
    writeOverviewFixtures(sandbox)
    syncstate.appendEvent("alert", "a@site", "test alert")
    text, configs, problems = alerts.overviewText(now=NOW)
    assert "Alarms last 24 h: 1" in text


# ---------------------------------------------------- cron silent and pile-up


def cronStatus(start, **overrides):
    return status("ok", source="cron", start=start.isoformat(), **overrides)


def armedState():
    state = alerts.loadState()
    state["dryRun"] = False
    return state


def testSilentCronOpensRemindsAndResolves(sandbox, posts):
    configs = {"a@site": config()}
    statuses = {"a@site": cronStatus(NOW)}
    state = armedState()

    alerts.checkCron(state, configs, statuses, later(hours=1))  # cron is fine
    assert posts == []

    alerts.checkCron(state, configs, statuses, later(hours=3))  # silent for 3 h
    assert len(posts) == 1
    assert "no cron run for 3 h" in posts[0]["text"]
    assert posts[0]["channel"] == "testchannel"

    alerts.checkCron(state, configs, statuses, later(hours=4))  # no repeat yet
    assert len(posts) == 1
    alerts.checkCron(state, configs, statuses, later(hours=28))  # 24 h reminder
    assert len(posts) == 2

    fresh = {"a@site": cronStatus(later(hours=29))}
    alerts.checkCron(state, configs, fresh, later(hours=29, minutes=5))
    assert len(posts) == 3
    assert "cron runs again" in posts[2]["text"]
    assert state["cron"]["open"] is False




def testNoCronStatusMeansNoCronAlarm(sandbox, posts):
    # hand-started setups never have a cron status: nothing to compare with
    state = armedState()
    alerts.checkCron(
        state, {"a@site": config()}, {"a@site": status("ok", source="hand")}, later(hours=9)
    )
    assert posts == []


def testCronMaxAgeFromTheConfig(sandbox, posts, monkeypatch):
    monkeypatch.setitem(syncdata.CONFIG, "cronMaxAge", 600)
    state = armedState()
    alerts.checkCron(
        state, {"a@site": config()}, {"a@site": cronStatus(NOW)}, later(minutes=11)
    )
    assert len(posts) == 1


def failingStatuses(count, result="rsync_failed"):
    return {"i%i@site" % i: status(result) for i in range(count)}


def testPileUpOfFailuresSendsOneSummary(sandbox, posts):
    configs = {name: config() for name in failingStatuses(6)}
    state = armedState()
    alerts.checkBulk(state, configs, failingStatuses(4), NOW)  # below 5
    assert posts == []

    alerts.checkBulk(state, configs, failingStatuses(6), later(minutes=10))
    assert len(posts) == 1
    assert "6 instruments failing at once" in posts[0]["text"]
    alerts.checkBulk(state, configs, failingStatuses(7), later(minutes=20))
    assert len(posts) == 1  # one message per pile-up, not per run

    alerts.checkBulk(state, configs, failingStatuses(1), later(hours=1))
    assert len(posts) == 2
    assert "failures are down to 1 instruments" in posts[1]["text"]


def testPileUpThresholdAndSwitchOff(sandbox, posts, monkeypatch):
    state = armedState()
    monkeypatch.setitem(syncdata.CONFIG, "alertsBulkThreshold", 2)
    assert len(alerts.bulkProblems(failingStatuses(2))) == 1
    monkeypatch.setitem(syncdata.CONFIG, "alertsBulkThreshold", 0)
    assert alerts.bulkProblems(failingStatuses(20)) == []


def testRunningInstrumentsDoNotCountForThePileUp(sandbox):
    statuses = failingStatuses(6)
    statuses["i0@site"]["running"] = True
    statuses["i0@site"]["heartbeat"] = syncstate.utcNow().isoformat()
    (channel, text, names), = alerts.bulkProblems(statuses)
    assert "i0@site" not in names and len(names) == 5


# ------------------------------------------------------------ reminder interval


def openedEndpoint(posts):
    state = armedState()
    configs = {"a@site": config()}
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    alerts.sendDueMessages(state, configs, later(minutes=5))
    return state, configs


def testRemindersComeEvery24HoursByDefault(sandbox, posts):
    state, configs = openedEndpoint(posts)
    assert len(posts) == 1  # the opening message
    alerts.sendDueMessages(state, configs, later(hours=23))
    assert len(posts) == 1
    alerts.sendDueMessages(state, configs, later(hours=25))
    assert len(posts) == 2


def testReminderIntervalIsConfigurable(sandbox, posts, monkeypatch):
    monkeypatch.setitem(syncdata.CONFIG, "alertsReminderHours", 48)
    state, configs = openedEndpoint(posts)
    alerts.sendDueMessages(state, configs, later(hours=25))
    assert len(posts) == 1
    alerts.sendDueMessages(state, configs, later(hours=49))
    assert len(posts) == 2


def testZeroHoursMeansOpenAndResolveOnly(sandbox, posts, monkeypatch):
    monkeypatch.setitem(syncdata.CONFIG, "alertsReminderHours", 0)
    state, configs = openedEndpoint(posts)
    alerts.sendDueMessages(state, configs, later(hours=100))
    assert len(posts) == 1  # no reminder, ever
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", True, "3")], later(hours=101))
    alerts.applyOutcomes(
        state, [outcome("hyy.invalid:2204", True, "4")], later(hours=101, minutes=1),
        configs=configs,
    )
    assert any("reachable again" in post["text"] for post in posts)


def testOtherAlarmsHonourTheReminderInterval(sandbox, posts, monkeypatch):
    monkeypatch.setitem(syncdata.CONFIG, "alertsReminderHours", 0)
    configs = {"a@site": config()}
    statuses = {"a@site": cronStatus(NOW)}
    state = armedState()
    alerts.checkCron(state, configs, statuses, later(hours=3))
    alerts.checkCron(state, configs, statuses, later(hours=60))
    assert len(posts) == 1  # the alarm itself, no reminders


# ---------------------------------------------------------- post-processing


def postStatus(result, **overrides):
    return {"result": result, "running": False, "exitCode": 1, "error": "exit code 1: boom\nmore", **overrides}


def testPostFailureAlertsOpensRemindsAndResolves(sandbox, posts):
    configs = {"a@site": config()}
    state = armedState()
    alerts.checkPost(state, configs, {"a@site": postStatus("ok")}, NOW)
    assert posts == []  # fine: nothing to say

    alerts.checkPost(state, configs, {"a@site": postStatus("failed")}, later(minutes=5))
    assert len(posts) == 1
    assert "a@site post-processing failed (failed: exit code 1: boom)" in posts[0]["text"]
    assert posts[0]["channel"] == "testchannel"

    alerts.checkPost(state, configs, {"a@site": postStatus("failed")}, later(hours=2))
    assert len(posts) == 1  # not again before the reminder interval
    alerts.checkPost(state, configs, {"a@site": postStatus("timeout", error="no result after 5 s")}, later(hours=26))
    assert len(posts) == 2 and "timeout: no result" in posts[1]["text"]

    # a running script changes nothing; the next ok run resolves
    alerts.checkPost(state, configs, {"a@site": postStatus("running", running=True)}, later(hours=27))
    assert len(posts) == 2
    alerts.checkPost(state, configs, {"a@site": postStatus("ok")}, later(hours=28))
    assert len(posts) == 3 and "works again" in posts[2]["text"]


def testPostAlertIgnoresInstrumentsWithoutAJson(sandbox, posts):
    alerts.checkPost(armedState(), {}, {"gone@site": postStatus("failed")}, NOW)
    assert posts == []


# ------------------------------------------------------------------- the lock


def testEvaluationsAreSerialisedByALock(sandbox, monkeypatch, capsys):
    from filelock import FileLock

    monkeypatch.setattr(alerts, "LOCK_TIMEOUT", 0.2)
    holder = FileLock("%s/syncdata.alerts.lock" % syncdata.LOCK_DIR)
    with holder:  # another evaluation is running
        assert alerts.evaluate({}) is None
    assert "another evaluation is running" in capsys.readouterr().out
    assert not os.path.exists(alerts.statePath())  # nothing was written
    # free again: evaluates and writes the state
    assert alerts.evaluate({}) is not None
    assert os.path.exists(alerts.statePath())


def testSecondEvaluationWaitsForTheFirst(sandbox, monkeypatch):
    import threading

    order = []
    real = alerts._evaluate

    def slow(configs=None, now=None):
        order.append("start")
        time.sleep(0.5)
        order.append("end")
        return real(configs, now)

    monkeypatch.setattr(alerts, "_evaluate", slow)
    threads = [threading.Thread(target=alerts.evaluate, args=({},)) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert order == ["start", "end", "start", "end"]  # never interleaved


# ------------------------------------------------- ERROR / RESOLVED, hang limit


def testMessagesStartWithErrorOrResolved(sandbox, posts):
    state = armedState()
    configs = {"a@site": config()}
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    alerts.sendDueMessages(state, configs, later(minutes=5))
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", True, "3")], later(hours=1), configs)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", True, "4")], later(hours=2), configs)
    texts = [post["text"] for post in posts]
    assert texts[0].startswith("ERROR: ") and "unreachable" in texts[0]
    assert texts[-1].startswith("RESOLVED: ") and "reachable again" in texts[-1]


def testEveryAlarmKindGetsItsPrefix(sandbox, posts):
    state = armedState()
    configs = {"a@site": config()}
    alerts.checkCron(state, configs, {"a@site": cronStatus(NOW)}, later(hours=3))
    alerts.checkCron(state, configs, {"a@site": cronStatus(later(hours=4))}, later(hours=4, minutes=1))
    alerts.checkPost(state, configs, {"a@site": postStatus("failed")}, later(hours=5))
    alerts.checkPost(state, configs, {"a@site": postStatus("ok")}, later(hours=6))
    assert [post["text"].split(":")[0] for post in posts] == ["ERROR", "RESOLVED", "ERROR", "RESOLVED"]


def testHangLimitIsConfigurable(sandbox, capsys, monkeypatch):
    def hanging(hours):
        state = alerts.loadState()
        state["dryRun"] = True
        statuses = {
            "a@site": status(
                "running",
                running=True,
                heartbeat=later(hours=hours).isoformat(),
                start=NOW.isoformat(),
            )
        }
        alerts.checkHanging(state, {"a@site": config()}, statuses, later(hours=hours))
        return "possibly hanging" in capsys.readouterr().out

    assert hanging(3) and not hanging(1)  # the default is 2 h
    monkeypatch.setitem(syncdata.CONFIG, "hangMaxHours", 6)
    assert not hanging(3) and hanging(7)
    # an instrument can override it again
    state = alerts.loadState()
    state["dryRun"] = True
    statuses = {"a@site": status("running", running=True, heartbeat=later(hours=3).isoformat(), start=NOW.isoformat())}
    alerts.checkHanging(state, {"a@site": config(hangMaxHours=1)}, statuses, later(hours=3))
    assert "possibly hanging" in capsys.readouterr().out


# --------------------------------------------------------------------- resend


def testResendAnnouncesEveryOpenProblemAgain(sandbox, posts, monkeypatch):
    monkeypatch.setitem(syncdata.CONFIG, "alertsDryRun", False)
    configs = {"a@site": config()}
    state = armedState()
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    alerts.sendDueMessages(state, configs, later(minutes=5))
    alerts.checkPost(state, configs, {"a@site": postStatus("failed")}, later(minutes=6))
    alerts.saveState(state)
    assert len(posts) == 2  # announced once each
    alerts.sendDueMessages(state, configs, later(minutes=7))
    assert len(posts) == 2  # not again before the reminder interval

    assert alerts.resetMessages(state) == 2  # the open problems that were announced
    alerts.sendDueMessages(state, configs, later(minutes=8))
    alerts.checkPost(state, configs, {"a@site": postStatus("failed")}, later(minutes=8))
    assert len(posts) == 4
    assert all(post["text"].startswith("ERROR: ") for post in posts)


def testResendOptionOfTheCommand(sandbox, posts, monkeypatch, instrument=None):
    monkeypatch.setitem(syncdata.CONFIG, "alertsDryRun", False)
    state = alerts.loadState()
    state["endpoints"]["hyy.invalid:2204"] = {
        "open": True, "consecutiveFailures": 2, "consecutiveSuccesses": 0,
        "openedAt": NOW.isoformat(), "lastFailureAt": NOW.isoformat(),
        "lastReason": "Connection refused", "lastMessageAt": NOW.isoformat(),
    }
    alerts.saveState(state)
    (sandbox / "instruments").mkdir(exist_ok=True)
    cfg = config()
    cfg.pop("instrument")
    (sandbox / "instruments" / "a@site.json").write_text(json.dumps(cfg))
    monkeypatch.setattr("sys.argv", ["syncdata-alerts", "--resend"])
    alerts.main()
    assert any("unreachable" in post["text"] for post in posts)


def testResendAllReturnsTheCountAndSkipsWhenLocked(sandbox, monkeypatch):
    from filelock import FileLock

    state = alerts.loadState()
    state["endpoints"]["h:22"] = {
        "open": True, "consecutiveFailures": 2, "consecutiveSuccesses": 0,
        "openedAt": NOW.isoformat(), "lastFailureAt": NOW.isoformat(),
        "lastReason": "x", "lastMessageAt": NOW.isoformat(),
    }
    state["cron"] = {"open": True, "openedAt": NOW.isoformat(), "lastMessageAt": NOW.isoformat()}
    state["noData"]["x@site"] = {"open": False, "lastMessageAt": None}
    alerts.saveState(state)
    assert alerts.resendAll() == 2  # only the open ones
    monkeypatch.setattr(alerts, "LOCK_TIMEOUT", 0.2)
    with FileLock("%s/syncdata.alerts.lock" % syncdata.LOCK_DIR):
        assert alerts.resendAll() is None


# ------------------------------------------------------ channels stay apart


def siteConfigs(**sites):
    """{name: config} where sites maps a channel to its instrument names."""
    return {
        name: config(channel=channel)
        for channel, names in sites.items()
        for name in names
    }


def testPileUpIsCountedAndSentPerChannel(sandbox, posts, monkeypatch):
    monkeypatch.setitem(syncdata.CONFIG, "alertsBulkThreshold", 3)
    configs = siteConfigs(visss1=["a1@eri", "a2@eri", "a3@eri"], visss3=["b1@hyy", "b2@hyy"])
    statuses = {name: status("rsync_failed") for name in configs}
    state = armedState()
    alerts.checkBulk(state, configs, statuses, NOW)
    # five failing in total, but only the visss1 channel reaches the threshold
    assert [post["channel"] for post in posts] == ["visss1"]
    assert "3 instruments failing" in posts[0]["text"]
    assert "b1@hyy" not in posts[0]["text"] and "b2@hyy" not in posts[0]["text"]

    # visss3 fails further: its own pile-up, in its own channel
    configs.update(siteConfigs(visss3=["b3@hyy"]))
    statuses = {name: status("rsync_failed") for name in configs}
    alerts.checkBulk(state, configs, statuses, later(minutes=5))
    assert sorted(post["channel"] for post in posts) == ["visss1", "visss3"]
    visss3 = [post for post in posts if post["channel"] == "visss3"][0]
    assert "3 instruments failing" in visss3["text"] and "a1@eri" not in visss3["text"]

    # visss1 recovers: only its channel hears about it
    statuses = {name: status("ok") if name.endswith("@eri") else status("rsync_failed") for name in configs}
    alerts.checkBulk(state, configs, statuses, later(minutes=10))
    assert posts[-1]["channel"] == "visss1" and posts[-1]["text"].startswith("RESOLVED: ")


def testPileUpGuiLinesNameTheChannel(sandbox, monkeypatch):
    import statusview

    monkeypatch.setitem(syncdata.CONFIG, "alertsBulkThreshold", 2)
    configs = siteConfigs(visss1=["a1@eri", "a2@eri"])
    statuses = {name: status("rsync_failed") for name in configs}
    for name, st in statuses.items():
        syncstate.writeStatus(name, dict(st, start=NOW.isoformat()))
    view = statusview.build(configs=configs)
    assert any(line.startswith("pile-up (visss1): 2 instruments failing") for line in view["disturbances"])


def testEndpointMessagesGoPerChannelNamingOnlyItsInstruments(sandbox, posts):
    # two channels share a host:port (an unusual setup)
    configs = siteConfigs(visss1=["a1@site"], visss3=["b1@site"])
    state = armedState()
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "1")], NOW)
    alerts.applyOutcomes(state, [outcome("hyy.invalid:2204", False, "2")], later(minutes=5))
    alerts.sendDueMessages(state, configs, later(minutes=5))
    byChannel = {post["channel"]: post["text"] for post in posts}
    assert set(byChannel) == {"visss1", "visss3"}
    assert "a1@site" in byChannel["visss1"] and "b1@site" not in byChannel["visss1"]
    assert "b1@site" in byChannel["visss3"] and "a1@site" not in byChannel["visss3"]


def testOtherAlarmsStayInTheChannelOfTheirInstrument(sandbox, posts):
    configs = siteConfigs(visss1=["a1@eri"], visss3=["b1@hyy"])
    state = armedState()
    for name in configs:
        for minute in (60, 120):
            alerts.checkData(state, {name: configs[name]}, dataRun2(name, "no_new_data", minute), later(minutes=minute))
    assert sorted(post["channel"] for post in posts) == ["visss1", "visss3"]
    for post in posts:
        assert ("a1@eri" in post["text"]) == (post["channel"] == "visss1")


def dataRun2(name, result, minutes):
    when = later(minutes=minutes).isoformat()
    return {name: status(result, finished=when, heartbeat=when)}


def testDeadCronGoesToTheOverviewChannelOrToEveryInstrumentChannel(sandbox, posts, monkeypatch):
    configs = siteConfigs(visss1=["a1@eri"], visss3=["b1@hyy"])
    statuses = {"a1@eri": cronStatus(NOW)}
    state = armedState()
    alerts.checkCron(state, configs, statuses, later(hours=3))
    assert sorted(post["channel"] for post in posts) == ["visss1", "visss3"]  # no overview channel

    posts.clear()
    monkeypatch.setitem(syncdata.CONFIG, "overviewChannel", "ops")
    state = armedState()
    alerts.checkCron(state, configs, statuses, later(hours=3))
    assert [post["channel"] for post in posts] == ["ops"]


def testOverviewWithoutAChannelIsOnlyLogged(sandbox, posts, capsys, monkeypatch):
    monkeypatch.setitem(syncdata.CONFIG, "alertsDryRun", False)
    old = (syncstate.utcNow() - datetime.timedelta(hours=30)).isoformat()
    syncstate.writeStatus("a1@eri", {"result": "ok", "running": False, "lastDataAt": old,
                                     "finished": old, "heartbeat": old, "start": old})
    (sandbox / "instruments").mkdir(exist_ok=True)
    cfg = config(channel="visss1")
    cfg.pop("instrument")
    (sandbox / "instruments" / "a1@eri.json").write_text(json.dumps(cfg))
    alerts.overview()
    assert posts == []  # not guessed from the instrument channels
    assert "no channel configured" in capsys.readouterr().out


def testAlertsRunKeepsTheStatusPageFresh(sandbox, monkeypatch):
    target = sandbox / "status.html"
    monkeypatch.setitem(syncdata.CONFIG, "statusHtml", str(target))
    monkeypatch.setattr("sys.argv", ["syncdata-alerts"])
    alerts.main()
    assert target.exists() and "syncdata" in target.read_text(encoding="utf-8")
