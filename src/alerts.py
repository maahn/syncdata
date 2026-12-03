#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Endpoint alerts for syncdata.

One disturbance per endpoint (host and port) instead of one message per
instrument and run:

- opens after 2 failed runs in a row, closes after 2 successful ones
- reminds every 24 h while open, with the duration in the message
- a busy lock means "already running" and is never a disturbance
- 48 h without new data is an alarm of its own (all instruments)
- a run hanging much longer than usual is an alarm of its own
  (the longest observed run was 61 min)

The state lives in state/alerts.json so cron runs survive. Until
"alertsDryRun": false is set in config.json, messages that would be sent are
only printed into the history log.

Evaluate after sync runs, or from its own cron entry (for example every
30 minutes, so the time-based alarms also run when nothing syncs):

    0,30 * * * * /usr/bin/python3 /home/drops/syncdata/alerts.py

Replay recorded history logs to see how many messages the new logic would
have sent, before arming it:

    python3 alerts.py --replay logs/
"""

import argparse
import datetime
import glob
import json
import os
import re

from filelock import FileLock, Timeout

import syncdata
import syncstate

FAILURES_TO_OPEN = 2  # failed runs in a row before a disturbance opens
SUCCESSES_TO_CLOSE = 2  # successful runs in a row before it closes
REMINDER_HOURS = 24  # remind every 24 h while a disturbance is open
HANG_HOURS = 2  # a run hanging this long is unusual (hangMaxHours overrides)
REALTIME_AGE = 2 * 3600  # s; realtime files older than this are unusual
CRON_SILENT = 2 * 3600  # s; no cron run for this long means cron is dead
BULK_FAILING = 5  # instruments failing at once that count as a pile-up

# results that count as a failed attempt for the endpoint
FAILURE_RESULTS = ("connection", "rsync_failed", "partial")
# results that say the endpoint was reachable
SUCCESS_RESULTS = ("ok", "no_new_data")  # the endpoint answered


def statePath():
    return syncstate.statePath("alerts")


def loadState():
    try:
        with open(statePath()) as f:
            state = json.load(f)
    except Exception:
        state = {}
    state.setdefault("endpoints", {})
    state.setdefault("noData", {})
    state.setdefault("realtime", {})
    state.setdefault("hanging", {})
    state.setdefault("counted", {})
    state.setdefault("cron", {})
    state.setdefault("post", {})
    state.setdefault("bulk", {})
    return state


def saveState(state):
    syncstate.writeJson(statePath(), state)


def parsePort(sshOptions):
    """The port of an endpoint from the sshOptions, 22 by default."""
    match = re.search(r"-p\s+(\d+)", sshOptions or "")
    return int(match.group(1)) if match else 22


def configEndpoints(config):
    """The endpoints (host and port) of one instrument configuration."""
    hosts = config["host"] if type(config["host"]) is list else [config["host"]]
    return ["%s:%i" % (host, parsePort(config.get("sshOptions", ""))) for host in hosts]


def endpointLabel(key, instruments):
    """A short label: the site code of the instruments when they share one."""
    host = key.rsplit(":", 1)[0]
    sites = set()
    for instrument in instruments:
        if "@" in instrument:
            sites.add(instrument.rsplit("@", 1)[1])
    if len(sites) == 1:
        return sites.pop()
    return host.split(".")[0]


def instrumentsOnEndpoints(configs, endpoints):
    """The instruments whose configuration uses one of the endpoints."""
    result = set()
    for instrument, config in sorted(configs.items()):
        try:
            if set(configEndpoints(config)) & set(endpoints):
                result.add(instrument)
        except KeyError:
            continue
    return result


def instrumentsByChannel(configs, endpoints):
    """{channel: instruments} for the instruments on the endpoints, so that
    a message only names the instruments of the channel it goes to."""
    groups = {}
    for instrument in instrumentsOnEndpoints(configs, endpoints):
        channel = configs[instrument].get("channel", "")
        groups.setdefault(channel, set()).add(instrument)
    return groups


def channelsOf(configs, endpoints):
    """The Mattermost channels to inform about one of the endpoints."""
    channels = set()
    for instrument in instrumentsOnEndpoints(configs, endpoints):
        channel = configs[instrument].get("channel", "")
        if channel:
            channels.add(channel)
    return sorted(channels)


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


def reminderDue(lastMessageAt, now):
    """Is a message due? The first one always; then every alertsReminderHours
    (config.json, default 24); 0 means no reminders, only open and resolve."""
    last = syncstate.parseIso(lastMessageAt)
    if last is None:
        return True
    hours = syncdata.CONFIG.get("alertsReminderHours", REMINDER_HOURS)
    return hours > 0 and (now - last).total_seconds() >= hours * 3600


def deliver(state, kind, text, channels, now, dryRun):
    """Log a message, and post it to Mattermost once alerts are armed.

    A missing channel means the message is only logged. Errors start with
    "ERROR:", the end of a problem with "RESOLVED:".
    """
    prefix = "RESOLVED: " if kind == "resolve" or kind.endswith("_resolve") else "ERROR: "
    text = prefix + text
    if type(channels) is str:
        channels = [channels]
    channels = [channel for channel in channels if channel]
    if channels and not dryRun:
        for channel in channels:
            syncdata.sendToMattermost("syncdata", channel, text)
        syncstate.appendEvent(
            kind, text=text, channel=", ".join(channels), dryRun=False
        )
    else:
        prefix = "alerts dry-run" if dryRun else "alerts"
        print(
            "[%s] would send to %s: %s"
            % (prefix, ", ".join(channels) or "<no channel>", text)
        )
        syncstate.appendEvent(
            kind, text=text, channel=", ".join(channels), dryRun=True
        )


def _endpointState(state, endpoint):
    entry = state["endpoints"].setdefault(
        endpoint,
        {
            "open": False,
            "consecutiveFailures": 0,
            "consecutiveSuccesses": 0,
            "openedAt": None,
            "lastFailureAt": None,
            "lastReason": None,
            "lastMessageAt": None,
        },
    )
    entry.setdefault("lastMessageAt", None)
    return entry


def applyOutcomes(state, outcomes, now, configs=None, deliverFn=deliver):
    """Feed one batch of outcomes into the per-endpoint state machine.

    outcomes is a list of dicts with endpoint, ok, reason, instrument and a
    key that identifies the run the outcome came from. Each key is counted
    once, so repeated evaluations of an unchanged status do not count twice.
    Returns the resolved disturbances as (endpoint, duration) pairs.
    """
    configs = configs or {}
    byInstrument = {}
    for outcome in outcomes:
        byInstrument.setdefault(outcome["instrument"], []).append(outcome)

    resolves = []
    for instrument, instrumentOutcomes in sorted(byInstrument.items()):
        key = instrumentOutcomes[0]["key"]
        if key is None or state["counted"].get(instrument) == key:
            continue
        state["counted"][instrument] = key

        for outcome in instrumentOutcomes:
            entry = _endpointState(state, outcome["endpoint"])
            if outcome["ok"]:
                entry["consecutiveFailures"] = 0
                entry["consecutiveSuccesses"] = entry["consecutiveSuccesses"] + 1
                if entry["open"] and entry["consecutiveSuccesses"] >= SUCCESSES_TO_CLOSE:
                    openedAt = syncstate.parseIso(entry["openedAt"])
                    duration = humanDuration((now - openedAt).total_seconds())
                    entry["open"] = False
                    entry["lastMessageAt"] = None
                    resolves.append((outcome["endpoint"], duration))
                    deliverFn(
                        state,
                        "resolve",
                        "%s reachable again, interrupted for %s"
                        % (outcome["endpoint"], duration),
                        channelsOf(configs, [outcome["endpoint"]]),
                        now,
                        dryRun=state.get("dryRun", True),
                    )
            else:
                entry["consecutiveSuccesses"] = 0
                entry["consecutiveFailures"] = entry["consecutiveFailures"] + 1
                entry["lastReason"] = outcome["reason"]
                entry["lastFailureAt"] = now.isoformat()
                if (
                    not entry["open"]
                    and entry["consecutiveFailures"] >= FAILURES_TO_OPEN
                ):
                    entry["open"] = True
                    entry["openedAt"] = now.isoformat()
                    entry["lastMessageAt"] = None
    return resolves


def sendDueMessages(state, configs, now):
    """Send open and reminder messages, grouped per host like the GUI shows."""
    due = []
    for endpoint, entry in sorted(state["endpoints"].items()):
        if not entry["open"]:
            continue
        remindDue = reminderDue(entry["lastMessageAt"], now)
        if remindDue:
            due.append(endpoint)

    groups = {}
    for endpoint in due:
        groups.setdefault(endpoint.rsplit(":", 1)[0], []).append(endpoint)

    for host, endpoints in sorted(groups.items()):
        byChannel = instrumentsByChannel(configs, endpoints) or {"": set()}
        label = endpointLabel(endpoints[0], instrumentsOnEndpoints(configs, endpoints))
        ports = "/".join(":%s" % endpoint.rsplit(":", 1)[1] for endpoint in endpoints)
        oldest = min(
            syncstate.parseIso(state["endpoints"][endpoint]["openedAt"])
            for endpoint in endpoints
        )
        duration = humanDuration((now - oldest).total_seconds())
        reason = state["endpoints"][endpoints[0]]["lastReason"] or "unknown"
        # one message per channel, naming only the instruments of that channel
        for channel, instruments in sorted(byChannel.items()):
            text = "%s %s unreachable for %s (%s), %i instruments affected: %s" % (
                label,
                ports,
                duration,
                reason,
                len(instruments),
                ", ".join(sorted(instruments)) or "-",
            )
            deliver(
                state,
                "open",
                text,
                channel,
                now,
                dryRun=state.get("dryRun", True),
            )
        for endpoint in endpoints:
            state["endpoints"][endpoint]["lastMessageAt"] = now.isoformat()


def dataVerdict(result):
    """What a run says about the data: False = no new data, True = data
    arrived, None = nothing (a failed connection, a lock, a cancel: the
    other alarms are in charge)."""
    if result == "no_new_data":
        return False
    if result in ("ok", "partial"):
        return True
    return None


def checkData(state, configs, statuses, now):
    """Alarm for instruments that stop delivering new data.

    Works like the endpoint alerts do for a lost connection: it opens after
    FAILURES_TO_OPEN runs in a row without new data, reminds at the reminder
    interval, and resolves after SUCCESSES_TO_CLOSE runs with data. Every
    run is counted once. All instruments are expected to deliver at each run.
    """
    for instrument, config in sorted(configs.items()):
        status = statuses.get(instrument) or {}
        if status.get("running") and syncstate.heartbeatFresh(status, now):
            continue  # a run in progress has no verdict yet
        entry = state["noData"].setdefault(instrument, {})
        entry.setdefault("open", False)
        entry.setdefault("openedAt", None)
        entry.setdefault("lastMessageAt", None)
        entry.setdefault("consecutiveFailures", 0)
        entry.setdefault("consecutiveSuccesses", 0)

        verdict = dataVerdict(status.get("result"))
        key = status.get("finished") or status.get("heartbeat")
        countedAs = "%s#data" % instrument
        if verdict is not None and key and state["counted"].get(countedAs) != key:
            state["counted"][countedAs] = key
            if verdict:
                entry["consecutiveSuccesses"] += 1
                entry["consecutiveFailures"] = 0
            else:
                entry["consecutiveFailures"] += 1
                entry["consecutiveSuccesses"] = 0

        if not entry["open"] and entry["consecutiveFailures"] >= FAILURES_TO_OPEN:
            entry.update(open=True, openedAt=now.isoformat(), lastMessageAt=None)
        if entry["open"] and entry["consecutiveSuccesses"] >= SUCCESSES_TO_CLOSE:
            openedAt = syncstate.parseIso(entry["openedAt"]) or now
            deliver(
                state,
                "no_data_resolve",
                "%s new data again, interrupted for %s"
                % (instrument, humanDuration((now - openedAt).total_seconds())),
                config.get("channel", ""),
                now,
                dryRun=state.get("dryRun", True),
            )
            entry.update(open=False, lastMessageAt=None, consecutiveFailures=0)
            continue
        if entry["open"] and reminderDue(entry["lastMessageAt"], now):
            lastDataAt = syncstate.parseIso(status.get("lastDataAt"))
            since = lastDataAt or syncstate.parseIso(entry["openedAt"]) or now
            deliver(
                state,
                "no_data",
                "%s without new data for %s (last data %s)"
                % (
                    instrument,
                    humanDuration((now - since).total_seconds()),
                    syncstate.localTime(status.get("lastDataAt")),
                ),
                config.get("channel", ""),
                now,
                dryRun=state.get("dryRun", True),
            )
            entry["lastMessageAt"] = now.isoformat()


def hangSeconds(config):
    """How long a run may last before it counts as hanging: hangMaxHours,
    in the instrument JSON or in config.json (default 2 h)."""
    hours = (config or {}).get(
        "hangMaxHours", syncdata.CONFIG.get("hangMaxHours", HANG_HOURS)
    )
    return hours * 3600


def checkHanging(state, configs, statuses, now):
    """Alarm for runs that hang unusually long."""
    for instrument, status in sorted(statuses.items()):
        entry = state["hanging"].setdefault(instrument, {"lastMessageAt": None})
        if not (status.get("running") and syncstate.heartbeatFresh(status, now)):
            entry["lastMessageAt"] = None  # not running (any more)
            continue
        if status.get("mode") == "all":
            continue  # a manual full sync takes hours by design
        startedAt = syncstate.parseIso(status.get("start"))
        if startedAt is None:
            continue
        age = (now - startedAt).total_seconds()
        if age < hangSeconds(configs.get(instrument)):
            continue
        remindDue = reminderDue(entry["lastMessageAt"], now)
        if remindDue:
            deliver(
                state,
                "hanging",
                "%s running for %s, possibly hanging (started %s)"
                % (instrument, humanDuration(age), syncstate.localTime(status.get("start"))),
                configs.get(instrument, {}).get("channel", ""),
                now,
                dryRun=state.get("dryRun", True),
            )
            entry["lastMessageAt"] = now.isoformat()


def overviewChannel(configs=None):
    """The channel for messages that belong to no single instrument: only
    "overviewChannel" in config.json. There is no guess from the instrument
    channels any more, so the problems of one site never show up in the
    channel of another."""
    return syncdata.CONFIG.get("overviewChannel", "")


def allChannels(configs):
    """Every channel the instruments report to, sorted."""
    return sorted({c.get("channel", "") for c in configs.values() if c.get("channel", "")})


def lastCronStart(statuses):
    """When the newest cron run started, or None when none was ever seen."""
    starts = [
        syncstate.parseIso(status.get("start"))
        for status in statuses.values()
        if status.get("source") == "cron"
    ]
    starts = [start for start in starts if start is not None]
    return max(starts) if starts else None


def cronProblem(statuses, now):
    """(silent, text): has the cron job stopped running?

    config.json "cronMaxAge" (s) overrides the 2 h. Without any cron status
    (hand-started setups) there is nothing to compare against.
    """
    last = lastCronStart(statuses)
    if last is None:
        return False, None
    age = (now - last).total_seconds()
    if age < syncdata.CONFIG.get("cronMaxAge", CRON_SILENT):
        return False, None
    return True, "no cron run for %s (last start %s)" % (
        humanDuration(age),
        syncstate.localTime(last, "%d.%m. %H:%M %Z"),
    )


def bulkThreshold():
    """config.json "alertsBulkThreshold" overrides the 5; 0 switches it off."""
    return syncdata.CONFIG.get("alertsBulkThreshold", BULK_FAILING)


def bulkGroups(statuses, configs=None):
    """The failing instruments, grouped by the Mattermost channel they report
    to: {channel: [instrument, ...]}.

    A pile-up is counted per channel, so the problems of one site never end up
    in the channel of another. Counts all statuses (sync runs evaluate with
    just their own instrument); instruments without a JSON do not exist. An
    instrument without a channel reports to the overview channel.
    """
    groups = {}
    for instrument, status in sorted(statuses.items()):
        if configs and instrument not in configs:
            continue
        if status.get("result") not in FAILURE_RESULTS + ("no_new_data",):
            continue
        if status.get("running") and syncstate.heartbeatFresh(status):
            continue
        channel = (configs or {}).get(instrument, {}).get("channel", "") or (
            overviewChannel() if configs else ""
        )
        groups.setdefault(channel, []).append(instrument)
    return groups


def bulkProblems(statuses, configs=None):
    """[(channel, text, instruments)] for every channel with a pile-up:
    alertsBulkThreshold or more of its instruments failing at once."""
    threshold = bulkThreshold()
    problems = []
    for channel, names in sorted(bulkGroups(statuses, configs).items()):
        if threshold <= 0 or len(names) < threshold:
            continue
        shown = ", ".join(names[:10]) + (", ..." if len(names) > 10 else "")
        problems.append(
            (channel, "%i instruments failing at once: %s" % (len(names), shown), names)
        )
    return problems


def _singleAlarm(state, key, active, now, channels, kind, text, resolveText):
    """One alarm without a subject: opens, reminds, resolves."""
    _alarm(state, state.setdefault(key, {}), active, now, channels, kind, text, resolveText)


def _alarm(state, entry, active, now, channels, kind, text, resolveText):
    """Open an alarm, remind at the reminder interval, resolve with a message.

    entry is the alarm's own record in alerts.json."""
    if active:
        if not entry.get("open"):
            entry.update(open=True, openedAt=now.isoformat(), lastMessageAt=None)
        if reminderDue(entry.get("lastMessageAt"), now):
            deliver(state, kind, text, channels, now, dryRun=state.get("dryRun", True))
            entry["lastMessageAt"] = now.isoformat()
    elif entry.get("open"):
        openedAt = syncstate.parseIso(entry.get("openedAt")) or now
        deliver(
            state,
            kind + "_resolve",
            "%s, interrupted for %s"
            % (resolveText, humanDuration((now - openedAt).total_seconds())),
            channels,
            now,
            dryRun=state.get("dryRun", True),
        )
        entry.update(open=False, lastMessageAt=None)


