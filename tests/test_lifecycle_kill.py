# The rule this file is held to.
# What a kill case is for: it guards what the launch after a kill does with the run the kill left, by its entry's
# `restart`. It must fail when: (1) the run is started again where its variant does not start it, not started where it
# does, or started more than once; (2) a call or request recorded before the kill is made again (but where `differs`
# declares it), or one left to make is not made; (3) its effect, as its driver reads it, is applied twice or not at all,
# or is applied by a run its variant ends interrupted or cancelled; (4) the call that was out is not recorded once, as
# its dispatch says it, with an unknown charge, or its reservation is not settled once at its estimate; (5) a
# reservation is left open, or a cost is counted twice or lost, in the run's total or its project's; (6) a run is left
# recorded running and held by nothing once the launch is idle; (7) a Stop in its record is not honoured.
# Where the wrong behaviour must come from: from what only a launch after a kill does: Harness.recover; the start of
# Harness._background (its read of a Stop in the record, recovery rules 1 to 4); spending.settle_left_open;
# search.open_index's ending of left runs and request of fresh ones; a handler's read of its own record of work done
# (Zotero's `done`, a question asked or answered, a download recorded as started, a lookup's rebuilt list). Or from
# other code that the state a kill leaves makes behave differently than with no kill, when the finding shows that
# difference.
# Not a kill case's to tell: a change in a writer every run of the kind goes through (a call's receipt, the vector
# writer, a fetch from Zotero or a scholarly service, the gate's audit row, an ending's writes shared with Stop). Its
# own tests guard it; such a finding is recorded against them, naming the test that fails or is missing. How deeply an
# effect is read belongs to the shared drivers' follow-up. A kill at a point this module lists as not covered is a
# stated limit.
# How a case compares: with what the child recorded at the kill, or with the record's own sibling row, whole, wherever
# the record supplies the other side. With a literal only for what the contract or the specification fixes (a status,
# a reason, a count of calls). Never narrowed to chosen fields, never widened to a literal dictionary.

