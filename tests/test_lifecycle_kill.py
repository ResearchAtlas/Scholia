"""A launch killed by SIGKILL with a run of each kind unfinished, then the launch after it on the same folders (M3 G1d;
slice-1 spec 6.1, F11 and section 14: L6, and L2's recorded Stop).

A child process (tests/lifecycle_child.py) drives one kind's run through its driver (tests/lifecycle_drivers.py), with
the test doubles only and behind the network block, to one of its entry's kill points (tests/lifecycle_contract.py
`kill`), and kills itself there by SIGKILL. The test fails unless it ends by that signal within 60 s, having made no
network socket, connection or name lookup, and with no process of its session left (a reading's child and sentinel,
the stand-in helper). The app is then launched again on the same folders with the driver as the child left it, as the
shared scenarios' graceful restart is (tests/test_lifecycle_contract.py `launched`, its watch on the writer included),
and what the launch does with the run is checked against its entry's `restart`:
- interrupted: a turn reads interrupted, with no call at the launch, and its Continue is taken; an archive ends
  interrupted with no file under its name;
- rules: killed with its call out (hold), the call is made once more, two attempts, the one out recorded with an
  unknown charge and its reservation settled at its estimate, its effect applied once; killed at its terminal write with
  its step recorded (recorded), it finishes from the record with no call;
- inputs: started again from its inputs, it ends once, in this launch, with its effect once;
- fresh (the index): the run left ends interrupted, and one fresh run of its project embeds what it left, each passage
  once.
In each, once the launch's background work is idle, no reservation is open, the run's settled cost is its
reservations' with its step's settled once, nothing is applied twice (a paper, a version, a reading, a memory record),
and no run is recorded running and held by nothing (the watch after each commit, and once more at the end).
test_killed_once_its_stop_is_answered: a kind whose Stop is recorded, killed once a Stop on its held run has been
answered without an error (its final writes failing, so its own end had not committed): the launch ends it cancelled,
researcher, with no call, nothing sent and nothing applied but what had committed before the Stop, its call out settled
at its estimate. NO_KILL_ONCE_STOPPED says why the other kinds have no such point, and every entry but the unwritten
child run's has its kill points (the census at the end). Two gaps are strict expected failures (GAPS): an archive's
temporary file left in its chosen folder, which PR 75 removes, and a defect of backend/reading.py: a reading in progress
when the app is killed leaves its stopped sentinel for good.

What it does not prove: a kill at any other point (between a commit of a kind that commits as it goes and its next
request: its hold point follows that commit with the request out; an archive's published file; a lookup's or a
merge's write); a kill during the launch after, or twice in a row (tests/test_durability_kill.py kills a title run's
twice); the record a kill leaves on another file system than this Mac's local one.
"""

import asyncio
import contextlib
import ctypes
import dataclasses
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import lifecycle_drivers
from backend import reading
from backend.runs import STOP_NOT_RECORDED
from lifecycle_contract import CONTRACT, NO_KILL_ONCE_STOPPED
from lifecycle_drivers import COST
from network_guard import allow_command
from scholia_app import background_idle, events
from test_lifecycle_contract import (costs, driver_of, ended, estimated, held_or_finished, launched, read_status,
                                     record, reservation, rows, sent, through)
from test_local_helper import Fake
from test_search import Remote

ROOT = Path(__file__).resolve().parents[1]
CHILD = Path(__file__).resolve().with_name("lifecycle_child.py")
TIMEOUT = 60  # each child's, in seconds (item 3)


