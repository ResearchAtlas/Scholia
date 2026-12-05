"""The run-lifecycle contract's shared scenarios (M3 G1b; slice-1 spec 6.1, F11, sections 10 and 14): each runs over
every entry of tests/lifecycle_contract.py that has a driver (tests/lifecycle_drivers.py), its test id naming the
scenario and the kind, with the owner or the case where there are several. Each driver holds its run at the model reply,
where the run must read running where it is shown (L1: the conversation for a turn, the background-run list for others).

In every scenario, from the creation of each launch's harness, a watch on the writer thread records which terminal path
wrote each run's final record (L8), and, once the launch's kick of background runs has returned, checks after each
committed write that every run recorded running is held here or finished (L1: else it reads interrupted). Before the
kick the app serves no request, so nothing reads a run's status (see the note at the end). A run found unheld fails the
scenario at its end, after the scenario's own checks, as Unheld, naming the run and its workflow. A run's effect (its
driver's `effect`) includes what it records of applying it, and, for a turn, each answer its stream showed. The
scenarios:
- test_success: released, it ends succeeded through a path its entry names with one run_finished event, its effect
  applied once, its call settled at the reported cost, no reservation left open, its settled cost its reservations'
  (L7, L8);
- test_stop: Stop while its call is out (sent), or once its step is reserved and before it is sent (unsent): cancelled,
  researcher, no effect, no request after; the sent call settled once at its estimate, the unsent step released; a
  second Stop, a kick and a graceful restart start nothing and change no run or reservation (L2, L7);
- test_stop_after_commit: a Stop that lands once its final record has committed, the run still held: it keeps its
  result and the reply says succeeded (L2);
- test_delete_owner: each declared owner, and each record in its scope, deleted through the API while it is held: no
  request after, no effect, nothing deleted recreated; it ends cancelled, revoked, or went with its owner; its spending
  stays in the project with the deleted links cleared, its call settled once, or goes with the project (L3, L7);
- test_tighten, test_lock: Local only, or the review lock, while it is held: cancelled, revoked, no effect (L4);
- test_late_result: the reply arrives after a deletion committed whose stop had not reached the run (the deletion
  written in the record alone): it applies nothing and keeps its reported cost, once, or recreates nothing of a deleted
  project; and the reply arrives after its currency mark changed (the title renamed, the citation's sentence changed):
  it applies nothing. A kind whose driver declares no mark carries none of MARKS in its inputs, and its reply applies
  (L5). test_late_result_without_citations: the same for an answer that cites nothing, so no judge call is refused
  first and the late reply reaches the answer's commit;
- test_finished_never_reruns: a run that succeeded makes no request after a graceful restart (6.1 recovery rule 1);
- test_cancel_before_the_kick: a Cancel of a title or memory run once the answer's commit has recorded it and before its
  task exists (G1f): it reads running, the reply is cancelling, and it ends cancelled, researcher, with nothing sent,
  whether it then starts or the app closes first (shutdown waits for its cancelled record), never starting later;
- test_between_the_commit_and_the_start: the same moment, the turn waiting on the event loop so another write can
  commit: its conversation deleted, a tightening, the review lock, or its project's budget lowered (G1f).

What they do not prove:
- a crash: only a graceful restart, once the records are final (G1d kills a launch); nor local work's kinds (G1c), nor
  L9 (S1-25);
- a Stop, deletion or tightening at any point but the model reply (and, for Stop, the reserved step before it and the
  final commit; for title and memory runs, a Cancel, a deletion, a tightening, the review lock or a lowered budget
  between the answer's commit and the run's start too), or a project tightened to Private;
- runs of several steps or batches: one answer step and its judge, one title, one extraction, one check batch;
- the agent's scope through a compaction summary (summary_memory): its memory owner is a record the request recalled,
  revoked through memory_ids (tests/test_compaction.py covers summaries);
- the title and memory runs an agent's or a citation check's answer would commit: their conversations are titled and
  their projects have memory off, but for the agent's memory owner, whose answer never commits;
- whether a deleted project's run was stopped at once: the project's deletion takes the run, its reservations and the
  project, and a reply that arrives then is dropped, so a deletion that stopped nothing ends the same;
- a citation's sentence changed by the app: no request changes one in place, so the scenario writes it;
- an effect applied twice where the second leaves nothing the first did not: the citation check's verdict written twice
  leaves the same row, and an extraction applied twice whose memory_proposed event counts the first application finds
  its record a duplicate and writes nothing; neither records anything a single application does not;
- other runs at a restart: a launch may start local work it is asked for (an index run embedding a memory record), so
  a run new at the restart is allowed if it sends nothing.
The watch reads the registry from the writer thread while the event loop may change it; it sees a run left unheld only
at the next commit, checks nothing until the launch's kick has returned, and stops at the app's shutdown, which leaves
runs running for the next launch by design. Before the kick: at a relaunch, search.open_index records the index runs a
project needs (here, to embed the memory record a driver wrote) unheld, and the kick at the end of the launch holds
them; no request is served in between. A restore's start (backend/app.py start(db, kick=False)) records them the same
way and kicks only once the restore has committed, and the app refuses requests (503 restoring, backend/backups.py Gate)
until then, so nothing reads them unheld there either; that path is not driven here (G1c's index kind).
"""