"""A launch killed by SIGKILL with a run of each kind unfinished, then the launch after it on the same folders (M3 G1d;
slice-1 spec 6.1, F11 and section 14: L6, and L2's recorded Stop).

A child process (tests/lifecycle_child.py) drives one kind's run through its driver (tests/lifecycle_drivers.py), with
the test doubles only and behind the network block, to one of its entry's kill points (tests/lifecycle_contract.py
`kill`), and kills itself there by SIGKILL. The test fails unless it ends by that signal within 60 s, having made no
Internet socket, connection or name lookup in its own Python process, and with no process of its session left (a
reading's child and sentinel, the stand-in helper). The app is then launched again on the same folders with the driver
as the child left it, as the shared scenarios' graceful restart is (tests/test_lifecycle_contract.py `launched`, its
watch on the writer included), and what the launch does with the run is checked against its entry's `restart`:
- interrupted: a turn reads interrupted, with no call at the launch, and its Continue is taken; an archive ends
  interrupted with no file under its name;
- rules: killed with its call out (hold), the call is made once more with the same body, two attempts, the one out
  recorded as its dispatch with an unknown charge and its reservation settled at its estimate, its effect applied once;
  killed at its terminal write with its step recorded (recorded), it finishes from the record with no call of any role;
- inputs: started again from its inputs, it ends once, in this launch, with its effect once, its question the one
  asked before the kill, its requests the work left (but a lookup killed once its first identifier has committed,
  which asks for that one again: its entry's L6 difference), and a paper that had a source key at the kill as it was in
  its details, its times written again, later, only by that declared repeat;
- fresh (the index): the run left ends interrupted, its project's rows are by passage and paper those at the kill,
  and one fresh run embeds the passages it left, each once, each marked embedded with one vector on its row that names
  it.
In each, once the launch's background work is idle, no reservation is open or outside a run, every run's settled cost
is its own settled reservations', the reservation of the step held at the kill is the row the child recorded but for
what settling it writes (its status, amount and basis read as below; its settled time not read) and, its call out at
the kill, settled at the estimate recorded, nothing is applied twice (a
paper, a version, a reading, a memory record), and no run is recorded running and held by nothing (the watch, after
each commit from the return of the launch's kick until its registry closes, and once more at the end).
test_killed_once_its_stop_is_answered: a kind whose Stop is recorded, killed once a Stop on its held run has been
answered without an error (its final writes failing, so its own end had not committed): the launch ends it cancelled,
researcher, with no call, nothing sent and nothing applied but what had committed before the Stop, its call out recorded
as its dispatch and settled at its estimate. NO_KILL_ONCE_STOPPED says why the other kinds have no such point, and every
entry but the unwritten child run's has its kill points (the census at the end). No gap is declared today (GAPS): an
archive's temporary file, which a kill leaves in its chosen folder, is removed by the launch that ends its run
interrupted (backups._remove_temporary), in a thread the app does not wait for and the case does.

What it does not prove: a kill at any other point (between a commit of a kind that commits as it goes and its next
request: its hold point follows that commit with the request out; an archive's published file; a lookup's or a
merge's write); a kill during the launch after, or twice in a row (tests/test_durability_kill.py kills a title run's
twice); the record a kill leaves on another file system than this Mac's local one. No case kills a run that was revoked
in its record. And these, each a writer every run of its kind goes through, guarded by its own tests:
- The index case reads that every passage has one vector on its row that names it, not the project the vector is filed
  under. The vector writer is the one every index run uses (`SearchIndex._store`); its own tests guard it.
- For a turn killed with its steps recorded, the case reads that each recorded call has one dispatch and one answered
  attempt that agree, as many as its settled reservations, with the two amounts. It does not read that the second pair
  is the judge's and not a copy of the answer's: receipts are written before the kill by the writer every call uses.
- The Zotero case reads how many requests the launch makes and that none names the item committed before the kill, not
  which of an item's requests they are: its items have no attachment and the fetch is the same for every import.
- The lookup case reads that each request of the launch wrote one outbound audit row, for its destination, in order,
  not the row's decision or project: the gate writes every outbound row.
Every ending of a background run now settles what the run left open (Harness._finish_background), so removing
recovery's own settlement (spending.settle_left_open at the launch) fails only the turn's hold case: for title, memory
and the citation check the reservation is settled either way before the launch is idle, and those cases no longer tell
recovery's settlement from the ending's.
A defect of the product is not signalled here: a reading killed with the app can leave its stopped sentinel for good
(backend/reading.py `_orphaned` and `_sentinel`: the reading's child exits at its stdin's end while the killed app is
taken down, before its process group is found orphaned with the stopped sentinel; page rendering and reference parsing
start the same child, not run here). Which way it goes depends on timing (on a busy machine the kernel's hangup often
ends both first), so the reading cases accept both: no process left, or exactly that sentinel (left()). A fix of the
defect needs a test of its own.
"""

import asyncio
import contextlib
import ctypes
import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

import lifecycle_drivers
from backend import reading
from backend.runs import STOP_NOT_RECORDED
from backend.search_index import digest
from lifecycle_contract import CONTRACT, NO_KILL_ONCE_STOPPED
from lifecycle_drivers import COST
from network_guard import allow_command
from scholia_app import background_idle, events
from test_archive_kill import removals_ended
from test_lifecycle_contract import (costs, driver_of, ended, estimated, held_or_finished, launched, read_status,
                                     record, reservation, rows, sent, through)