def in_session(session):
    """The pids of the processes in a session (its leader's pid), every process listed (proc_listpids) and read without
    signalling any."""
    lib, size_of = reading._lib(), ctypes.sizeof(ctypes.c_int)
    lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    pids = (ctypes.c_int * (lib.proc_listpids(1, 0, None, 0) // size_of + 64))()  # 1: PROC_ALL_PIDS
    size = lib.proc_listpids(1, 0, pids, ctypes.sizeof(pids))
    found = []
    for pid in pids[:max(size, 0) // size_of]:
        with contextlib.suppress(OSError):  # ended since it was listed
            if pid and os.getsid(pid) == session:
                found.append(pid)
    return found


def command_of(pid):
    """A process's command, as ps shows it."""
    command = ["/bin/ps", "-o", "command=", "-p", str(pid)]
    with allow_command(*command):
        return subprocess.run(command, capture_output=True, text=True).stdout.strip()


@contextlib.contextmanager
def child_of(path, name, point):
    """The child at name's point, the leader of a session of its own, in which every process it starts stays (a
    reading's child and its sentinel make a group of their own there; the stand-in helper is its child). However the
    block ends (the child's own end, a timeout, a failure), the child is killed if it still runs, and its session is
    given 3 s to end; what is left of it then is killed, so no process outlives the block, and kept as `left`
    (pid, parent, stopped, command) for the test to fail on once its other checks have run. A process is taken for the
    session's only while it is in it and is not its leader: no other process can join a session. Its stderr goes to
    PATH/child.stderr, not a pipe, which a process it started and left would keep open past the child's end."""
    command = [sys.executable, str(CHILD), str(path), name, point]
    with allow_command(*command), open(path / "child.stderr", "wb") as stderr:
        child = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=stderr, start_new_session=True)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        deadline = time.monotonic() + 3
        while (left := in_session(child.pid)) and time.monotonic() < deadline:
            time.sleep(0.02)
        child.left = [(pid, info.ppid, info.status == reading._SSTOP, command_of(pid)) for pid in left
                      if (info := reading._info(pid)) is not None]
        for pid in left:
            with contextlib.suppress(OSError):
                if pid != child.pid and os.getsid(pid) == child.pid:
                    os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 3
        while in_session(child.pid) and time.monotonic() < deadline:
            time.sleep(0.02)


def waited(child, timeout):
    """Once it has ended; it is given timeout seconds."""
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AssertionError(f"the child did not end within {timeout} s") from None


def killed(path, name, point):
    """Items 1 to 3: the child's report of its point, once it has ended by SIGKILL within TIMEOUT seconds with no
    network socket, connection or lookup made, and what of its session was left (child_of)."""
    with child_of(path, name, point) as child:
        waited(child, TIMEOUT)
    assert child.returncode == -signal.SIGKILL, (path / "child.stderr").read_text()[-3000:]
    marker = json.loads((path / "point.json").read_text())
    assert marker["sockets"] == []
    return {**marker, "left": child.left}


def plain(value):
    """As JSON has it: rows' tuples are lists."""
    return json.loads(json.dumps(value))


def again(name, marker):
    """Its driver as the child left it, for the launch after: the ids of what the child set up, the keys its keyring
    held, and the stand-in helper's bundle it made (the same build, which the index's vectors record)."""
    driver = driver_of(name)
    vars(driver).update(marker["driver"]["attributes"])
    driver.keyring.keys = {(service, provider): key for service, provider, key in marker["driver"]["keys"]}
    if (paths := marker["driver"]["fake"]) is not None:
        driver.fake = Fake.__new__(Fake)  # made already: taken as it is
        vars(driver.fake).update({name: Path(path) for name, path in paths.items()})
        driver.remote = Remote(driver.fake)  # a Cited driver keeps its stand-in's double across a launch again
    return driver


async def in_flight(client, run_id, held):
    """The call out at the kill: its attempt recorded at the launch with an unknown charge, and its reservation settled
    at its estimate."""
    attempts = [json.loads(data) for (data,) in await rows(
        client, "SELECT data FROM run_events WHERE run_id = ? AND type = 'model_attempt' ORDER BY seq", run_id)]
    assert [attempt.get("charge") for attempt in attempts if attempt["outcome"] == "interrupted"] == ["unknown"]
    assert await reservation(client, held) == await estimated(client, held)


async def twice(client):
    """What an effect applied twice would leave twice: a paper by its source and key, a version of a paper by its file,
    a reading of a file, a memory record by its content."""
    return await rows(client, "SELECT 'paper', project_id, source || ' ' || coalesce(source_key, title) FROM materials"
                              " GROUP BY 2, 3 HAVING count(*) > 1"
                              " UNION ALL SELECT 'version', material_id, file_sha256 FROM material_versions"
                              " GROUP BY 2, 3 HAVING count(*) > 1"
                              " UNION ALL SELECT 'reading', file_sha256, extractor_version FROM extractions"
                              " GROUP BY 2, 3 HAVING count(*) > 1"
                              " UNION ALL SELECT 'record', project_id, content FROM memory_records"
                              " GROUP BY 2, 3 HAVING count(*) > 1")


async def nothing_left(client, run_id):
    """Items 11 and 12, the launch's background work idle: no reservation open, the run's settled cost its
    reservations', nothing applied twice, and no run recorded running and held by nothing."""
    await background_idle(client)
    assert await rows(client, "SELECT id, run_id FROM budget_reservations WHERE status = 'open'") == []
    await costs(client, run_id)
    assert await twice(client) == []
    registry = client.state["harness"].registry
    assert [run for (run,) in await rows(client, "SELECT id FROM runs WHERE status = 'running'")
            if not registry.is_active(run)] == []


async def interrupted(driver, client, watch, name, point, marker):
    """Item 5: a turn reads interrupted, with no call at the launch, and its Continue is taken. Item 9: an archive ends
    interrupted, through its handler at the launch's kick, with no file under its name."""
    run_id, held = marker["run_id"], marker["held"]
    await ended(client, run_id)
    assert await record(client, run_id) == [("interrupted", None)]
    assert await read_status(client, run_id) == "interrupted"
    if CONTRACT[name].kind != "turn":
        await through(client, watch, name, run_id)
        assert ".zip" not in await driver.effect(client, run_id)
        return
    assert driver.calls(client) == 0
    assert await rows(client, "SELECT answer IS NULL, (SELECT count(*) FROM run_events WHERE run_id = ? AND type ="
                              " 'run_finished') FROM turns WHERE run_id = ?", run_id, run_id) == [(1, 1)]
    if point == "hold":
        await in_flight(client, run_id, held)
    else:  # its step recorded: counted once, as reported
        assert await reservation(client, held) == [("settled", "reported", COST)]
    continued = await client.post(f"/api/runs/{run_id}/continue", json={})
    assert continued.status_code == 200, continued.text
    assert events(continued)[-1]["status"] == "succeeded"


async def rules(driver, client, watch, name, point, marker):
    """Item 6: killed with its call out, it is called once more, two attempts, the one out recorded with an unknown
    charge and settled at its estimate. Item 7: killed with its step recorded, it finishes from the record with no
    call. Either way it succeeds through its path with its effect applied once."""
    run_id, held = marker["run_id"], marker["held"]
    await ended(client, run_id)
    assert await record(client, run_id) == [("succeeded", None)]
    assert plain(await driver.effect(client, run_id)) == plain(driver.applied)
    await through(client, watch, name, run_id)
    [(attempts,)] = await rows(client, "SELECT attempts FROM runs WHERE id = ?", run_id)
    spent = await rows(client, "SELECT status, basis, settled_usd FROM budget_reservations WHERE run_id = ?", run_id)
    if point == "hold":
        assert (driver.calls(client), attempts) == (1, 2)
        await in_flight(client, run_id, held)
        assert sorted(spent) == sorted([*await estimated(client, held), ("settled", "reported", COST)])
    else:
        assert (driver.calls(client), attempts) == (0, 1)
        assert spent == [("settled", "reported", COST)]


def let_go(driver, client, run_id):
    """What holds a run started again from its inputs at the launch: a reading's child (the stub holds every reading)
    and its question to the researcher (answered as its driver answers it). The other drivers hold their requests in
    start only."""
    if isinstance(driver, lifecycle_drivers.Asked):
        driver.client, driver.run_id = client, run_id
    if isinstance(driver, (lifecycle_drivers.Asked, lifecycle_drivers.Reading)):
        driver.release()


# What the work left at the hold point asks, once, at the launch: a reading's child started again; the lookup's
# OpenAlex request, whose answer the kill cut off, and Crossref's; the offer's download from its source once answered;
# the second Zotero item's record and attachments. A merge makes no request: its question, asked once, is in its effect.
AGAIN = {"extract": 1, "lookup": 2, "model_offer": 1, "merge": None, "zotero_import": 2}


async def inputs(driver, client, watch, name, point, marker):
    """Item 8: started again from its inputs, it ends once in this launch (its terminal write is this launch's) with its
    effect once, and nothing done before the kill is done again: what it asks at the launch is the work left, once, and
    an item Zotero's import committed before the kill is not asked for again."""
    run_id = marker["run_id"]
    let_go(driver, client, run_id)
    await ended(client, run_id)
    if isinstance(driver, lifecycle_drivers.Asked):
        assert await driver.replied()
    assert await record(client, run_id) == [("succeeded", None)]
    assert plain(await driver.effect(client, run_id)) == plain(driver.applied)
    await through(client, watch, name, run_id)
    # the offer's download, a task of its own that may ask its source after the run has ended: ended first
    if (download := getattr(client.state.get("local_helper"), "download", None)) is not None:
        await asyncio.wait({download.task}, timeout=10)
        assert download.task.done()
    assert sent(driver, client) == AGAIN[name]
    if isinstance(driver, lifecycle_drivers.ZoteroImport):
        assert [path for _, path, _ in driver.zotero.requests if driver.KEYS[0] in path] == []


async def fresh(driver, client, watch, name, point, marker):
    """Item 10: the index run left ends interrupted, and one fresh run of its project embeds every passage, those it
    left only, so each once."""
    run_id = marker["run_id"]
    await background_idle(client)
    [first, *after] = await rows(client, "SELECT id, status FROM runs WHERE workflow = 'index' AND project_id = ?"
                                         " ORDER BY rowid", driver.project)
    assert first == (run_id, "interrupted") and [status for _, status in after] == ["succeeded"]
    assert plain(await driver.effect(client, run_id)) == plain(driver.applied)
    assert driver.calls(client) == driver.applied[0] - marker["committed"][0]
    await through(client, watch, name, after[0][0])


RESTARTS = {"interrupted": interrupted, "rules": rules, "inputs": inputs, "fresh": fresh}


class TemporaryFileLeft(AssertionError):
    """Item 9's gap: the archive's own temporary file, alone, left in its chosen folder once the launch has ended it
    interrupted."""


class SentinelLeft(AssertionError):
    """The defect GAPS declares: a reading's sentinel, alone, left once the child was killed: stopped, its parent
    launchd, its command the reading stub's."""


TEMPORARY = re.compile(r"\.scholia-[\w-]+\.zip\.[0-9a-f]{8}\.tmp")  # backups._write_zip's name for a file it writes


# Gaps, each a strict expected failure until it is closed, raised once the scenario's other checks have passed (left):
# - an archive: the launch ends it interrupted and leaves its temporary file in the chosen folder;
# - a reading in progress (a defect, not fixed here): as the kernel takes the killed app down, the reading's child reads
#   its stdin's end and exits before the app's death is counted against the child's process group, so the group is
#   never found orphaned with its stopped sentinel, and the sentinel is left stopped for good.
SENTINEL_LEFT = ("a reading's child ends at its stdin's end while the killed app is taken down, and its stopped"
                 " sentinel is left for good (backend/reading.py _orphaned, _sentinel)")
GAPS = {**{(name, "hold"): (TemporaryFileLeft, "a killed archive leaves its temporary file in the chosen folder:"
                                                " PR 75 removes it at the launch")
           for name, entry in CONTRACT.items() if entry.effect_outside},
        ("extract", "hold"): (SentinelLeft, SENTINEL_LEFT)}


def gap(case, *values):
    """values as a parameter, a strict expected failure where GAPS names its case."""
    found = GAPS.get(case)
    return pytest.param(*values, marks=pytest.mark.xfail(strict=True, raises=found[0], reason=found[1])) if found \
        else pytest.param(*values)


def left(marker, driver, path):
    """Last in each scenario: nothing the child started outlived it, and nothing is left in an archive's folder; the
    gaps GAPS declares, each exactly as it is, raise their own error."""
    stub = f"{sys.executable} {CHILD.with_name('reading_stub.py')} hold {path / 'held'}"
    if [(ppid, stopped, command) for _, ppid, stopped, command in marker["left"]] == [(1, True, stub)]:
        raise SentinelLeft(marker["left"])
    assert marker["left"] == [], f"left once the child was killed (pid, parent, stopped, command): {marker['left']}"
    found = sorted(p.name for p in driver.destination.iterdir()) if CONTRACT[driver.workflow].effect_outside else []
    if len(found) == 1 and TEMPORARY.fullmatch(found[0]):
        raise TemporaryFileLeft(found)
    assert found == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name, point", [gap((name, point), name, point) for name, entry in CONTRACT.items()
                                         for point in entry.kill if point != "stopped"])