def postProblem(status):
    """(failed, text) for the status of one post-processing run."""
    result = (status or {}).get("result")
    if result not in ("failed", "timeout"):
        return False, None
    lines = ((status or {}).get("error") or result).split("\n")
    return True, "%s: %s" % (result, lines[0])


def checkPost(state, configs, postStatuses, now):
    """Alarm to the instrument's channel when its post-processing fails.

    Opens at the first failure, reminds at the reminder interval, resolves
    when a run is ok again. A running script or no status changes nothing.
    """
    for instrument, status in sorted(postStatuses.items()):
        if instrument not in configs:
            continue
        if status.get("running"):
            continue
        failed, reason = postProblem(status)
        if not failed and status.get("result") != "ok":
            continue
        entry = state["post"].setdefault(instrument, {})
        _alarm(
            state,
            entry,
            failed,
            now,
            configs[instrument].get("channel", ""),
            "post",
            "%s post-processing failed (%s)" % (instrument, reason),
            "%s post-processing works again" % instrument,
        )


def checkCron(state, configs, statuses, now):
    """Alarm when the cron job itself has stopped."""
    silent, text = cronProblem(statuses, now)
    _singleAlarm(
        # a dead cron concerns every site: the overview channel, or without one
        # every instrument channel
        state, "cron", silent, now,
        [overviewChannel()] if overviewChannel() else allChannels(configs),
        "cron", text,
        "cron runs again",
    )