import asyncio
import contextlib
import threading

import pytest

import lifecycle_drivers
from backend import governance
from backend.runs import Harness
from backend.db.deletion import KINDS
from lifecycle_contract import CONTRACT
from lifecycle_drivers import COST
from scholia_app import background_idle
from test_detached_tail import paused_after_the_answers_commit, wait_for as until
from test_memory import set_project

pytestmark = pytest.mark.asyncio
DRIVEN = [name for name, entry in CONTRACT.items() if entry.driver]
# A record in a run's scope, by the input key that names it, as the owner a driver deletes. A summary's records are
# memory records in the request's context; the driver's is recalled (memory_ids).
RECORD_OWNERS = {"material_ids": "paper", "memory_ids": "memory", "summary_memory": "memory"}
# Currency marks a run's inputs carry: a title's title_rev; a citation check's pairs (each pair's sentence hash and
# passage); M3's base_rev and section_hash.
MARKS = ("title_rev", "pairs", "base_rev", "section_hash")
WENT_WITH = ("project", "conversation", "source_turn")  # owners whose deletion takes the run's row with it


class Unheld(AssertionError):
    """L1: a run recorded running after a commit, neither held here nor finished: it reads interrupted."""


def owner_names(entry):
    """Its declared owners, then an owner for each record in its scope."""
    return list(dict.fromkeys([*entry.owners, *(RECORD_OWNERS[key] for key in entry.records)]))


OWNERS = [(name, owner) for name in DRIVEN for owner in owner_names(CONTRACT[name])]


class Watch:
    """A harness's writer, watched: after each commit from the return of the launch's kick until the app shuts down, the
    runs recorded running that are neither held nor finished (`unheld`: {run id: its workflow}); each run's terminal
    path (`paths`, written in transactions that committed); and, once `pause` names a query, the writer waits after the
    first commit after which it finds a run (`found`) until `go` is set."""

    def __init__(self, harness):
        db, registry = harness.db, harness.registry
        self.registry, self.unheld, self.paths, self.pause, self.found = registry, {}, {}, None, None
        self.kicked = False  # set once the launch's kick has returned, its runs held

        async def kick(_real=harness.kick_background):
            await _real()
            self.kicked = True
        harness.kick_background = kick
        self.paused, self.go = threading.Event(), threading.Event()
        written = []  # (run id, path) in the transaction under way
        real = db._transaction

        def transaction(fn, committed=None):
            written.clear()
            result = real(fn, committed)  # committed, and its `committed` called
            for run_id, path in written:
                self.paths.setdefault(run_id, []).append(path)
            conn = db._conn
            if self.kicked and not registry.closed:  # no request is served before the kick, nor after the shutdown
                for run_id, run in conn.execute("SELECT id, workflow FROM runs WHERE status = 'running'").fetchall():
                    if not registry.is_active(run_id) and run_id not in registry.finished:
                        self.unheld.setdefault(run_id, run)
            if self.pause is not None and (row := conn.execute(self.pause).fetchone()) is not None:
                self.pause, self.found = None, row[0]
                self.paused.set()
                self.go.wait(30)
            return result
        db._transaction = transaction

        def status(conn, run_id):
            row = conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
            return row and row[0]

        for name in ("_commit_answer", "_finish_turn", "_finish_background", "_finish_local"):
            def path(conn, run, *args, _real=getattr(harness, name), _name=name, **kwargs):
                run_id = run if isinstance(run, str) else run.run_id
                before = status(conn, run_id)
                result = _real(conn, run, *args, **kwargs)
                if before == "running" and status(conn, run_id) not in (None, "running"):
                    written.append((run_id, _name))
                return result
            setattr(harness, name, path)

    async def paused_at(self):
        """The run the paused query found, once the writer waits."""
        assert await asyncio.to_thread(self.paused.wait, 10), "the writer never paused"
        return self.found