async def test_killed(name, point, tmp_path, monkeypatch):
    entry = CONTRACT[name]
    marker = killed(tmp_path, name, point)
    driver, watches = again(name, marker), []
    assert plain(marker["committed"]) == plain(driver.committed)  # a kind that commits as it goes: past its first
    if entry.restart == "rules" and point == "hold":  # its call made again, answered as its held call would have been
        driver.release()
        real = lifecycle_drivers.started

        def answered(data, transport, **options):
            driver.answers(driver.provider)
            return real(data, transport, **options)
        monkeypatch.setattr(lifecycle_drivers, "started", answered)
    async with launched(driver, tmp_path, watches, again=True) as (client, watch):
        await RESTARTS[entry.restart](driver, client, watch, name, point, marker)
        await nothing_left(client, marker["run_id"])
    held_or_finished(watches)
    left(marker, driver, tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [name for name, entry in CONTRACT.items() if "stopped" in entry.kill])
async def test_killed_once_its_stop_is_answered(name, tmp_path):
    """Item 15: killed once a Stop on its held run has been answered without an error, its own end not committed (its
    final writes failing, so the answer reads it held by nothing): the launch ends it cancelled, researcher, with no
    call and nothing sent, nothing applied but what had committed before the Stop, and its call out settled at its
    estimate. It ends as the launch's start reads it (Harness._background's read of the Stop in its record), before
    any step: its attempts and reservations are those of the kill, the launch writes it no event but recovery's record
    of its call out and its end, and no audit row of a request off this Mac (one refused by its dispatch check would
    write one)."""
    marker = killed(tmp_path, name, "stopped")
    run_id, held = marker["run_id"], marker["held"]
    assert marker["answer"] == {"run_id": run_id, "status": "interrupted"}
    driver, watches = again(name, marker), []
    async with launched(driver, tmp_path, watches, again=True) as (client, watch):
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        assert sent(driver, client) in (0, None)
        assert plain(await driver.effect(client, run_id)) == plain(marker["committed"])
        if held:
            assert await reservation(client, held) == await estimated(client, held)
        at_kill = marker["at_kill"]
        assert await rows(client, "SELECT attempts FROM runs WHERE id = ?", run_id) == [(at_kill["attempts"],)]
        assert sorted(r for (r,) in await rows(client, "SELECT id FROM budget_reservations WHERE run_id = ?",
                                               run_id)) == sorted(at_kill["reservations"])
        written = await rows(client, "SELECT type FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq", run_id,
                             at_kill["seq"])
        assert [kind for (kind,) in written] == [*(["model_attempt"] if held else []), "run_finished"]
        # the index runs a launch asks for (a memory record's embedding) call the helper on this Mac: not this run
        assert await rows(client, "SELECT event, data FROM audit_log WHERE seq > ? AND (event != 'outbound' OR"
                                  " json_extract(data, '$.kind') != 'local_helper')", at_kill["audit"]) == []
        await through(client, watch, name, run_id)
        await nothing_left(client, run_id)
    held_or_finished(watches)
    left(marker, driver, tmp_path)