from test_local_helper import PIN, Fake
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
    (pid, parent, process group, stopped, command) for the test to fail on once its other checks have run. A process is
    taken for the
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
        child.left = [(pid, info.ppid, info.pgid, info.status == reading._SSTOP, command_of(pid)) for pid in left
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
    assert in_session(child.pid) == [], "the child's session outlived its cleanup"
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


async def calls_recorded(client, run_id):
    """The run's dispatches [(step, attempt, body)] and its attempt records [(step, attempt, outcome, charge,
    dispatched, body)], each in order: the fields a receipt fixes (recovery's record is read whole, cut_off)."""
    found = [(kind, json.loads(data)) for kind, data in await rows(
        client, "SELECT type, data FROM run_events WHERE run_id = ? AND type IN ('dispatch', 'model_attempt')"
                " ORDER BY seq", run_id)]
    return ([(d["step"], d["attempt"], d["body"]) for kind, d in found if kind == "dispatch"],
            [(d["step"], d["attempt"], d["outcome"], d.get("charge"), d.get("dispatched"), d.get("body"))
             for kind, d in found if kind == "model_attempt"])


def cut_off(dispatch):
    """Recovery's record of a call that was out at the kill: its dispatch event's own fields, whole, and its outcome,
    its unknown charge and that nothing says whether it went out; no field more or less."""
    return {**dispatch, "outcome": "interrupted", "dispatched": None, "charge": "unknown"}


async def cut_off_recorded(client, run_id):
    """(its dispatches, its attempts recorded interrupted), each event whole."""
    found = [(kind, json.loads(data)) for kind, data in await rows(
        client, "SELECT type, data FROM run_events WHERE run_id = ? AND type IN ('dispatch', 'model_attempt')"
                " ORDER BY seq", run_id)]
    return ([d for kind, d in found if kind == "dispatch"],
            [d for kind, d in found if kind == "model_attempt" and d["outcome"] == "interrupted"])


async def in_flight(client, run_id, held, retried):
    """The call out at the kill: its attempt recorded at the launch, by its dispatch, with an unknown charge, and its
    reservation settled at its estimate; retried, one call more in the next step, of the same body (the same source
    text), answered and recorded so. No other call or attempt is recorded."""
    dispatches, attempts = await calls_recorded(client, run_id)
    [(step, attempt, body), *after] = dispatches
    # The retry's step and attempt numbers and its body's hash mirror the recovery code (rule 3 calls again in the next
    # step, from the same inputs) on purpose: a change there is one this case should be made to see.
    assert after == ([(step + 1, 0, body)] if retried else [])
    [first, *_], cut = await cut_off_recorded(client, run_id)
    assert cut == [cut_off(first)]  # recovery's record of the call out, whole
    assert attempts[1:] == [(s, a, "ok", "reported", True, b) for s, a, b in after]  # then the retry's receipt
    assert await reservation(client, held) == await estimated(client, held)


async def answered(client, run_id, kind):
    """Each of the run's dispatches has one answered attempt, reported, that agrees with it (none was out at the
    kill), and its dispatches are as many as its settled reservations and, for a background run, its attempts
    counter. Which call each pair records is not read (the module's limits)."""
    dispatches, attempts = await calls_recorded(client, run_id)
    assert dispatches and attempts == [(s, a, "ok", "reported", True, b) for s, a, b in dispatches]
    [(counter,)] = await rows(client, "SELECT attempts FROM runs WHERE id = ?", run_id)
    [(settled,)] = await rows(client, "SELECT count(*) FROM budget_reservations WHERE run_id = ?"
                                      " AND status = 'settled'", run_id)
    assert len(dispatches) == settled == (counter if kind == "background" else settled)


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


async def whole(client, sql, *args):
    """The rows sql selects, each a dict by column."""
    def read(conn):
        cursor = conn.execute(sql, args)
        return [dict(zip([column[0] for column in cursor.description], row)) for row in cursor]
    return await asyncio.to_thread(client.state["db"].read, read)


SETTLING = ("status", "settled_usd", "basis", "settled_at")  # what settling a reservation writes in its row


async def nothing_left(client, marker, out):
    """Items 11 and 12, the launch's background work idle: no reservation open, the run's settled cost its
    reservations', the reservation of the step held at the kill the row the child recorded but for what settling
    writes (out, its call out at the kill: settled at the estimate the child recorded), nothing applied twice, and no
    run recorded running and held by nothing."""
    run_id, held = marker["run_id"], marker["held"]
    await background_idle(client)
    assert await rows(client, "SELECT id, run_id FROM budget_reservations WHERE status = 'open'") == []
    await costs(client, run_id)
    if held:
        before = marker["reserved"]
        [after] = await whole(client, "SELECT * FROM budget_reservations WHERE id = ?", held)
        assert {k: v for k, v in after.items() if k not in SETTLING} == {
            k: v for k, v in before.items() if k not in SETTLING}
        if out:
            assert (after["status"], after["basis"], after["settled_usd"]) == ("settled", "estimated",
                                                                                before["estimate_usd"])
    # Deletion keeps a project's spending with its run cleared, so a correct record after a deleted conversation or run
    # would fail this; no kill case deletes one.
    assert await rows(client, "SELECT id FROM budget_reservations WHERE run_id IS NULL OR run_id NOT IN"
                              " (SELECT id FROM runs)") == []  # no charge of a project that is no run's
    assert await rows(client, "SELECT id FROM runs r WHERE round(coalesce(settled_cost_usd, 0), 9) != round(coalesce(("
                              "SELECT sum(settled_usd) FROM budget_reservations b WHERE b.run_id = r.id"
                              " AND b.status = 'settled'), 0), 9)") == []  # every run's, not this one's alone
    assert await twice(client) == []
    registry = client.state["harness"].registry
    assert [run for (run,) in await rows(client, "SELECT id FROM runs WHERE status = 'running'")
            if not registry.is_active(run)] == []


def folder(path):
    """What is in a folder: (name, whether it is a regular file, its inode), by name."""
    return sorted((p.name, p.is_file() and not p.is_symlink(), p.lstat().st_ino) for p in path.iterdir())


async def interrupted(driver, client, watch, name, point, marker):
    """Item 5: a turn reads interrupted, with no call of any role at the launch, and its Continue is taken. Item 9: an
    archive ends interrupted, through its handler at the launch's kick, with no file under its name; what its folder
    holds once the removal that ending started is over (the app does not wait for it) is kept for left() while the app
    still runs too, so a removal at its shutdown is not taken for one at its launch."""
    run_id, held = marker["run_id"], marker["held"]
    await ended(client, run_id)
    assert await record(client, run_id) == [("interrupted", None)]
    assert await read_status(client, run_id) == "interrupted"
    if CONTRACT[name].kind != "turn":
        await through(client, watch, name, run_id)
        assert ".zip" not in await driver.effect(client, run_id)
        await asyncio.to_thread(removals_ended)
        driver.while_open = folder(driver.destination)
        return
    assert (driver.calls(client), len(client.provider.chats)) == (0, 0)
    assert await rows(client, "SELECT answer IS NULL, (SELECT count(*) FROM run_events WHERE run_id = ? AND type ="
                              " 'run_finished') FROM turns WHERE run_id = ?", run_id, run_id) == [(1, 1)]
    if point == "hold":
        await in_flight(client, run_id, held, retried=False)
    else:  # its steps recorded, each counted once, as reported: the answer's held reply, then its judge's
        await answered(client, run_id, "turn")
        assert await rows(client, "SELECT step_seq, basis, settled_usd FROM budget_reservations WHERE run_id = ?"
                                  " AND status = 'settled' ORDER BY step_seq", run_id) == [
            (0, "reported", COST), (1, "reported", driver.provider.cost)]
        assert await reservation(client, held) == [("settled", "reported", COST)]
    continued = await client.post(f"/api/runs/{run_id}/continue", json={})
    assert continued.status_code == 200, continued.text
    assert events(continued)[-1]["status"] == "succeeded"


async def rules(driver, client, watch, name, point, marker):
    """Item 6: killed with its call out, it is called once more with the same body, two attempts, the one out recorded
    with an unknown charge and settled at its estimate. Item 7: killed with its step recorded, it finishes from the
    record with no call. Either way it succeeds through its path with its effect applied once, and the launch makes no
    call of any other role."""
    run_id, held = marker["run_id"], marker["held"]
    await ended(client, run_id)
    assert await record(client, run_id) == [("succeeded", None)]
    assert plain(await driver.effect(client, run_id)) == plain(driver.applied)
    await through(client, watch, name, run_id)
    [(attempts,)] = await rows(client, "SELECT attempts FROM runs WHERE id = ?", run_id)
    spent = await rows(client, "SELECT status, basis, settled_usd FROM budget_reservations WHERE run_id = ?", run_id)
    if point == "hold":
        assert (driver.calls(client), len(client.provider.chats), attempts) == (1, 1, 2)
        await in_flight(client, run_id, held, retried=True)
        assert sorted(spent) == sorted([*await estimated(client, held), ("settled", "reported", COST)])
    else:
        assert (driver.calls(client), len(client.provider.chats), attempts) == (0, 0, 1)
        await answered(client, run_id, "background")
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
# OpenAlex request, whose answer the kill cut off, and Crossref's, by service and identifier, in order; the offer's
# download from its source once answered; the second Zotero item's record and attachments. A merge makes no request:
# its question, asked once, is in its effect.
AGAIN = {"extract": 1, "lookup": lifecycle_drivers.Lookup.ASKED, "model_offer": 1, "merge": None, "zotero_import": 2}


def asked(driver, client):
    """What it asked at the launch: a lookup's requests by service and path (which names the identifier), in order;
    another kind's count (sent)."""
    if isinstance(driver, lifecycle_drivers.Lookup):
        return [(host, path) for host, path, _ in client.provider.scholarly.requests]
    return sent(driver, client)


async def inputs(driver, client, watch, name, point, marker):
    """Item 8: started again from its inputs, it ends once in this launch (its terminal write is this launch's) with its
    effect once, and nothing done before the kill is done again: what it asks at the launch is the work left, once, an
    item Zotero's import committed before the kill is not asked for again, a paper resolved before the kill is as it
    was, and the question it answers is the one it was held at, asked once. A lookup killed once its first identifier
    has committed asks for that one again (its request, and its outbound audit row) and records its outcome again,
    its paper's details as they were and its resolved_at, updated_at and retraction_checked_at later, as its entry's
    L6 difference says (its driver's `relaunched`)."""
    run_id = marker["run_id"]
    let_go(driver, client, run_id)
    await ended(client, run_id)
    if isinstance(driver, lifecycle_drivers.Asked):
        assert await driver.replied()
        found = [(kind, json.loads(data)["ask_id"]) for kind, data in await rows(
            client, "SELECT type, data FROM run_events WHERE run_id = ? AND type IN ('ask', 'ask_answered')"
                    " ORDER BY seq", run_id)]
        assert found == [("ask", marker["ask"]), ("ask_answered", marker["ask"])]
    again, applied = AGAIN[name], driver.applied
    repeated = point == "committed" and "L6" in CONTRACT[name].differs
    if repeated:
        again, applied = driver.relaunched
    assert await record(client, run_id) == [("succeeded", None)]
    assert plain(await driver.effect(client, run_id)) == plain(applied)
    await through(client, watch, name, run_id)
    papers = await rows(client, "SELECT id, title, source_key, csl, retraction, resolved_at, updated_at,"
                                " retraction_checked_at FROM materials WHERE id IN (SELECT value FROM json_each(?))"
                                " ORDER BY id", json.dumps([paper for paper, *_ in marker["papers"]]))
    assert [(paper, title, key, json.loads(csl), retraction) for paper, title, key, csl, retraction, *_ in papers] == [
        (paper, title, key, json.loads(csl), retraction) for paper, title, key, csl, retraction, *_ in marker["papers"]]
    # its times: written again, later, by the declared repeat; else as they were
    assert all((now > then) if repeated else (now == then) for paper, before in zip(papers, marker["papers"])
               for now, then in zip(paper[5:], before[5:])), (papers, marker["papers"])
    # the offer's download, a task of its own that may ask its source after the run has ended: ended first
    if (download := getattr(client.state.get("local_helper"), "download", None)) is not None:
        await asyncio.wait({download.task}, timeout=10)
        assert download.task.done()
    assert asked(driver, client) == again
    if isinstance(driver, lifecycle_drivers.Lookup):  # each request's outbound audit row, in order
        assert [destination for (destination,) in await rows(
            client, "SELECT json_extract(data, '$.destination') FROM audit_log WHERE seq > ? AND event = 'outbound'"
                    " ORDER BY seq", marker["audit"])] == [f"https://{host}:443" for host, _ in again]
    if isinstance(driver, lifecycle_drivers.ZoteroImport):
        assert [path for _, path, _ in driver.zotero.requests if driver.KEYS[0] in path] == []
    if isinstance(driver, lifecycle_drivers.Offer):  # the model's own file, from the source answered
        assert driver.remote.sources == [PIN["sources"][driver.option]["url"]]


async def fresh(driver, client, watch, name, point, marker):
    """Item 10: the index run left ends interrupted, as its run_finished event says; its project's rows are then, by
    passage and paper, those the child saw at the kill; one fresh run sends the texts of the passages the left run had
    not embedded, each once (by their digests, as a multiset: two passages of the same text are two), in requests none
    of them empty; and every passage, the one embedded before the kill too, is marked embedded, exactly, with one
    vector on its row that names it (not the project the vector is filed under: the module's limits)."""
    run_id = marker["run_id"]
    await background_idle(client)
    [first, *after] = await rows(client, "SELECT id, status FROM runs WHERE workflow = 'index' AND project_id = ?"
                                         " ORDER BY rowid", driver.project)
    assert first == (run_id, "interrupted") and [status for _, status in after] == ["succeeded"]
    assert [json.loads(data)["status"] for (data,) in await rows(
        client, "SELECT data FROM run_events WHERE run_id = ? AND type = 'run_finished'", run_id)] == ["interrupted"]
    assert plain(await driver.effect(client, run_id)) == plain(driver.applied)
    stored = await asyncio.to_thread(client.state["index"]._read, lambda conn: conn.execute(
        "SELECT passage_id, embedded, digest, (SELECT group_concat(v.passage_id) FROM vec_passages v"
        " WHERE v.rowid = r.id), material_id FROM index_rows r WHERE project_id = ? AND kind != 'reference'"
        " ORDER BY id", (driver.project,)).fetchall())
    assert [(passage, embedded, vector) for passage, embedded, _, vector, _ in stored] == [
        (passage, 1, passage) for passage, *_ in stored]
    assert sorted((passage, paper) for passage, *_, paper in stored) == sorted(  # the kill's, none gone or new
        (passage, paper) for passage, paper, kind, _ in marker["rows"] if kind != "reference")
    left = {passage for passage, _, kind, embedded in marker["rows"] if kind != "reference" and embedded == 0}
    assert driver.remote.indexing and all(driver.remote.indexing)
    assert Counter(digest(text) for texts in driver.remote.indexing for text in texts) == Counter(
        mark for passage, _, mark, *_ in stored if passage in left)
    await through(client, watch, name, after[0][0])


RESTARTS = {"interrupted": interrupted, "rules": rules, "inputs": inputs, "fresh": fresh}


class TemporaryFileLeft(AssertionError):
    """Item 9: the archive's own temporary file, the one it was writing at the kill (its name and inode), a regular
    file and alone, left in its chosen folder once the launch has ended it interrupted and its removal is over, while
    the app runs or once it has closed."""


# Gaps, by (kind, kill point): each (the error it raises, why), a strict expected failure until it is closed, raised
# once the scenario's other checks have passed (left). None today: an archive's temporary file was one until the launch
# removed it.
GAPS = {}


def gap(case, *values):
    """values as a parameter, a strict expected failure where GAPS names its case."""
    found = GAPS.get(case)
    return pytest.param(*values, marks=pytest.mark.xfail(strict=True, raises=found[0], reason=found[1])) if found \
        else pytest.param(*values)


def the_sentinel(marker, path):
    """Whether what the child's session left is exactly the one process backend/reading.py's defect leaves: a reading's
    sentinel, alone, stopped, its parent launchd, its command the reading stub's, in the process group of a reading
    child that held, and not that child."""
    # The command by what follows its interpreter: ps names the file that runs, which is not sys.executable where the
    # interpreter starts another (a framework build's Python.app, as on the CI runners); what precedes it is one Python
    # interpreter's path all the same (python, python3, python3.13, or that build's Python), an executable file with no
    # argument beside it, as the stub is started ([sys.executable, the stub, ...]: tests/lifecycle_drivers.py Local)
    stub = f" {CHILD.with_name('reading_stub.py')} hold {path / 'held'}"
    readers = marker["readers"]

    def the_stub(command):
        interpreter = command[:-len(stub)] if command.endswith(stub) else ""
        return os.path.isfile(interpreter) and os.access(interpreter, os.X_OK) \
            and os.path.basename(interpreter).lower().rstrip("0123456789.") == "python"
    return [(ppid, pid not in readers and group in readers, stopped, the_stub(command))
            for pid, ppid, group, stopped, command in marker["left"]] == [(1, True, True, True)]


def left(marker, driver, path):
    """Last in each scenario: nothing the child started outlived it, and nothing is left in an archive's folder, while
    the app ran or once it had closed; the archive's own temporary file left there raises its own error."""
    # A reading killed with the app can leave its stopped sentinel (backend/reading.py `_orphaned`, `_sentinel`; the
    # module's limits): whether it does depends on timing, so that one process is accepted as well as none, and child_of
    # has ended it. A fix of that defect needs its own test: this one does not signal it.
    assert marker["left"] == [] or the_sentinel(marker, path), (
        f"left once the child was killed (pid, parent, group, stopped, command): {marker['left']};"
        f" the readings' children: {marker['readers']}")
    if not CONTRACT[driver.workflow].effect_outside:
        return
    [[name, inode]] = marker["files"]  # the temporary file the archive was writing at the kill, by name and inode
    assert name == f".scholia-{marker['run_id']}.zip.tmp", name  # backups._temporary_name: named after its run
    seen = [driver.while_open, folder(driver.destination)]
    assert all(found in ([], [(name, True, inode)]) for found in seen), (seen, marker["files"])
    if any(seen):
        raise TemporaryFileLeft(seen)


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
        await nothing_left(client, marker, point != "recorded")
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
    of its call out (by its dispatch, its charge unknown) and its end (cancelled), and no audit row of a request off
    this Mac (one refused by its dispatch check would write one)."""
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
        # recovery's record of its call out is its dispatch, whole (cut_off); the ending fixes its status only
        written = [(kind, data if kind != "run_finished" else {"status": data["status"]})
                   for kind, data in [(kind, json.loads(data)) for kind, data in await rows(
                       client, "SELECT type, data FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq", run_id,
                       at_kill["seq"])]]
        out = [json.loads(data) for (data,) in await rows(
            client, "SELECT data FROM run_events WHERE run_id = ? AND type = 'dispatch' ORDER BY seq", run_id)]
        assert written == [*[("model_attempt", cut_off(call)) for call in out],
                           ("run_finished", {"status": "cancelled"})]
        assert len(out) == bool(held)
        # the index runs a launch asks for (a memory record's embedding) call the helper on this Mac: not this run
        assert await rows(client, "SELECT event, data FROM audit_log WHERE seq > ? AND (event != 'outbound' OR"
                                  " json_extract(data, '$.kind') != 'local_helper')", at_kill["audit"]) == []
        await through(client, watch, name, run_id)
        await nothing_left(client, marker, True)
    held_or_finished(watches)
    left(marker, driver, tmp_path)


@pytest.mark.parametrize("name", ["extract", "index"])
def test_a_child_past_its_timeout_is_killed_and_leaves_no_process(name, tmp_path):
    """A child whose point never comes (never: it stays at its hold point, a reading's child and its sentinel held with
    it for extract, the stand-in helper running for index) is killed once its wait times out, and no process of its
    outlives child_of; then, as in every scenario, none needed killing there but the sentinel a reading may leave
    (left())."""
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
    left({**json.loads((tmp_path / "point.json").read_text()), "left": child.left}, driver_of(name), tmp_path)


def kill_problems(contract, unrecorded, unstopped, drivers):
    """Item 13: every entry but the unwritten child run's has its kill points: its hold point; past its first commit
    where its driver offers that hold (a kind that commits as it goes); a run that calls a model, its recorded step too;
    and once a Stop is answered, but where unstopped (NO_KILL_ONCE_STOPPED) says why not, with a reason, which it says
    for exactly the kinds whose Stop is not recorded: the turn, and unrecorded (STOP_NOT_RECORDED)."""
    problems = []
    for name, entry in contract.items():
        if "writer" in entry.differs:
            problems += [f"{name}: no backend module writes one, but it has kill points"] if entry.kill else []
            continue
        model = entry.kind == "turn" or entry.path == ("_finish_background",)
        wanted = ["hold", *(["committed"] if "committed" in getattr(drivers, entry.driver).holds else []),
                  *(["recorded"] if model else []), *([] if name in unstopped else ["stopped"])]
        if not entry.kill:
            problems.append(f"{name}: no kill point")
        elif sorted(entry.kill) != sorted(wanted):
            problems.append(f"{name}: killed at {', '.join(entry.kill)}, but its entry asks for {', '.join(wanted)}")
    never = {name for name, entry in contract.items() if entry.kind == "turn" or name in unrecorded}
    return problems + [f"{name}: NO_KILL_ONCE_STOPPED gives no reason" for name, reason in unstopped.items()
                       if not reason.strip()] + \
        [f"{name}: NO_KILL_ONCE_STOPPED names it, but its Stop is recorded"
         for name in sorted(set(unstopped) - never)] + \
        [f"{name}: its Stop is not recorded, but NO_KILL_ONCE_STOPPED does not say so"
         for name in sorted(never - set(unstopped))]


def test_what_a_reading_leaves_is_its_sentinel_only_where_a_python_interpreter_runs_the_stub(tmp_path):
    """the_sentinel takes the stub's command under sys.executable or a framework build's Python, not under another
    program, nor under a Python a shell was given; left() names the readings' children when it fails."""
    stub = f"{CHILD.with_name('reading_stub.py')} hold {tmp_path / 'held'}"

    def marker(command):  # a sentinel (pid 8) in the group of a reading's child (7) that held, left to launchd
        return {"readers": [7], "left": [(8, 1, 7, True, command)]}
    framework = tmp_path / "Python.app" / "Contents" / "MacOS" / "Python"  # as CI's ps names it, an executable here
    framework.parent.mkdir(parents=True)
    framework.write_bytes(b"")
    framework.chmod(0o755)
    assert the_sentinel(marker(f"{sys.executable} {stub}"), tmp_path)
    assert the_sentinel(marker(f"{framework} {stub}"), tmp_path)
    assert not the_sentinel(marker(f"/bin/sh {stub}"), tmp_path)
    assert not the_sentinel(marker(f"/bin/sh {sys.executable} {stub}"), tmp_path)
    with pytest.raises(AssertionError, match=r"the readings' children: \[7\]"):
        left(marker(f"/bin/sh {stub}"), None, tmp_path)


def test_every_entry_but_the_unwritten_child_run_has_its_kill_points():
    assert kill_problems(CONTRACT, STOP_NOT_RECORDED, NO_KILL_ONCE_STOPPED, lifecycle_drivers) == []


def test_planted_a_kind_without_its_kill_points_or_a_wrong_reason_for_none_fails():
    planted = {**CONTRACT, "child": dataclasses.replace(CONTRACT["child"], kill=("hold",)),
               "extract": dataclasses.replace(CONTRACT["extract"], kill=("hold",)),
               "lookup": dataclasses.replace(CONTRACT["lookup"], kill=("hold", "stopped")),
               "digest": dataclasses.replace(CONTRACT["merge"], kill=()),
               "summary": dataclasses.replace(CONTRACT["title"], kill=("hold", "stopped"))}
    assert kill_problems(planted, STOP_NOT_RECORDED, NO_KILL_ONCE_STOPPED, lifecycle_drivers) == [
        "child: no backend module writes one, but it has kill points",
        "extract: killed at hold, but its entry asks for hold, stopped",
        "lookup: killed at hold, stopped, but its entry asks for hold, committed, stopped",
        "digest: no kill point",
        "summary: killed at hold, stopped, but its entry asks for hold, recorded, stopped"]
    assert kill_problems(CONTRACT, STOP_NOT_RECORDED, {**NO_KILL_ONCE_STOPPED, "merge": "planted"},
                         lifecycle_drivers) == [
        "merge: killed at hold, stopped, but its entry asks for hold",
        "merge: NO_KILL_ONCE_STOPPED names it, but its Stop is recorded"]
    assert kill_problems(CONTRACT, (*STOP_NOT_RECORDED, "merge"), NO_KILL_ONCE_STOPPED, lifecycle_drivers) == [
        "merge: its Stop is not recorded, but NO_KILL_ONCE_STOPPED does not say so"]
    assert kill_problems(CONTRACT, STOP_NOT_RECORDED, {**NO_KILL_ONCE_STOPPED, "index": " "}, lifecycle_drivers) == [
        "index: NO_KILL_ONCE_STOPPED gives no reason"]