def held_or_finished(watches):
    """Item 2, last in each scenario."""
    unheld = {run_id: workflow for watch in watches for run_id, workflow in watch.unheld.items()}
    if unheld:
        raise Unheld("recorded running after a commit, neither held nor finished, so it reads interrupted: "
                     + ", ".join(f"run {run_id} ({workflow})" for run_id, workflow in unheld.items()))


@contextlib.asynccontextmanager
async def launched(driver, tmp_path, watches, again=False):
    """The driver's app, its harness watched from its creation, before the launch's recovery and kick."""
    def watched(harness, *args, **kwargs):
        created(harness, *args, **kwargs)
        watches.append(Watch(harness))
    created, Harness.__init__ = Harness.__init__, watched
    try:
        async with driver.app(tmp_path, again) as client:
            Harness.__init__ = created
            assert watches[-1].registry is client.state["harness"].registry  # this launch's own
            try:
                yield client, watches[-1]
                if (stream := getattr(driver, "stream", None)) is not None:  # a turn's response, ended with its turn
                    await stream
            finally:
                watches[-1].go.set()  # a scenario that failed with the writer paused does not keep it waiting
    finally:
        Harness.__init__ = created


def driver_of(name):
    return getattr(lifecycle_drivers, CONTRACT[name].driver)()


async def rows(client, sql, *args):
    return await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(sql, args).fetchall())


async def read_status(client, run_id):
    """How the run reads where it is shown: a turn in its conversation, other runs in the background-run list."""
    [(kind, conversation)] = await rows(client, "SELECT kind, conversation_id FROM runs WHERE id = ?", run_id)
    if kind == "turn":
        turns = (await client.get(f"/api/conversations/{conversation}")).json()["turns"]
        return next(turn["status"] for turn in turns if turn["run_id"] == run_id)
    [listed] = (await client.get("/api/activity", params={"run_id": run_id})).json()["runs"]
    return listed["status"]


async def step_reservation(client, run_id):
    """The reservation of the run's latest step."""
    [(reservation,)] = await rows(client, "SELECT json_extract(data, '$.reservation_id') FROM run_events WHERE run_id = ?"
                                          " AND type = 'step_started' ORDER BY seq DESC LIMIT 1", run_id)
    return reservation


async def held_run(driver, client):
    """The run, held at its model reply, and the reservation of the step held there. Item 16: it reads running."""
    run_id = await driver.start(client)
    assert await read_status(client, run_id) == "running"
    return run_id, await step_reservation(client, run_id)


async def ended(client, run_id):
    """Once the run is held here no more and no background work is left."""
    harness = client.state["harness"]
    await until(lambda: not harness.registry.is_active(run_id))
    await background_idle(client)


async def record(client, run_id):
    return await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id)


async def reservation(client, reservation_id):
    return await rows(client, "SELECT status, basis, settled_usd FROM budget_reservations WHERE id = ?", reservation_id)