@pytest.mark.parametrize("name", [gap(("extract", "hold"), "extract"), "index"])
def test_a_child_past_its_timeout_is_killed_and_leaves_no_process(name, tmp_path):
    """A child whose point never comes (never: it stays at its hold point, a reading's child and its sentinel held with
    it for extract, the stand-in helper running for index) is killed once its wait times out, and no process of its
    outlives child_of; then, as in every scenario, none needed killing there."""
    with pytest.raises(AssertionError, match="did not end within"):
        with child_of(tmp_path, name, "never") as child:
            deadline = time.monotonic() + TIMEOUT
            while not (tmp_path / "point.json").exists():
                assert time.monotonic() < deadline and child.poll() is None, "the child never reached its point"
                time.sleep(0.02)
            started = in_session(child.pid)
            assert len(started) > 1, started  # the child, and what it started
            waited(child, 0.1)
    assert child.returncode == -signal.SIGKILL
    assert in_session(child.pid) == []
    left({"left": child.left}, driver_of(name), tmp_path)


def kill_problems(contract, unrecorded, unstopped):
    """Item 13: every entry but the unwritten child run's has its kill points: its hold point; a run that calls a
    model, its recorded step too; and once a Stop is answered, but where unstopped (NO_KILL_ONCE_STOPPED) says why
    not, which it says for exactly the kinds whose Stop is not recorded: the turn, and unrecorded
    (STOP_NOT_RECORDED)."""
    problems = []
    for name, entry in contract.items():
        if "writer" in entry.differs:
            problems += [f"{name}: no backend module writes one, but it has kill points"] if entry.kill else []
            continue
        model = entry.kind == "turn" or entry.path == ("_finish_background",)
        wanted = ["hold", *(["recorded"] if model else []), *([] if name in unstopped else ["stopped"])]
        if not entry.kill:
            problems.append(f"{name}: no kill point")
        elif sorted(entry.kill) != sorted(wanted):
            problems.append(f"{name}: killed at {', '.join(entry.kill)}, but its entry asks for {', '.join(wanted)}")
    never = {name for name, entry in contract.items() if entry.kind == "turn" or name in unrecorded}
    return problems + [f"{name}: NO_KILL_ONCE_STOPPED names it, but its Stop is recorded"
                       for name in sorted(set(unstopped) - never)] + \
        [f"{name}: its Stop is not recorded, but NO_KILL_ONCE_STOPPED does not say so"
         for name in sorted(never - set(unstopped))]