def checkBulk(state, configs, statuses, now):
    """One summary message per channel when many of its instruments fail at
    once. state["bulk"] holds one alarm per channel."""
    if any(key in state["bulk"] for key in ("open", "openedAt")):
        state["bulk"] = {}  # the older single alarm: forget it
    groups = bulkGroups(statuses, configs)
    pileUps = {channel: text for channel, text, _ in bulkProblems(statuses, configs)}
    for channel in sorted(set(groups) | set(state["bulk"])):
        names = groups.get(channel, [])
        _alarm(
            state,
            state["bulk"].setdefault(channel, {}),
            channel in pileUps,
            now,
            channel,
            "bulk",
            pileUps.get(channel),
            "failures are down to %i instruments" % len(names),
        )


def realtimeFileAge(config, now):
    """Age of the newest fetched realtime file, in s.

    Returns (age, path) or (None, None) when no file was ever fetched. The
    files are read where the fetches land: alerts.py and realtimedata.py run
    on the same host.
    """
    path = config.get("realtimePath", "")
    files = config.get("realtimeFiles")
    if not path or not files:
        return None, None
    newest = None
    newestPath = None
    for f in files:
        target = os.path.join(path, os.path.basename(f))
        try:
            mtime = os.path.getmtime(target)
        except OSError:
            continue  # not fetched (yet)
        if newest is None or mtime > newest:
            newest = mtime
            newestPath = target
    if newest is None:
        return None, None
    return max(0.0, now.timestamp() - newest), newestPath