async def estimated(client, reservation_id):
    """A sent call cut off in flight: settled at its estimate."""
    [(estimate,)] = await rows(client, "SELECT estimate_usd FROM budget_reservations WHERE id = ?", reservation_id)
    return [("settled", "estimated", estimate)]


async def costs(client, run_id):
    """L7: none of the run's reservations is open, and its settled cost is the sum of theirs."""
    found = await rows(client, "SELECT status, settled_usd FROM budget_reservations WHERE run_id = ?", run_id)
    assert found and all(status in ("settled", "released") for status, _ in found), found
    [(cost,)] = await rows(client, "SELECT settled_cost_usd FROM runs WHERE id = ?", run_id)
    assert cost == pytest.approx(sum(usd for status, usd in found if status == "settled")), (cost, found)


async def through(client, watch, name, run_id):
    """Items 17 and L8: its final record was written once, through a terminal path its entry names, with one
    run_finished event."""
    paths = watch.paths.get(run_id, [])
    assert len(paths) == 1 and paths[0] in CONTRACT[name].path, (name, paths)
    assert await rows(client, "SELECT count(*) FROM run_events WHERE run_id = ? AND type = 'run_finished'", run_id) == [
        (1,)]


async def snapshot(client):
    return (await rows(client, "SELECT id, workflow, status, cancel_reason, attempts, settled_cost_usd FROM runs"),
            await rows(client, "SELECT id, status, basis, settled_usd FROM budget_reservations"))


async def unchanged(client, before):
    """No run or reservation changed; a run new since sends nothing (local work a launch may ask for)."""
    runs, reservations = await snapshot(client)
    assert set(before[0]) <= set(runs), set(before[0]) - set(runs)
    assert [run for run in set(runs) - set(before[0]) if run[1] not in governance.UNSENT_WORKFLOWS] == []
    assert sorted(reservations) == sorted(before[1])


@pytest.mark.parametrize("name", DRIVEN)
async def test_success(name, tmp_path):
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client)
        run_id, held = await held_run(driver, client)
        assert await driver.effect(client, run_id) == []
        driver.release()
        await ended(client, run_id)
        assert await record(client, run_id) == [("succeeded", None)]
        assert await read_status(client, run_id) == "succeeded"
        assert await driver.effect(client, run_id) == driver.applied
        assert await reservation(client, held) == [("settled", "reported", COST)]
        await costs(client, run_id)
        await through(client, watch, name, run_id)
    held_or_finished(watches)


@pytest.mark.parametrize("when", ["sent", "unsent"])
@pytest.mark.parametrize("name", DRIVEN)
async def test_stop(name, when, tmp_path):
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        if when == "sent":
            run_id, held = await held_run(driver, client)
            stop = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
        else:  # the writer waits once the run's first step is reserved, before its request is sent
            watch.pause = (f"SELECT id FROM runs WHERE workflow = '{driver.workflow}' AND status = 'running' AND id IN"
                           " (SELECT run_id FROM budget_reservations WHERE status = 'open')")
            starting = asyncio.create_task(driver.start(client))
            run_id = await watch.paused_at()
            held = await step_reservation(client, run_id)
            stop = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
            await until(lambda: harness.registry.runs[run_id].cancel_requested.is_set())
            watch.go.set()
        sent = driver.calls(client)
        assert (await stop).json() == {"run_id": run_id, "status": "cancelled"}
        driver.release()
        await ended(client, run_id)
        if when == "unsent":
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        assert driver.calls(client) == sent  # no request after the Stop
        assert await driver.effect(client, run_id) == []
        # Item 8: the sent call settled once, at its estimate; an unsent step released
        assert await reservation(client, held) == (await estimated(client, held) if when == "sent" else
                                                   [("released", None, None)])
        await costs(client, run_id)
        await through(client, watch, name, run_id)
        before = await snapshot(client)
        assert (await client.post(f"/api/runs/{run_id}/cancel")).json() == {"run_id": run_id, "status": "cancelled"}
        await harness.kick_background()
        await background_idle(client)
        assert driver.calls(client) == sent
        await unchanged(client, before)
    async with launched(driver, tmp_path, watches, again=True) as (client, watch):
        await background_idle(client)
        assert driver.calls(client) == 0
        await unchanged(client, before)
    held_or_finished(watches)