def test_every_entry_but_the_unwritten_child_run_has_its_kill_points():
    assert kill_problems(CONTRACT, STOP_NOT_RECORDED, NO_KILL_ONCE_STOPPED) == []


def test_planted_a_kind_without_its_kill_points_or_a_wrong_reason_for_none_fails():
    planted = {**CONTRACT, "child": dataclasses.replace(CONTRACT["child"], kill=("hold",)),
               "extract": dataclasses.replace(CONTRACT["extract"], kill=("hold",)),
               "digest": dataclasses.replace(CONTRACT["lookup"], kill=()),
               "summary": dataclasses.replace(CONTRACT["title"], kill=("hold", "stopped"))}
    assert kill_problems(planted, STOP_NOT_RECORDED, NO_KILL_ONCE_STOPPED) == [
        "child: no backend module writes one, but it has kill points",
        "extract: killed at hold, but its entry asks for hold, stopped",
        "digest: no kill point",
        "summary: killed at hold, stopped, but its entry asks for hold, recorded, stopped"]
    assert kill_problems(CONTRACT, STOP_NOT_RECORDED, {**NO_KILL_ONCE_STOPPED, "lookup": "planted"}) == [
        "lookup: killed at hold, stopped, but its entry asks for hold",
        "lookup: NO_KILL_ONCE_STOPPED names it, but its Stop is recorded"]
    assert kill_problems(CONTRACT, (*STOP_NOT_RECORDED, "merge"), NO_KILL_ONCE_STOPPED) == [
        "merge: its Stop is not recorded, but NO_KILL_ONCE_STOPPED does not say so"]