def checkRealtimeAge(state, configs, statuses, now, realtimeStatuses=None):
    """Alarm for realtime files that stopped updating.

    Catches instruments that are still reachable but produce no new files: a
    frozen sensor accepts scp without writing new data, so the endpoint
    alerts stay quiet. Per-instrument override: "realtimeMaxAge" (s).
    """
    for instrument, config in sorted(configs.items()):
        # the fetch has its own status (state/realtime/); older callers pass
        # one dict for both
        status = (realtimeStatuses if realtimeStatuses is not None else statuses).get(
            instrument
        ) or {}
        if status.get("running") and syncstate.heartbeatFresh(status, now):
            continue  # a running fetch may still be about to fetch
        age, newestPath = realtimeFileAge(config, now)
        if age is None:
            continue  # nothing fetched yet, nothing to compare
        threshold = config.get("realtimeMaxAge", REALTIME_AGE)
        entry = state["realtime"].setdefault(
            instrument, {"open": False, "openedAt": None, "lastMessageAt": None}
        )
        entry.setdefault("lastMessageAt", None)
        if age < threshold:
            if entry["open"]:
                openedAt = syncstate.parseIso(entry["openedAt"])
                duration = humanDuration((now - openedAt).total_seconds())
                entry["open"] = False
                entry["lastMessageAt"] = None
                deliver(
                    state,
                    "realtime_resolve",
                    "%s new realtime files again, interrupted for %s"
                    % (instrument, duration),
                    config.get("channel", ""),
                    now,
                    dryRun=state.get("dryRun", True),
                )
            continue
        if not entry["open"]:
            entry["open"] = True
            entry["openedAt"] = now.isoformat()
            entry["lastMessageAt"] = None
        remindDue = reminderDue(entry["lastMessageAt"], now)
        if remindDue:
            deliver(
                state,
                "realtime",
                "%s without new realtime files for %s (last file %s)"
                % (instrument, humanDuration(age), newestPath),
                config.get("channel", ""),
                now,
                dryRun=state.get("dryRun", True),
            )
            entry["lastMessageAt"] = now.isoformat()