@pytest.mark.parametrize("name", DRIVEN)
async def test_stop_after_commit(name, tmp_path):
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        watch.pause = f"SELECT id FROM runs WHERE id = '{run_id}' AND status != 'running'"
        driver.release()
        await watch.paused_at()  # its final record has committed; it is still held
        assert harness.registry.is_active(run_id)
        stop = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
        await until(lambda: harness.registry.runs[run_id].cancel_requested.is_set())
        watch.go.set()
        assert (await stop).json() == {"run_id": run_id, "status": "succeeded"}  # the reply says how it ended
        await ended(client, run_id)
        assert await record(client, run_id) == [("succeeded", None)]
        assert await driver.effect(client, run_id) == driver.applied
        await costs(client, run_id)
        await through(client, watch, name, run_id)
    held_or_finished(watches)


async def gone(client, owner):
    table, _ = KINDS[owner.kind]
    return await rows(client, f"SELECT count(*) FROM {table} WHERE id = ?", owner.object_id) == [(0,)]


@pytest.mark.parametrize("name, owner", OWNERS)
async def test_delete_owner(name, owner, tmp_path):
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client, owner)
        run_id, held = await held_run(driver, client)
        owners = driver.owners(client)
        assert list(owners) == owner_names(CONTRACT[name])  # the driver deletes each declared owner
        project = driver.project
        spent = [r for (r,) in await rows(client, "SELECT id FROM budget_reservations WHERE run_id = ?", run_id)]
        before = driver.calls(client)
        await owners[owner]()
        driver.release()
        await ended(client, run_id)
        assert driver.calls(client) == before  # nothing more sent
        assert await driver.effect(client, run_id) == []
        assert await gone(client, owners[owner])  # not recreated
        found = await record(client, run_id)
        if found:
            assert found == [("cancelled", "revoked")]
            await costs(client, run_id)
            await through(client, watch, name, run_id)
        else:
            assert owner in WENT_WITH
        if owner == "project":  # its spending goes with it, and nothing of it is recreated
            assert await rows(client, "SELECT count(*) FROM budget_reservations WHERE project_id = ?", project) == [(0,)]
            assert await rows(client, "SELECT count(*) FROM runs WHERE project_id = ?", project) == [(0,)]
        else:  # its spending stays in the project, its links to what was deleted cleared, settled once
            kept = await rows(client, "SELECT id, project_id, run_id IS NULL, paying_conversation_id IS NULL"
                                      f" FROM budget_reservations WHERE id IN ({', '.join('?' * len(spent))})", *spent)
            # a turn pays from its conversation; detached work from the project only
            unpaid = CONTRACT[name].kind != "turn" or await gone(client, owners["conversation"])
            assert sorted(kept) == sorted((r, project, not found, unpaid) for r in spent)
            assert await reservation(client, held) == await estimated(client, held)
    held_or_finished(watches)


async def tightened(name, tmp_path, change):
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client)
        run_id, held = await held_run(driver, client)
        before = driver.calls(client)
        response = await change(client, driver.project)
        assert response.status_code == 200, response.text
        driver.release()
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", "revoked")]
        assert driver.calls(client) == before
        assert await driver.effect(client, run_id) == []
        assert await reservation(client, held) == await estimated(client, held)
        await costs(client, run_id)
        await through(client, watch, name, run_id)
    held_or_finished(watches)


@pytest.mark.parametrize("name", DRIVEN)
async def test_tighten(name, tmp_path):
    await tightened(name, tmp_path, lambda client, project: client.post(
        f"/api/projects/{project}/sensitivity", json={"level": "local_only"}))


@pytest.mark.parametrize("name", DRIVEN)
async def test_lock(name, tmp_path):
    await tightened(name, tmp_path, lambda client, project: client.post(
        f"/api/projects/{project}/review-lock", json={"locked": True, "venue": "apa"}))