def outcomesFromStatuses(configs, statuses, now):
    """One outcome per instrument status and endpoint, deduplicated later."""
    outcomes = []
    for instrument, config in sorted(configs.items()):
        status = statuses.get(instrument)
        if not status:
            continue
        result = status.get("result")
        if result not in FAILURE_RESULTS and result not in SUCCESS_RESULTS:
            continue
        if result in SUCCESS_RESULTS and status.get("running"):
            continue  # the run is still going, no verdict yet
        try:
            endpoints = configEndpoints(config)
        except KeyError:
            continue
        key = status.get("finished") or status.get("heartbeat")
        for endpoint in endpoints:
            outcomes.append(
                {
                    "endpoint": endpoint,
                    "ok": result in SUCCESS_RESULTS,
                    "reason": status.get("error") or result,
                    "instrument": instrument,
                    "key": key,
                }
            )
    return outcomes


def realtimeOutcomes(configs, realtimeStatuses, now):
    """The outcomes of the realtime fetches. They feed the endpoint alerts
    like sync runs do, but are counted on their own ("<name>#realtime"): a
    fetch and a sync of one instrument are different runs."""
    outcomes = outcomesFromStatuses(configs, realtimeStatuses, now)
    for outcome in outcomes:
        outcome["instrument"] += "#realtime"
    return outcomes