@pytest.mark.parametrize("name, case", OWNERS + [(name, "mark") for name in DRIVEN])
async def test_late_result(name, case, tmp_path):
    await late(driver_of(name), name, case, tmp_path)


@pytest.mark.parametrize("name, case", [("agent", owner) for owner in owner_names(CONTRACT["agent"])])
async def test_late_result_without_citations(name, case, tmp_path):
    """An answer that cites nothing calls no judge, whose dispatch check would refuse first: the late reply reaches the
    answer's commit (Harness._commit_answer), which must apply nothing."""
    driver = driver_of(name)
    driver.answer = lifecycle_drivers.UNCITED
    await late(driver, name, case, tmp_path)


async def late(driver, name, case, tmp_path):
    watches = []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client, None if case == "mark" else case)
        run_id, held = await held_run(driver, client)
        project = driver.project
        before = driver.calls(client)
        if case == "mark" and driver.changed is None:  # the driver declares none: the inputs carry none
            [(inputs,)] = await rows(client, "SELECT inputs FROM runs WHERE id = ?", run_id)
            assert [mark for mark in MARKS if f'"{mark}"' in inputs] == []
            driver.release()
            await ended(client, run_id)
            assert await driver.effect(client, run_id) == driver.applied  # nothing to tell it is stale: it applies
        elif case == "mark":
            await driver.changed(client)
            driver.release()
            await ended(client, run_id)
            assert await driver.effect(client, run_id) == []
            assert await reservation(client, held) == [("settled", "reported", COST)]
            await through(client, watch, name, run_id)
        else:
            assert run_id in await driver.owners(client)[case](revoke=False)  # revoked, or deleted, in the record
            driver.release()
            await ended(client, run_id)
            assert driver.calls(client) == before  # nothing more sent
            assert await driver.effect(client, run_id) == []
            found = await record(client, run_id)
            assert found == [("cancelled", "revoked")] or not found and case in WENT_WITH
            if case == "project":  # the late usage recreates nothing
                assert await reservation(client, held) == []
                assert await rows(client, "SELECT count(*) FROM budget_reservations WHERE project_id = ?",
                                  project) == [(0,)]
            else:  # its reported cost, kept once
                assert await reservation(client, held) == [("settled", "reported", COST)]
                if found:
                    await costs(client, run_id)
                    await through(client, watch, name, run_id)
    held_or_finished(watches)


@pytest.mark.parametrize("name", DRIVEN)
async def test_finished_never_reruns(name, tmp_path):
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        driver.release()
        await ended(client, run_id)
        assert await record(client, run_id) == [("succeeded", None)]
        before = await snapshot(client)
    async with launched(driver, tmp_path, watches, again=True) as (client, watch):
        await background_idle(client)
        assert driver.calls(client) == 0
        await unchanged(client, before)
    held_or_finished(watches)