LOCK_TIMEOUT = 60  # s; another evaluation is allowed this long to finish


def evaluate(configs=None, now=None):
    """Evaluate everything once, one evaluation at a time.

    A sync run evaluates at its end and `syncdata-alerts` runs from its own
    cron; both read, change and write state/alerts.json, and a long sync
    easily overlaps the cron job. A lock keeps them apart: an evaluation
    that cannot get it within LOCK_TIMEOUT is skipped (the one holding it
    does the work) and returns None.
    """
    lock = FileLock("%s/syncdata.alerts.lock" % syncdata.LOCK_DIR, timeout=LOCK_TIMEOUT)
    try:
        with lock:
            return _evaluate(configs, now)
    except Timeout:
        print("[alerts] another evaluation is running, skipped")
        return None


def resetMessages(state):
    """Forget when the open problems were last announced, so that all of
    them are due again: the next evaluation sends each one as a new message.
    For testing the Mattermost side. Returns how many were reset."""
    count = 0

    def walk(node):
        nonlocal count
        if isinstance(node, dict):
            if node.get("open") and "lastMessageAt" in node:
                node["lastMessageAt"] = None
                count += 1
            for value in node.values():
                walk(value)

    walk(state)
    return count


def resendAll():
    """Announce every open problem again, now (GUI [R], `--resend`).

    Clears the "last announced" time of all open problems under the lock and
    evaluates, so each one goes to Mattermost as a new message. For testing
    the messages. Returns how many open problems there were, or None when
    another evaluation held the lock for too long.
    """
    lock = FileLock("%s/syncdata.alerts.lock" % syncdata.LOCK_DIR, timeout=LOCK_TIMEOUT)
    try:
        with lock:
            state = loadState()
            count = resetMessages(state)
            saveState(state)
    except Timeout:
        return None
    evaluate()  # the lock is free again: the open problems are due now
    return count