@pytest.mark.parametrize("then", ["start", "close"])
@pytest.mark.parametrize("name", ["title", "memory"])
async def test_cancel_before_the_kick(name, then, tmp_path):
    """A Cancel in the background-run list once the answer's commit has recorded the run and before its task exists (the
    writer waits after that commit): L1, it reads running; the reply is cancelling, its task still to come
    (Harness.cancel); L2, it ends cancelled, researcher, with no request, attempt, reservation or effect, and an
    extraction's turn shows skipped; it never starts at a later kick, resume or launch. Either its task then starts, or
    the app closes first: its task, started while the app closes, writes its cancelled record, and shutdown waits for
    that write before it returns."""
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        before = driver.calls(client)
        watch.pause = f"SELECT id FROM runs WHERE workflow = '{name}' AND status = 'running'"
        starting = asyncio.create_task(driver.start(client))
        run_id = await watch.paused_at()  # recorded by the answer's commit; its task is still to come
        assert await read_status(client, run_id) == "running"
        assert (await client.post(f"/api/runs/{run_id}/cancel")).json() == {"run_id": run_id, "status": "cancelling"}
        if then == "close":
            reached, written, finish = threading.Event(), threading.Event(), harness._finish_background

            def paused(conn, active, *args, **kwargs):  # its terminal write waits until `written`
                if active.run_id == run_id:
                    reached.set()
                    assert written.wait(10)
                return finish(conn, active, *args, **kwargs)
            harness._finish_background = paused
            closing = asyncio.create_task(harness.shutdown())
            await until(lambda: harness.registry.closed)
        watch.go.set()
        if then == "close":
            assert await asyncio.to_thread(reached.wait, 10), "its cancelled record was not written as the app closed"
            assert not closing.done()  # shutdown waits for that write
            written.set()
            assert await closing == 0
            assert await record(client, run_id) == [("cancelled", "researcher")]  # before the database could close
            await harness.resume()
        await until(lambda: not any(active.kind == "turn" for active in list(harness.registry.runs.values())))
        await background_idle(client)
        await harness.kick_background()
        await background_idle(client)
        starting.cancel()  # its request never comes once the run is stopped
        await asyncio.gather(starting, return_exceptions=True)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        assert driver.calls(client) == before
        assert await driver.effect(client, run_id) == []
        assert await rows(client, "SELECT attempts, (SELECT count(*) FROM budget_reservations WHERE run_id = runs.id)"
                                  " FROM runs WHERE id = ?", run_id) == [(0, 0)]
        if name == "memory":
            assert await rows(client, "SELECT memory_status FROM turns WHERE run_id = (SELECT source_turn_id FROM runs"
                                      " WHERE id = ?)", run_id) == [("skipped",)]
        await through(client, watch, name, run_id)
    async with launched(driver, tmp_path, watches, again=True) as (client, watch):
        await background_idle(client)
        assert driver.calls(client) == 0
        assert await record(client, run_id) == [("cancelled", "researcher")]
    held_or_finished(watches)


@pytest.mark.parametrize("event", ["delete", "tighten", "lock", "budget"])
@pytest.mark.parametrize("name", ["title", "memory"])
async def test_between_the_commit_and_the_start(name, event, tmp_path):
    """Once the answer's commit has recorded the run and before its task exists, the turn waiting on the event loop with
    the writer free: it reads running (L1); then its conversation is deleted (its row goes, nothing is recreated, L3),
    the project is made Local only or review-locked (cancelled, revoked, L4), or the project's budget is lowered to just
    above what it has spent (the title fails; the extraction is cancelled at its limit). It sends nothing and applies
    nothing, and a run left ends through its entry's path."""
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        reached, go = paused_after_the_answers_commit(harness)
        before = driver.calls(client)
        starting = asyncio.create_task(driver.start(client))
        await asyncio.wait_for(reached.wait(), 10)
        [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE workflow = ?", name)
        assert await read_status(client, run_id) == "running"
        if event == "delete":
            await driver.owners(client)["source_turn"]()
        elif event == "budget":
            [(spent,)] = await rows(client, "SELECT coalesce(sum(settled_usd), 0) FROM budget_reservations"
                                            " WHERE project_id = ?", driver.project)
            await set_project(client, driver.project, {"project.budget_usd": spent + 0.0000001})
        else:
            response = await (client.post(f"/api/projects/{driver.project}/sensitivity", json={"level": "local_only"})
                              if event == "tighten" else client.post(f"/api/projects/{driver.project}/review-lock",
                                                                     json={"locked": True, "venue": "apa"}))
            assert response.status_code == 200, response.text
        go.set()
        await until(lambda: not any(active.kind == "turn" for active in list(harness.registry.runs.values())))
        await background_idle(client)
        starting.cancel()  # its request never comes
        await asyncio.gather(starting, return_exceptions=True)
        assert driver.calls(client) == before
        assert await driver.effect(client, run_id) == []
        assert await record(client, run_id) == {
            "delete": [], "tighten": [("cancelled", "revoked")], "lock": [("cancelled", "revoked")],
            "budget": [("failed", None) if name == "title" else ("cancelled", "limit")]}[event]
        if event == "delete":
            assert await gone(client, driver.owners(client)["source_turn"])
        else:
            await through(client, watch, name, run_id)
    held_or_finished(watches)