def _evaluate(configs=None, now=None):
    """Evaluate everything once. Called after sync runs or by its own cron.

    Instruments with "cronEnabled": false in their JSON (GUI [c]) are
    left out: no outcomes, no alarms. An open disturbance whose endpoint is
    used by no active instrument any more is closed silently.
    """
    now = now or syncstate.utcNow()
    state = loadState()
    state["dryRun"] = not syncdata.alertsArmed()
    if configs is None:
        configs = syncdata.loadInstruments("%s/instruments" % syncdata.ROOT)
    # a sync run evaluates with just its own instrument; the messages that
    # belong to no instrument need the channels of all of them
    loaded = syncdata.loadInstruments("%s/instruments" % syncdata.ROOT)
    disabled = {
        name
        for name, config in {**configs, **(loaded or {})}.items()  # the files are fresher
        if syncstate.cronDisabled(config)
    }
    allConfigs = {name: cfg for name, cfg in (loaded or configs).items() if name not in disabled}
    configs = {name: cfg for name, cfg in configs.items() if name not in disabled}
    statuses = {
        name: status
        for name, status in syncstate.allStatuses().items()
        if name not in disabled
    }
    realtimeStatuses = {
        name: status
        for name, status in syncstate.allRealtimeStatuses().items()
        if name not in disabled
    }
    postStatuses = {
        name: status
        for name, status in syncstate.allPostStatuses().items()
        if name not in disabled
    }
    outcomes = outcomesFromStatuses(configs, statuses, now) + realtimeOutcomes(
        configs, realtimeStatuses, now
    )
    # the endpoint messages need all instruments of an endpoint (and their
    # channels), not only the one that a sync run evaluates with
    applyOutcomes(state, outcomes, now, allConfigs or configs)
    if loaded:
        closeUnusedEndpoints(state, allConfigs)
    sendDueMessages(state, allConfigs or configs, now)
    checkData(state, configs, statuses, now)
    checkRealtimeAge(state, configs, statuses, now, realtimeStatuses=realtimeStatuses)
    checkHanging(state, configs, statuses, now)
    checkPost(state, allConfigs, postStatuses, now)
    checkCron(state, allConfigs, statuses, now)
    checkBulk(state, allConfigs, statuses, now)
    saveState(state)
    return state


def closeUnusedEndpoints(state, activeConfigs):
    """Close (silently) the open disturbances of endpoints that no active
    instrument uses: all its instruments are deactivated or their JSON is
    gone. Nobody is left to report a recovery."""
    used = set()
    for config in activeConfigs.values():
        try:
            used |= set(configEndpoints(config))
        except KeyError:
            continue
    for endpoint, entry in state["endpoints"].items():
        if entry["open"] and endpoint not in used:
            entry.update(
                open=False,
                consecutiveFailures=0,
                consecutiveSuccesses=0,
                lastMessageAt=None,
            )


# --------------------------------------------------------------------- replay

CONNECTING = re.compile(
    r"^\[(?P<ts>[^\]]+)\] connecting to ssh -o ConnectTimeout=\d+"
    r" \S+@(?P<host>\S+) (?P<opts>.*?) exit,"
)


def parseHistoryLogs(logsDir):
    """Recover (timestamp, endpoint, ok, reason) from the history logs.

    A failed connection test is recognized by the missing "connection o.k."
    line, the way the numbers in the handoff were counted.
    """
    events = []
    pending = None

    def flush():
        nonlocal pending
        if pending is not None:
            events.append(pending)
            pending = None

    for path in sorted(glob.glob("%s/syncdata_*.log" % logsDir)):
        with open(path, errors="replace") as f:
            for line in f:
                match = CONNECTING.match(line)
                if match:
                    flush()
                    pending = {
                        "ts": match.group("ts"),
                        "host": match.group("host"),
                        "port": parsePort(match.group("opts")),
                        "ok": False,
                        "reason": "no cause in the log",
                    }
                    continue
                if " connection o.k." in line and pending is not None:
                    pending["ok"] = True
                elif (
                    " connection failed:" in line or " connection error." in line
                ) and pending is not None:
                    pending["reason"] = line.split("] ", 1)[-1].strip()
    flush()
    return events


def replay(logsDir):
    """Simulate the new alerts on recorded history logs and print the count."""
    state = loadState()
    state["dryRun"] = True
    configs = syncdata.loadInstruments("%s/instruments" % syncdata.ROOT)
    events = parseHistoryLogs(logsDir)
    failures = sum(1 for event in events if not event["ok"])

    def countOnly(*args, **kwargs):
        return None  # replay never sends, it only counts

    sent = {"open": 0, "resolve": 0}
    batches = {}
    for event in events:
        # the live evaluation always sees one moment; group by the minute
        batches.setdefault(event["ts"][:16], []).append(event)

    for minute, batch in sorted(batches.items()):
        now = datetime.datetime.fromisoformat(batch[0]["ts"][:16]).replace(
            tzinfo=datetime.timezone.utc
        )
        outcomes = []
        for event in batch:
            endpoint = "%s:%i" % (event["host"], event["port"])
            outcomes.append(
                {
                    "endpoint": endpoint,
                    "ok": event["ok"],
                    "reason": event["reason"],
                    "instrument": "replay",
                    "key": "%s %s" % (event["ts"], endpoint),
                }
            )
        resolves = applyOutcomes(state, outcomes, now, configs, deliverFn=countOnly)
        sent["resolve"] += len(resolves)
        for endpoint, entry in state["endpoints"].items():
            # count freshly opened disturbances; reminders are throttled the
            # same way, so a longer replay would add them every 24 h
            if entry["open"] and entry["lastMessageAt"] is None:
                entry["lastMessageAt"] = now.isoformat()
                sent["open"] += 1

    print("replayed %i connection tests from %s" % (len(events), logsDir))
    print("failed connection tests: %i" % failures)
    print("messages the new alerts would have sent:")
    print("  disturbance opened: %i" % sent["open"])
    print("  resolved: %i" % sent["resolve"])
    return sent


# -------------------------------------------------------------------- overview


def alertCountLast24h(now=None):
    """How many alert messages were sent in the last 24 h, from the events."""
    now = now or syncstate.utcNow()
    since = now - datetime.timedelta(hours=24)
    count = 0
    for event in syncstate.readEvents(500):
        time = syncstate.parseIso(event.get("time"))
        if time is None or time < since:
            continue
        if event.get("kind") == "alert":
            count += 1
    return count


def overviewText(now=None):
    """A compact text over all instruments, and whether there are problems."""
    import statusview

    now = now or syncstate.utcNow()
    view = statusview.build(now=now)
    configs = statusview.syncdata_loadInstruments()

    results = {}
    for row in view["rows"]:
        results[row["status"]] = results.get(row["status"], 0) + 1
    counts = ", ".join(
        "%i %s" % (count, status) for status, count in sorted(results.items())
    )

    problems = bool(view["disturbances"])
    lines = [
        "syncdata overview %s" % syncstate.localTime(now, "%d.%m. %H:%M %Z"),
        "%i instruments: %s" % (len(view["rows"]), counts or "-"),
    ]
    lines += ["Disturbance: %s" % line for line in view["disturbances"]]
    if not view["disturbances"]:
        lines.append("no disturbances")
    else:
        openEndpoints = [
            endpoint
            for endpoint, entry in sorted(loadState().get("endpoints", {}).items())
            if entry.get("open")
        ]
        affected = instrumentsOnEndpoints(configs, openEndpoints)
        if affected:
            lines.append("Affected: %s" % ", ".join(sorted(affected)))

    # instruments without new data for a day or longer
    stale = [
        "%s (%s)" % (row["instrument"], row["dataAge"])
        for row in view["rows"]
        if row["dataAge"] not in ("-", None) and _olderThan(row["dataAge"], hours=24)
    ]
    if stale:
        problems = True
        lines.append("last data >24 h: %s" % ", ".join(stale))
    lines.append("Alarms last 24 h: %i" % alertCountLast24h(now))
    return "\n".join(lines), configs, problems


def _olderThan(dataAge, hours):
    """True when a humanDuration like '14 h' or '2 d' is older than hours."""
    match = re.match(r"(\d+) (s|min|h|d)$", dataAge)
    if not match:
        return False
    value, unit = int(match.group(1)), match.group(2)
    seconds = {"s": 1, "min": 60, "h": 3600, "d": 86400}[unit] * value
    return seconds >= hours * 3600


def overview(now=None):
    """Check the state and report to Mattermost - only when there are errors.

    Everything fine means no message, just a log line. A problem (an open
    disturbance or no new data for a day) sends the overview. In the default
    dry-run nothing is posted, like the alerts. The channel comes from
    "overviewChannel" in config.json; without it the report is only logged.
    """
    now = now or syncstate.utcNow()
    text, configs, problems = overviewText(now)
    if not problems:
        print("[overview] all ok, no message")
        return text
    channel = overviewChannel(configs)
    dryRun = not syncdata.alertsArmed()
    if dryRun:
        print("[overview dry-run] would send to %s:\n%s" % (channel or "<no channel>", text))
        return text
    if not channel:
        print("[overview] no channel configured, only logging:\n%s" % text)
        return text
    syncdata.sendToMattermost("syncdata", channel, text)
    syncstate.appendEvent("overview", text=text, channel=channel)
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", metavar="LOGS_DIR", help="simulate on old logs")
    parser.add_argument(
        "--overview",
        action="store_true",
        help="report problems (only sends when something is wrong)",
    )
    parser.add_argument(
        "--resend",
        action="store_true",
        help="announce every open problem again (for testing the Mattermost messages)",
    )
    args = parser.parse_args()
    if args.replay:
        replay(args.replay)
        return
    if args.overview:
        overview()
        return
    if args.resend:
        count = resendAll()
        print("[alerts] open problems announced again: %s" % count)
    else:
        evaluate()
    # keep the status page fresh while a long sync is running
    import statusview

    statusview.writeStatusHtml()


if __name__ == "__main__":
    main()
