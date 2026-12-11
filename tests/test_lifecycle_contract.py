"""The run-lifecycle contract's shared scenarios (M3 G1b, G1c; slice-1 spec 6.1, F11, sections 10 and 14): each runs
over every entry of tests/lifecycle_contract.py that has a driver (tests/lifecycle_drivers.py), its test id naming the
scenario and the kind, with the owner or the case where there are several. Each driver holds its run at a named point:
a model kind at its model reply, local work where its driver says (its reading child, a scholarly source's or Zotero's
request, the helper's embedding request, its question to the researcher, the archive's worker thread); there the run
must read running where it is shown (L1: the conversation for a turn, the background-run list for others). Where an
entry declares a difference, the scenario checks the declared variant.

In every scenario, from the creation of each launch's harness, a watch on the writer thread records which terminal path
wrote each run's final record (L8), and, once the launch's kick of background runs has returned, checks after each
committed write that every run recorded running is held here or finished (L1: else it reads interrupted). Before the
kick the app serves no request, so nothing reads a run's status (see the note at the end). A run found unheld fails the
scenario at its end, after the scenario's own checks, as Unheld, naming the run and its workflow. A run's effect (its
driver's `effect`) includes what it records of applying it, and, for a turn, each answer its stream showed; for a kind
that commits as it goes (Zotero items, index batches), its hold point follows its first commit (the driver's
`committed`). A kind that pays nothing opens no reservation and has no settled cost but zero (G1c item 14). Where a
run makes requests, its driver holds it with another request still to come (a lookup's second source, a Zotero item's
attachments), so a check that fails to stop it shows as a request; a kind that makes none says so by its driver's
declaration (calls None, its entry sending nothing), and is not counted (`sent`). The scenarios:
- test_success: released, it ends succeeded through a path its entry names with one run_finished event, its effect
  applied once, its call settled at the reported cost, no reservation left open, its settled cost its reservations'
  (L7, L8);
- test_stop: Stop while its call is out (sent), or once its step is reserved and before it is sent (unsent), or, for
  local work, at its hold point (held): cancelled, researcher, nothing applied after the Stop (what had committed when
  it was seen is what is there at the end), no request after; the sent call settled once at its estimate, the unsent
  step released; a second Stop, a kick and a graceful restart start nothing and change no run or reservation
  (restarted_after_a_stop, the one place this is said) (L2, L7). An archive stopped once its file is published
  (published) keeps succeeded and the reply says so (effect_outside);
- test_stop_after_commit: a Stop that lands once its final record has committed, the run still held: it keeps its
  result and the reply says succeeded (L2);
- test_stop_as_its_write_begins: a Stop that lands once local work's answer is in and before the write that applies it
  (a reading's or a merge's terminal write, a Zotero item's commit, a lookup's outcome): nothing of that write is
  applied (L2); the lookup's case is a strict expected failure, a defect of older code (WRITE_GAPS);
- test_stop_then_the_process_ends (the recorded Stop, ticket 74): Stop at its hold point, then the process ends before
  the run's own final record commits (its final writes fail and the app closes): a background kind a launch would start
  again reads running with the researcher's reason in its record, and the next launch ends it cancelled, researcher,
  sending nothing and applying nothing more; a kind no launch starts again (backend/runs.py STOP_NOT_RECORDED) keeps
  the Stop in memory only, as before, and the launch ends it interrupted (L2, L6).
  test_a_stop_in_its_record_that_it_has_not_heard_leaves_its_final_write_no_effect: a kind whose final write applies its
  effect, its final write finding a Stop in its record the run never heard, applies nothing (L2).
  test_a_stop_on_a_turn_writes_nothing_while_it_runs: a turn's Stop is written with its final record only, and
  test_a_stop_on_a_kind_no_launch_starts_again_takes_no_write: a Stop on such a kind writes nothing either.
  test_a_stop_and_a_tightening_on_a_run_nothing_holds_in_either_order: revoked wins where a tightening revokes the kind,
  the researcher's reason where it does not (L2, L4);
- test_delete_owner: each declared owner, and each record in its scope, deleted through the API while it is held: no
  request after, no effect, nothing deleted recreated; it ends cancelled, revoked, or went with its owner; its spending
  stays in the project with the deleted links cleared, its call settled once, or goes with the project (L3, L7).
  test_delete_owner_as_declared: the owner an entry's L3 difference names (UNREVOKED), deleted the same way, and, for
  the export, with Delete everywhere too;
- test_tighten, test_lock: Local only, or the review lock, while it is held: a kind that may send ends cancelled,
  revoked, with no effect; one that sends nothing goes on to its effect, as its entry's L4 difference says where it has
  one, with its reason (an archive held inside its write: stopped, its file removed, passphrase_required) (L4). The
  error Python ignores when that archive's unentered entry writer is collected is taken and checked in the scenario
  itself (collected_here), so no other test is charged with it;
- test_late_result: the reply arrives after a deletion committed whose stop had not reached the run (the deletion
  written in the record alone): it applies nothing and keeps its reported cost, once, or recreates nothing of a deleted
  project; an answer to a question is refused, and the deletion's stop then reaches the run (for a merge or an offer
  this case proves the refusal and that stop, nothing more). For local work that may send, the same after a tightening
  recorded and not yet heard (the project made Private in the record alone): the lookup's further request and the
  offer's download, its answer taken before the tightening, are refused by the run's own check. And the reply arrives
  after its currency mark changed (the title renamed, the citation's sentence changed): it applies nothing. A kind
  whose driver declares no mark carries none of MARKS in its inputs, and its reply applies (L5).
  test_late_result_at_its_last_request: the same, held at the last request, whose answer goes straight to the write
  (a lookup's identity record, a Zotero item's paper). test_late_result_without_citations: the same for an answer
  that cites nothing, so no judge call is refused first and the late reply reaches the answer's commit;
- test_finished_never_reruns: a run that succeeded makes no request after a graceful restart (6.1 recovery rule 1).
  Only a reading can show one if the kick and rule 1 both failed: every other kind reads its run's record again before
  it sends anything (a model kind finishes from its recorded step, a lookup takes nothing from a run that has ended,
  an index run, Zotero and an offer check it at each request, a merge's record and an archive's passphrase go with its
  end), while a reading starts its child first;
- test_cancel_before_the_kick: a Cancel of a title or memory run once the answer's commit has recorded it and before its
  task exists (G1f): it reads running, the reply is cancelling once the Stop is in its record, and it ends cancelled,
  researcher, with nothing sent, whether it then starts or the app closes first (shutdown waits for its cancelled
  record), never starting later; test_cancel_before_the_kick_while_a_long_write_holds_the_writer: the run hears the
  Stop at once and the reply waits for the Stop's write;
- test_between_the_commit_and_the_start: the same moment, the turn waiting on the event loop so another write can
  commit: its conversation deleted, a tightening, the review lock, or its project's budget lowered (G1f);
- test_a_restore_refuses_its_index_runs_list_and_cancel_until_its_kick_holds_them: the index entry's L1 difference;
- the tests after it: a run this process has finished is never held again, by start_again or after a shutdown that
  timed out; and every entry but the child run has a driver (G1c item 17).

What they do not prove:
- a crash: only a graceful restart, once the records are final (G1d kills a launch), or, for the recorded Stop, a run's
  final writes failing before the app closes (a real kill once a Stop is answered: a title run's, in
  tests/test_durability_kill.py); nor L9 (S1-25);
- a Stop, deletion or tightening at any point but the hold point (and, for Stop, the reserved step before it, an
  archive's published file, local work's write and the final commit; for title and memory runs, a Cancel, a deletion,
  a tightening, the review lock or a lowered budget between the answer's commit and the run's start too), or a project
  tightened to Private through the API;
- runs of several steps or batches beyond one: one answer step and its judge, one title, one extraction, one check
  batch, one reading, one identifier at two sources, two Zotero items, four passages one a request, one question;
- a reading's requests: it sends nothing, and the one child it starts is counted as it is started, so its count moves
  only if it is started again (a kick, a restart, a retry), not for anything it would send after its hold;
- the archives' requests: they make none, by declaration;
- the agent's scope through a compaction summary (summary_memory): its memory owner is a record the request recalled,
  revoked through memory_ids (tests/test_compaction.py covers summaries); a Zotero import's material_ids (the papers a
  re-import updates): its paper is one it made of an item it names (items);
- the title and memory runs an agent's or a citation check's answer would commit: their conversations are titled and
  their projects have memory off, but for the agent's memory owner, whose answer never commits;
- whether a deleted project's run was stopped at once: the project's deletion takes the run, its reservations and the
  project, and a reply that arrives then is dropped, so a deletion that stopped nothing ends the same;
- an export's project deleted in the record alone: through the API that deletion either waits for the export to end
  or, with Delete everywhere, stops it first;
- a citation's sentence changed by the app: no request changes one in place, so the scenario writes it;
- an effect applied twice where the second leaves nothing the first did not: the citation check's verdict written twice
  leaves the same row, and an extraction applied twice whose memory_proposed event counts the first application finds
  its record a duplicate and writes nothing; neither records anything a single application does not;
- what a run's held point stands for: a reading child, a scholarly source, Zotero and the helper are test doubles that
  hold until released, and an archive is held on its worker thread inside its write or once it has published its file;
- the helper's own dispatch check of an embedding request (search._may_index): it guards the app's own helper on this
  Mac against a passage deleted between the index run's read and its request, a moment not driven here;
- other runs at a restart: a launch may start local work it is asked for (an index run embedding a memory record, or
  the passages a stopped index run left), so a run new at the restart is allowed if it sends nothing.
The watch reads the registry from the writer thread while the event loop may change it; it sees a run left unheld only
at the next commit, checks nothing until the launch's kick has returned, and stops at the app's shutdown, which leaves
runs running for the next launch by design. Before the kick: at a relaunch, search.open_index records the index runs a
project needs (here, to embed the memory record a driver wrote) unheld, and the kick at the end of the launch holds
them; no request is served in between. A restore's start (backend/app.py start(db, kick=False)) records them the same
way and kicks only once the restore has committed, and the app refuses requests (503 restoring, backend/backups.py Gate)
until then, so nothing reads them unheld there either (the index entry's L1 difference, driven by the restore test).
"""

import asyncio
import contextlib
import gc
import sys
import threading
import traceback

import pytest

import lifecycle_drivers
from backend import backups, governance
from backend.runs import Harness
from backend.db import new_id
from backend.db.deletion import KINDS
from lifecycle_contract import CONTRACT
from lifecycle_drivers import COST
from scholia_app import background_idle, started
from test_detached_tail import paused_after_the_answers_commit, wait_for as until, writer_busy
from test_memory import set_project

pytestmark = pytest.mark.asyncio
DRIVEN = [name for name, entry in CONTRACT.items() if entry.driver]
# A record in a run's scope, by the input key that names it, as the owner a driver deletes. A summary's records are
# memory records in the request's context; the driver's is recalled (memory_ids).
RECORD_OWNERS = {"material_ids": "paper", "memory_ids": "memory", "summary_memory": "memory",
                 "items": "paper"}  # a Zotero import's items: a Zotero paper of one of them (G1c)
# Currency marks a run's inputs carry: a title's title_rev; a citation check's pairs (each pair's sentence hash and
# passage); M3's base_rev and section_hash.
MARKS = ("title_rev", "pairs", "base_rev", "section_hash")
WENT_WITH = ("project", "conversation", "source_turn")  # owners whose deletion takes the run's row with it


class Unheld(AssertionError):
    """L1: a run recorded running after a commit, neither held here nor finished: it reads interrupted."""


def owner_names(entry):
    """Its declared owners, then an owner for each record in its scope."""
    return list(dict.fromkeys([*entry.owners, *(RECORD_OWNERS[key] for key in entry.records)]))


# L3 as an entry's difference declares it, by kind: the owner whose deletion does not revoke its run (the index's
# paper, whose passages are refused request by request; the full backup's project, General, which deletion refuses;
# the export's project, whose deletion waits for it to end).
UNREVOKED = {"index": "paper", "full_backup": "project", "project_export": "project"}


def declared_owners(name):
    """The owners its driver deletes: its entry's, and the one its declared difference names."""
    return list(dict.fromkeys([*owner_names(CONTRACT[name]), *([UNREVOKED[name]] if name in UNREVOKED else [])]))


OWNERS = [(name, owner) for name in DRIVEN for owner in owner_names(CONTRACT[name]) if UNREVOKED.get(name) != owner]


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
    """The run, held at its hold point, and the reservation of the step held there (None for a kind that pays nothing).
    Item 16: it reads running."""
    run_id = await driver.start(client)
    assert await read_status(client, run_id) == "running"
    return run_id, await step_reservation(client, run_id) if CONTRACT[driver.workflow].pays else None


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
    """L7: none of the run's reservations is open, and its settled cost is the sum of theirs; a kind that pays nothing
    has none, and no settled cost but zero."""
    found = await rows(client, "SELECT status, settled_usd FROM budget_reservations WHERE run_id = ?", run_id)
    [(workflow, cost)] = await rows(client, "SELECT workflow, settled_cost_usd FROM runs WHERE id = ?", run_id)
    if not CONTRACT[workflow].pays:
        assert found == [] and not cost, (found, cost)
        return
    assert found and all(status in ("settled", "released") for status, _ in found), found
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


def sent(driver, client):
    """The requests its driver counts so far in this launch; None for a kind whose driver declares it makes none (its
    calls is None, its entry sending nothing: tests/test_lifecycle_census.py), which is not counted."""
    return None if driver.calls is None else driver.calls(client)


@pytest.mark.parametrize("name", DRIVEN)
async def test_success(name, tmp_path):
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client)
        run_id, held = await held_run(driver, client)
        assert await driver.effect(client, run_id) == driver.committed  # G1c item 2: what it commits as it goes
        driver.release()
        await ended(client, run_id)
        assert await record(client, run_id) == [("succeeded", None)]
        assert await read_status(client, run_id) == "succeeded"
        assert await driver.effect(client, run_id) == driver.applied
        if held:
            assert await reservation(client, held) == [("settled", "reported", COST)]
        await costs(client, run_id)
        await through(client, watch, name, run_id)
        assert watch.paths[run_id] == [CONTRACT[name].path[0]]  # its success's path (G1c item 3: _finish_local)
    held_or_finished(watches)


# A kind that pays reserves its step before sending it; for other kinds a Stop lands at the driver's hold point
# (`held`), and, for an archive, once its file is published too (`published`).
STOPS = [(name, when) for name in DRIVEN for when in ("sent", "unsent") if CONTRACT[name].pays] + [
    (name, when) for name in DRIVEN if not CONTRACT[name].pays
    for when in (("held", "published") if CONTRACT[name].effect_outside else ("held",))]


async def restarted_after_a_stop(driver, client, before):
    """What a graceful restart does with a run a Stop ended, for every kind: it is not started again and no run or
    reservation changes, and it sends nothing, but what an entry's declared L2 difference says the launch asks for anew
    (the driver's `restarted`: an index run's project's passages left without embeddings). Said here alone, so a change
    to what a Stop leaves in the record changes one place."""
    if driver.calls is not None:
        assert driver.calls(client) == (driver.restarted if "L2" in CONTRACT[driver.workflow].differs else 0)
    await unchanged(client, before)


@pytest.mark.parametrize("name, when", STOPS)
async def test_stop(name, when, tmp_path):
    driver, watches = driver_of(name), []
    driver.hold = "published" if when == "published" else None
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        if when != "unsent":
            run_id, held = await held_run(driver, client)
            committed = await driver.effect(client, run_id)  # G1c item 4: what has committed when the Stop is seen
            stop = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
        else:  # the writer waits once the run's first step is reserved, before its request is sent
            watch.pause = (f"SELECT id FROM runs WHERE workflow = '{driver.workflow}' AND status = 'running' AND id IN"
                           " (SELECT run_id FROM budget_reservations WHERE status = 'open')")
            starting = asyncio.create_task(driver.start(client))
            run_id = await watch.paused_at()
            held, committed = await step_reservation(client, run_id), []
            stop = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
            await until(lambda: harness.registry.runs[run_id].cancel_requested.is_set())
            watch.go.set()
        before_stop = sent(driver, client)
        # G1c item 5: an archive published before the Stop keeps succeeded (effect_outside), and says so
        status, outcome = ("succeeded", None) if when == "published" else ("cancelled", "researcher")
        assert (await stop).json() == {"run_id": run_id, "status": status}
        driver.release()
        await ended(client, run_id)
        if when == "unsent":
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
        assert await record(client, run_id) == [(status, outcome)]
        assert sent(driver, client) == before_stop  # no request after the Stop
        assert await driver.effect(client, run_id) == (driver.applied if when == "published" else committed)
        # Item 8: the sent call settled once, at its estimate; an unsent step released
        if held:
            assert await reservation(client, held) == (await estimated(client, held) if when == "sent" else
                                                       [("released", None, None)])
        await costs(client, run_id)
        await through(client, watch, name, run_id)
        before = await snapshot(client)
        assert (await client.post(f"/api/runs/{run_id}/cancel")).json() == {"run_id": run_id, "status": status}
        await harness.kick_background()
        await background_idle(client)
        assert sent(driver, client) == before_stop
        await unchanged(client, before)
    async with launched(driver, tmp_path, watches, again=True) as (client, watch):
        await background_idle(client)
        await restarted_after_a_stop(driver, client, before)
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


# Local work whose work's answer a later write applies: a Stop that lands between the two (G1c, fix batch 1).
WRITES = [name for name in DRIVEN if getattr(lifecycle_drivers, CONTRACT[name].driver).before_its_write is not None]
# A defect of older code, a strict expected failure until it is fixed: the lookup's write of an identifier's outcome is
# awaited plainly (materials._look_up's write), so a Stop cancels the await and the write still commits. The same
# plain hop, which no scenario stops, is in the lookup's `take`, `close_if_idle` and its questions' writes, the model
# offer's `start` (a decision recorded, no download) and its questions' writes, and the merge's `ask` (a question
# raised after a Stop); of them, only the lookup's result write changes a researcher's data.
WRITE_GAPS = {"lookup": "a Stop during a lookup's write of an identifier's outcome stops the run but not the write"}


class AppliedAfterStop(AssertionError):
    """L2: a write applied what the run's work had answered, though a Stop came before it."""


@pytest.mark.parametrize("name", [
    pytest.param(name, marks=pytest.mark.xfail(strict=True, raises=AppliedAfterStop, reason=WRITE_GAPS[name]))
    if name in WRITE_GAPS else name for name in WRITES])
async def test_stop_as_its_write_begins(name, tmp_path):
    """L2: released, the run's work has its answer, and the write that applies it waits on the writer thread before it
    reads anything (the driver's before_its_write: the terminal write for a reading and a merge, the second item's
    commit for a Zotero import, an identifier's outcome for a lookup); a Stop lands then. It ends cancelled,
    researcher, answered so, with nothing of that write applied: what had committed when the Stop was seen is there."""
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        committed = await driver.effect(client, run_id)
        reached, go = driver.before_its_write(client, run_id)
        driver.release()
        assert await asyncio.to_thread(reached.wait, 10), "its write never began"
        stop = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
        await until(lambda: harness.registry.runs[run_id].cancel_requested.is_set())
        go.set()
        assert (await stop).json() == {"run_id": run_id, "status": "cancelled"}
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        if (found := await driver.effect(client, run_id)) != committed:
            raise AppliedAfterStop(f"{found} != {committed}")
        await costs(client, run_id)
        await through(client, watch, name, run_id)
    held_or_finished(watches)


# The recorded Stop (ticket 74): a Stop on a background run a launch would start again (its entry's restart is rules or
# inputs) is written into its record (backend/runs.py Harness.cancel); on the others (STOP_NOT_RECORDED) it stays in
# memory, as before.
BACKGROUND = [name for name in DRIVEN if CONTRACT[name].kind == "background"]


def recorded_stop(name):
    return CONTRACT[name].restart in ("rules", "inputs")


class ProcessEnded(Exception):
    """The process ended inside the run's final write: nothing of that write commits."""


def ends_with_the_process(harness, run_id):
    """The run's final writes (Harness._finish_background, Harness._finish_local) fail for it, as when the process ends
    inside them: from here on nothing of its end commits in this launch."""
    for name in ("_finish_background", "_finish_local"):
        def ending(conn, active, *args, _real=getattr(harness, name), **kwargs):
            if active.run_id == run_id:
                raise ProcessEnded()
            return _real(conn, active, *args, **kwargs)
        setattr(harness, name, ending)


@pytest.mark.parametrize("name", BACKGROUND)
async def test_stop_then_the_process_ends(name, tmp_path):
    """L2, L6: Stop at its hold point, then the process ends before the run's own final record commits (its final
    writes fail, as when the process ends inside them, and the app closes). A kind a launch would start again reads
    running with the researcher's reason in its record, and the next launch ends it cancelled, researcher, with no
    request and nothing applied but what had committed when the Stop was seen, its open reservation settled once at its
    estimate. A kind no launch starts again keeps the Stop in memory only, as before: no reason in its record, and the
    launch ends it interrupted, as its entry's restart says."""
    driver, watches = driver_of(name), []
    recorded = recorded_stop(name)
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        run_id, held = await held_run(driver, client)
        committed = await driver.effect(client, run_id)
        task = harness.registry.runs[run_id].task
        ends_with_the_process(harness, run_id)
        before = sent(driver, client)
        # its task ends with its final write failed, so it reads interrupted: held by nothing, still running
        assert (await client.post(f"/api/runs/{run_id}/cancel")).json() == {"run_id": run_id, "status": "interrupted"}
        with contextlib.suppress(ProcessEnded):
            await task
        await ended(client, run_id)
        assert await record(client, run_id) == [("running", "researcher" if recorded else None)]
        assert sent(driver, client) == before
        assert await driver.effect(client, run_id) == committed
    watch.unheld.pop(run_id, None)  # left running and held by nothing, as its reply says
    async with launched(driver, tmp_path, watches, again=True) as (client, watch):
        await ended(client, run_id)  # one waiting on its question is not idle work (background_idle)
        if recorded:
            assert await record(client, run_id) == [("cancelled", "researcher")]
            assert sent(driver, client) in (0, None)  # nothing sent for it at the launch
            assert await driver.effect(client, run_id) == committed
            if held:
                assert await reservation(client, held) == await estimated(client, held)
            await costs(client, run_id)
            await through(client, watch, name, run_id)
        else:
            assert await record(client, run_id) == [("interrupted", None)]
    held_or_finished(watches)


async def test_a_stop_on_a_turn_writes_nothing_while_it_runs(tmp_path, monkeypatch):
    """A turn's Stop is written with its final record, as before, never while it runs: Stop on a turn at its answer's
    call while a long write holds the writer (its final write queued behind it) is answered at once (cancelling, past a
    shortened wait), which a write of the Stop's own, queued behind it too, would not let it be, and its record still
    runs with no reason; once the writer is free it ends cancelled, researcher."""
    from backend import runs as runs_module
    driver, watches = driver_of("agent"), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        monkeypatch.setattr(runs_module, "CANCEL_WAIT_SECONDS", 0.2)
        async with writer_busy(client):
            stop = client.post(f"/api/runs/{run_id}/cancel")
            assert (await asyncio.wait_for(stop, 5)).json() == {"run_id": run_id, "status": "cancelling"}
            assert await record(client, run_id) == [("running", None)]
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        await through(client, watch, "agent", run_id)
    held_or_finished(watches)


@pytest.mark.parametrize("name", [name for name in BACKGROUND if not recorded_stop(name)])
async def test_a_stop_on_a_kind_no_launch_starts_again_takes_no_write(name, tmp_path, monkeypatch):
    """A Stop on a kind no launch starts again (STOP_NOT_RECORDED) stays in memory, as before: held at its hold point
    while a long write holds the writer, it is answered at once (cancelling, past a shortened wait, its own final write
    queued behind that long write), which a write of the Stop's own would not let it be, and its record keeps no reason;
    once the writer is free it ends cancelled, researcher, as a Stop always ended it."""
    from backend import runs as runs_module
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        monkeypatch.setattr(runs_module, "CANCEL_WAIT_SECONDS", 0.2)
        async with writer_busy(client):
            stop = client.post(f"/api/runs/{run_id}/cancel")
            assert (await asyncio.wait_for(stop, 5)).json() == {"run_id": run_id, "status": "cancelling"}
            assert await record(client, run_id) == [("running", None)]
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        await through(client, watch, name, run_id)
    held_or_finished(watches)


def stoppable_read(fn):
    """Whether a read is Harness.cancel's read of whether the Stop is still to record (_STOPPABLE)."""
    return any(isinstance(c, str) and c.startswith("SELECT 1 FROM runs WHERE") for c in fn.__code__.co_consts)


async def let_go_unheld(client, run_id):
    """The app closes at the run's hold point, letting it go still running, then admits again before its kick (half of
    a resume): the run reads running in its record and nothing here holds it. Returns the runs so let go (this one, and
    the app's others still running), which read interrupted until a kick holds them."""
    harness = client.state["harness"]
    assert await harness.shutdown() == 0
    harness.registry.closed = False
    assert not harness.registry.is_active(run_id) and await record(client, run_id) == [("running", None)]
    return {run for (run,) in await rows(client, "SELECT id FROM runs WHERE status = 'running'")}


@pytest.mark.parametrize("b", ["answered", "dropped"])
@pytest.mark.parametrize("name", ["lookup", "model_offer"])
async def test_two_cancels_with_a_holder_taken_between_them_both_reach_it(name, b, tmp_path):
    """Cancels A and B on a run nothing holds both look at the registry first; A reads that the Stop is still to record
    and writes it; meanwhile a kick takes the run and its start reads the record before the Stop is in it (a lookup's
    last request goes out, an offer's holder reads the researcher's answer to it); B then reads the Stop A recorded.
    Whatever its read found, B looks at the registry again and asks that holder before it answers, or ends if its
    request was dropped: the holder has heard by then, so nothing is applied or handed off after (no paper changed, no
    download begun), and the run ends cancelled, researcher."""
    driver, watches = driver_of(name), []
    driver.hold = "last" if name == "lookup" else None
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness, db = client.state["harness"], client.state["db"]
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        committed = await driver.effect(client, run_id)
        let_go = await let_go_unheld(client, run_id)
        if name == "model_offer":  # the researcher's answer, in the record (asks.answer, as its route writes it)
            from backend import asks
            [ask] = [a for a in await rows(client, "SELECT json_extract(data, '$.ask_id') FROM run_events"
                                                   " WHERE run_id = ? AND type = 'ask'", run_id)]
            await asyncio.to_thread(db.write, lambda conn: asks.answer(conn, run_id, ask[0], option=driver.option))
        reached = {step: asyncio.Event() for step in ("a write", "a written", "b read")}
        go = {step: asyncio.Event() for step in reached}
        real_read, real_through, reads = harness._read, harness._write_through, []

        async def held_read(fn):  # B's read of whether the Stop is still to record waits until "b read"
            if stoppable_read(fn):
                reads.append(fn)
                if len(reads) == 2:
                    reached["b read"].set()
                    await go["b read"].wait()
            return await real_read(fn)

        async def held_through(fn):  # A's write of the Stop waits, before it and once it has committed
            if "Harness.cancel" not in fn.__qualname__:
                return await real_through(fn)
            reached["a write"].set()
            await go["a write"].wait()
            found = await real_through(fn)
            reached["a written"].set()
            await go["a written"].wait()
            return found
        harness._read, harness._write_through = held_read, held_through
        a = asyncio.create_task(harness.cancel(run_id))
        await asyncio.wait_for(reached["a write"].wait(), 10)
        b_task = asyncio.create_task(harness.cancel(run_id))
        await asyncio.wait_for(reached["b read"].wait(), 10)  # both looked and found nothing holding it
        before = sent(driver, client)
        if name == "model_offer":
            answer_reached, answer_go = driver.answer_read(client, run_id)
        await harness.kick_background()
        holder = harness.registry.runs[run_id]
        if name == "lookup":  # its last request is out again, its answer still to come
            await until(lambda: sent(driver, client) > before
                        and client.provider.scholarly.hosts[-1] == "api.crossref.org")
        else:
            assert await asyncio.to_thread(answer_reached.wait, 10), "its holder never read the answer"
        go["a write"].set()
        await asyncio.wait_for(reached["a written"].wait(), 10)  # the Stop committed; A is not back yet
        assert await record(client, run_id) == [("running", "researcher")]
        if b == "dropped":
            b_task.cancel()
        go["b read"].set()
        if b == "answered":
            assert (await b_task)["run_id"] == run_id
        else:
            with pytest.raises(asyncio.CancelledError):
                await b_task
        assert holder.cancel_requested.is_set()  # before B's answer, or B's end
        handed = sent(driver, client)
        if name == "model_offer":
            answer_go.set()
        driver.release()
        go["a written"].set()
        await a
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        assert await driver.effect(client, run_id) == committed  # no paper changed, no download begun
        assert sent(driver, client) == handed
        await through(client, watch, name, run_id)
    for run in let_go:  # held by nothing while they were let go
        watches[0].unheld.pop(run, None)
    held_or_finished(watches)


async def test_a_stop_on_a_kind_no_launch_starts_again_reaches_a_holder_taken_while_a_stale_claim_is_recorded(tmp_path):
    """A Cancel on an index run nothing holds looks at the registry, then records a released stale claim's turn first
    (Harness._record_dropped), its write behind a long write; meanwhile a kick takes the run. It looks at the registry
    again and asks that holder before it answers, as it would have found it had it looked after that record."""
    driver, watches = driver_of("index"), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        let_go = await let_go_unheld(client, run_id)
        [(reading,)] = await rows(client, "SELECT id FROM runs WHERE workflow = 'extract'")
        harness.registry.dropped.append(reading)  # a claim's record still to write: it finds that run ended
        async with writer_busy(client):
            cancel = asyncio.create_task(harness.cancel(run_id))
            await until(lambda: not harness.registry.dropped)  # it looked, and records the claim behind the long write
            await harness.kick_background()
            holder = harness.registry.runs[run_id]
        reply = await cancel
        assert holder.cancel_requested.is_set() and reply["run_id"] == run_id
        driver.release()
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", "researcher")]
    for run in let_go:
        watches[0].unheld.pop(run, None)
    held_or_finished(watches)


@pytest.mark.parametrize("order", ["stop_first", "tighten_first"])
@pytest.mark.parametrize("name", ["title", "extract"])  # a kind a tightening revokes, and one it lets go on
async def test_a_stop_and_a_tightening_on_a_run_nothing_holds_in_either_order(name, order, tmp_path):
    """Both recorded on a run still running and held by nothing (the app closed at its hold point, letting it go, then
    the two came, then a resume): a tightening overwrites a recorded Stop and a Stop leaves a revocation as it is, so a
    kind the tightening revokes ends cancelled, revoked, in either order, and one it lets go on (a reading) ends
    cancelled, researcher. Nothing more is sent, nothing applied."""
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        committed = await driver.effect(client, run_id)
        assert await harness.shutdown() == 0  # stopped for it and let go, still running for a resume
        assert await record(client, run_id) == [("running", None)]
        before = sent(driver, client)

        async def stop():
            assert (await client.post(f"/api/runs/{run_id}/cancel")).json() == {"run_id": run_id,
                                                                                 "status": "interrupted"}

        async def tighten():
            response = await client.post(f"/api/projects/{driver.project}/sensitivity", json={"level": "local_only"})
            assert response.status_code == 200, response.text
        for step in (stop, tighten) if order == "stop_first" else (tighten, stop):
            await step()
        reason = "revoked" if CONTRACT[name].sends else "researcher"
        assert await record(client, run_id) == [("running", reason)]
        await harness.resume()
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", reason)]
        assert sent(driver, client) == before
        assert await driver.effect(client, run_id) == committed
        await costs(client, run_id)
        await through(client, watch, name, run_id)
    held_or_finished(watches)


# Kinds a launch would start again whose final write applies their effect: those that call a model, and local work whose
# driver holds that write (Local.finished_locally: a reading, a merge).
FINAL_EFFECTS = [name for name in BACKGROUND if recorded_stop(name) and (
    CONTRACT[name].path == ("_finish_background",)
    or getattr(lifecycle_drivers, CONTRACT[name].driver).before_its_write is lifecycle_drivers.Local.finished_locally)]


@pytest.mark.parametrize("name", FINAL_EFFECTS)
async def test_a_stop_in_its_record_that_it_has_not_heard_leaves_its_final_write_no_effect(name, tmp_path):
    """L2: released, the run's final write finds a Stop in its record that the run has not heard (Harness.cancel's
    write, which the single writer committed first, its in-memory request still to reach a holder taken during that
    write): it ends cancelled, researcher, with nothing of its effect applied."""
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        run_id, _ = await held_run(driver, client)
        committed = await driver.effect(client, run_id)
        active = harness.registry.runs[run_id]
        for path in ("_finish_background", "_finish_local"):
            def stopped_first(conn, run, *args, _real=getattr(harness, path), **kwargs):
                if run.run_id == run_id:  # in its transaction, before it reads anything: as if committed just before
                    conn.execute("UPDATE runs SET cancel_reason = 'researcher' WHERE id = ? AND status = 'running'"
                                 " AND cancel_reason IS NULL", (run_id,))
                return _real(conn, run, *args, **kwargs)
            setattr(harness, path, stopped_first)
        index_runs = await rows(client, "SELECT id FROM runs WHERE workflow = 'index'")
        driver.release()
        await ended(client, run_id)
        assert not active.cancel_requested.is_set()  # it never heard the Stop
        assert await record(client, run_id) == [("cancelled", "researcher")]
        assert await driver.effect(client, run_id) == committed
        # nothing asked for after it, as for what it would have applied (a memory run's index run)
        assert await rows(client, "SELECT id FROM runs WHERE workflow = 'index'") == index_runs
        await costs(client, run_id)
        await through(client, watch, name, run_id)
    held_or_finished(watches)


async def test_a_stop_committed_as_the_offer_asks_its_question_ends_it_cancelled_for_the_stop(tmp_path):
    """L2: a Stop that commits just before the model offer writes its question, so the question is refused
    (asks.raise_ask asks for no run with a reason recorded): the offer ends cancelled, researcher, never failed. The
    offer takes a refused question for its revoked ending, which its final write reads as the Stop's
    (Harness._finish_local)."""
    driver, watches = driver_of("model_offer"), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client)
        db = client.state["db"]
        real = db.write

        def write(fn, committed=None):  # the Stop commits just before the offer's question is written
            if fn.__qualname__.endswith("_offer_run.<locals>.again"):
                real(lambda conn: conn.execute("UPDATE runs SET cancel_reason = 'researcher' WHERE workflow ="
                                               " 'model_offer' AND status = 'running' AND cancel_reason IS NULL"))
            return real(fn, committed)
        db.write = write
        await lifecycle_drivers.added(client, driver.project, lifecycle_drivers.WAGES)
        deadline = asyncio.get_running_loop().time() + 15
        while not (found := await rows(client, "SELECT id FROM runs WHERE workflow = 'model_offer'")):
            assert asyncio.get_running_loop().time() < deadline, "no offer was recorded"
            await asyncio.sleep(0.02)
        [(run_id,)] = found
        await ended(client, run_id)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        await through(client, watch, "model_offer", run_id)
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
        assert list(owners) == declared_owners(name)  # the driver deletes each declared owner
        project = driver.project
        spent = [r for (r,) in await rows(client, "SELECT id FROM budget_reservations WHERE run_id = ?", run_id)]
        before = sent(driver, client)
        await owners[owner]()
        driver.release()
        await ended(client, run_id)
        assert sent(driver, client) == before  # nothing more sent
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
            if held:
                assert await reservation(client, held) == await estimated(client, held)
    held_or_finished(watches)


# Each declared L3 owner deleted as the researcher does by default, and with Delete everywhere where the entry's
# difference says that ends the run otherwise (the driver's `purged`).
DECLARED = [(name, "by_default") for name in DRIVEN if name in UNREVOKED] + [
    (name, "everywhere") for name in DRIVEN if name in UNREVOKED
    and getattr(getattr(lifecycle_drivers, CONTRACT[name].driver), "purged", None) is not None]


@pytest.mark.parametrize("name, how", DECLARED)
async def test_delete_owner_as_declared(name, how, tmp_path):
    """L3 where an entry declares a difference (G1c item 9): the owner its difference names deleted through the API
    while the run is held (an index run's paper: that paper's work is dropped and the run goes on; the General project
    of a full backup: the deletion is refused and the backup goes on; an export's project: by default the deletion
    waits for the export to end, then takes its run; with Delete everywhere the export is revoked at once and leaves no
    file). The driver's `unrevoked`, or `purged`, is (whether the deletion ended while the run was held, whether it
    went ahead, the run's record, its effect, the requests made after the deletion). A deletion expected to end first
    is given ten seconds; one expected to wait, one second in which it must not end. An export's project deleted in the
    record alone (test_late_result's case) is not driven: through the API either deletion stops it first or waits."""
    assert set(UNREVOKED) == {name for name, entry in CONTRACT.items() if "L3" in entry.differs}
    driver, watches = driver_of(name), []
    query = "?purge_backups=true" if how == "everywhere" else ""
    expected = driver.purged if query else driver.unrevoked
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client, UNREVOKED[name])
        run_id, held = await held_run(driver, client)
        owner = driver.owners(client)[UNREVOKED[name]]
        before = sent(driver, client)
        deleting = asyncio.create_task(client.delete(
            lifecycle_drivers.DELETE[owner.kind].format(owner.object_id) + query))
        await asyncio.wait({deleting}, timeout=10 if expected[0] else 1)
        first = deleting.done()
        driver.release()
        response = await deleting
        await ended(client, run_id)
        found = await record(client, run_id)
        assert (first, response.status_code == 200, found, await driver.effect(client, run_id),
                None if before is None else sent(driver, client) - before) == expected
        assert await gone(client, owner) == (response.status_code == 200)  # nothing deleted is recreated
        if found:
            await costs(client, run_id)
            await through(client, watch, name, run_id)
    held_or_finished(watches)


async def reason(client, run_id):
    [(found,)] = await rows(client, "SELECT json_extract(summary, '$.reason') FROM runs WHERE id = ?", run_id)
    return found


def ignored_writer_error(hooked):
    """The ignored error of backups._write_zip's own safeguard: an archive stopped as it opens an entry leaves
    pyzipper's entry writer unentered with zipped.fp set to None, so nothing more is written, and the writer's close,
    when it is collected, finds no file to write to."""
    frames = traceback.extract_tb(hooked.exc_traceback)
    return isinstance(hooked.exc_value, AttributeError) and str(hooked.exc_value) == (
        "'NoneType' object has no attribute 'write'") and type(hooked.object).__name__ == "_ZipWriteFile" \
        and bool(frames) and frames[-1].filename.endswith("pyzipper/zipfile.py") and frames[-1].name == "close"


@contextlib.contextmanager
def collected_here(expected):
    """While a scenario stops an archive mid-entry (expected: its driver's leaves_a_writer), every error Python ignores
    (sys.unraisablehook) is taken here, not by pytest, and the garbage is collected before the scenario ends, so no
    later test is charged with it: exactly the one ignored_writer_error is allowed, and anything else fails here."""
    if not expected:
        yield
        return
    hooked, real = [], sys.unraisablehook
    sys.unraisablehook = hooked.append
    try:
        yield
        gc.collect()
    finally:
        sys.unraisablehook = real
    found = [(type(h.exc_value).__name__, str(h.exc_value), repr(h.object)) for h in hooked]
    matched = [ignored_writer_error(h) for h in hooked]
    hooked.clear()  # its tracebacks hold frames
    assert matched == [True], found


async def tightened(name, tmp_path, change):
    """L4: a kind that may send ends cancelled, revoked, with no request after and no effect (G1c item 10); one that
    sends nothing goes on to its effect (item 11), as its entry's difference says where it has one (merge's question
    asked again; an archive written without a passphrase, held inside its write, stopped, its file removed and its
    reason passphrase_required, item 12): the driver's `tightened` is (its record, its reason, its effect)."""
    driver, watches, entry = driver_of(name), [], CONTRACT[name]
    with collected_here(driver.leaves_a_writer):
        await tightened_held(driver, name, entry, tmp_path, change, watches)
    held_or_finished(watches)


async def tightened_held(driver, name, entry, tmp_path, change, watches):
    async with launched(driver, tmp_path, watches) as (client, watch):
        await driver.setup(client)
        run_id, held = await held_run(driver, client)
        before = sent(driver, client)
        response = await change(client, driver.project)
        assert response.status_code == 200, response.text
        driver.release()
        await ended(client, run_id)
        if entry.sends:
            assert await record(client, run_id) == [("cancelled", "revoked")]
            assert sent(driver, client) == before
            assert await driver.effect(client, run_id) == []
            if held:
                assert await reservation(client, held) == await estimated(client, held)
        else:  # it goes on, but as its entry declares
            assert (await record(client, run_id), await reason(client, run_id), await driver.effect(client, run_id)) \
                == (driver.tightened if "L4" in entry.differs else ([("succeeded", None)], None, driver.applied))
        await costs(client, run_id)
        await through(client, watch, name, run_id)


@pytest.mark.parametrize("name", DRIVEN)
async def test_tighten(name, tmp_path):
    await tightened(name, tmp_path, lambda client, project: client.post(
        f"/api/projects/{project}/sensitivity", json={"level": "local_only"}))


@pytest.mark.parametrize("name", DRIVEN)
async def test_lock(name, tmp_path):
    await tightened(name, tmp_path, lambda client, project: client.post(
        f"/api/projects/{project}/review-lock", json={"locked": True, "venue": "apa"}))


# Local work that may send: a tightening recorded and not yet heard (the run revoked in its record, no stop sent).
TIGHTENED = [(name, "tightened") for name in DRIVEN if CONTRACT[name].sends and not CONTRACT[name].pays]


@pytest.mark.parametrize("name, case", OWNERS + [(name, "mark") for name in DRIVEN] + TIGHTENED)
async def test_late_result(name, case, tmp_path):
    await late(driver_of(name), name, case, tmp_path)


@pytest.mark.parametrize("name, case", [(name, case) for name, case in OWNERS + TIGHTENED
                                        if "last" in getattr(lifecycle_drivers, CONTRACT[name].driver).holds])
async def test_late_result_at_its_last_request(name, case, tmp_path):
    """The same, the run held at its last request, whose answer goes straight to its write: no later request's check
    stands between that answer and what it would write (the lookup's identity record, a Zotero item's paper)."""
    driver = driver_of(name)
    driver.hold = "last"
    await late(driver, name, case, tmp_path)


async def tightened_in_the_record(client, project):
    """The project made Private in the record alone, as the API's tightening writes it (backend/app.py
    set_sensitivity) but with no stop sent to its runs: the ids of the runs it revoked. Private, not Local only, so the
    outbound gate's own policy still lets a scholarly request out and the run's dispatch check is what refuses it."""
    def write(conn):
        conn.execute("UPDATE projects SET sensitivity = 'private' WHERE id = ?", (project,))
        return governance.revoke_running(conn, project)
    return await asyncio.to_thread(client.state["db"].write, write)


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
        before = sent(driver, client)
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
            reached = go = None
            if case == "tightened" and driver.answer_read is not None:  # its answer taken first, its read of it held
                reached, go = driver.answer_read(client, run_id)
                driver.release()
                assert await asyncio.to_thread(reached.wait, 10), "the run never read its answer"
            revoked = await (tightened_in_the_record(client, project) if case == "tightened"
                             else driver.owners(client)[case](revoke=False))
            assert run_id in revoked  # revoked, or deleted, in the record
            if go is not None:
                go.set()
            else:
                driver.release()
            # An answer refused (the record says the run is revoked or gone): then the deletion's or tightening's stop
            # reaches the run, as the API sends it. One taken before is left to the run's own check.
            if (replied := getattr(driver, "replied", None)) is not None and not await replied():
                client.state["harness"].revoke(revoked)
            await ended(client, run_id)
            assert sent(driver, client) == before  # nothing more sent
            assert await driver.effect(client, run_id) == []
            found = await record(client, run_id)
            assert found == [("cancelled", "revoked")] or not found and case in WENT_WITH
            if case == "project":  # the late usage recreates nothing
                assert await rows(client, "SELECT count(*) FROM budget_reservations WHERE project_id = ?",
                                  project) == [(0,)]
                assert not held or await reservation(client, held) == []
            else:  # its reported cost, kept once
                assert not held or await reservation(client, held) == [("settled", "reported", COST)]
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
        assert sent(driver, client) in (0, None)
        await unchanged(client, before)
    held_or_finished(watches)


async def test_a_restore_refuses_its_index_runs_list_and_cancel_until_its_kick_holds_them(tmp_path):
    """The index entry's L1 difference: a restore whose backup holds an index run left running ends it interrupted and
    records a fresh run for its project as its database is put in place (search.open_index), held by nothing, and starts
    background work only once it has committed (backups.start_background, held here): meanwhile the list and the run's
    Cancel answer 503 restoring, so nothing reads it interrupted. Then its kick holds it and it runs to its end."""
    assert "L1" in CONTRACT["index"].differs
    driver = driver_of("index")
    async with driver.app(tmp_path) as client:
        await driver.setup(client)
        left = await driver.start(client)
        backup = (await client.post("/api/backups")).json()["id"]  # holding the run, recorded running
        driver.release()
        await ended(client, left)
        reached, go, real = asyncio.Event(), asyncio.Event(), backups.start_background

        async def paused(state):
            reached.set()
            await go.wait()
            return await real(state)
        backups.start_background = paused
        try:
            restoring = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
            await asyncio.wait_for(reached.wait(), 30)
            [(fresh,)] = await rows(client, "SELECT id FROM runs WHERE workflow = 'index' AND status = 'running'")
            assert fresh != left and not client.state["harness"].registry.is_active(fresh)  # recorded, held by nothing
            for response in (await client.get("/api/activity", params={"run_id": fresh}),
                             await client.post(f"/api/runs/{fresh}/cancel")):
                assert (response.status_code, response.json()["code"]) == (503, "restoring")
            go.set()
            assert (await restoring).status_code == 200
        finally:
            backups.start_background = real
        await ended(client, fresh)
        assert await rows(client, "SELECT id, status FROM runs WHERE workflow = 'index' ORDER BY rowid") == [
            (left, "interrupted"), (fresh, "succeeded")]
        assert await driver.effect(client, fresh) == driver.applied


@pytest.mark.parametrize("then", ["start", "close"])
@pytest.mark.parametrize("name", ["title", "memory"])
async def test_cancel_before_the_kick(name, then, tmp_path):
    """A Cancel in the background-run list once the answer's commit has recorded the run and before its task exists (the
    turn waits on the event loop after that commit, the writer free): L1, it reads running; the reply is cancelling, its
    task still to come (Harness.cancel), and comes once the Stop is in its record, still running (the recorded Stop);
    L2, it ends cancelled, researcher, with no request, attempt, reservation or effect, and an extraction's turn shows
    skipped; it never starts at a later kick, resume or launch. Either its task then starts, or the app closes first:
    its task, started while the app closes, writes its cancelled record, and shutdown waits for that write before it
    returns."""
    driver, watches = driver_of(name), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        before = driver.calls(client)
        reached, go = paused_after_the_answers_commit(harness)
        starting = asyncio.create_task(driver.start(client))
        await asyncio.wait_for(reached.wait(), 10)  # recorded by the answer's commit; its task is still to come
        [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE workflow = ?", name)
        assert await read_status(client, run_id) == "running"
        assert (await client.post(f"/api/runs/{run_id}/cancel")).json() == {"run_id": run_id, "status": "cancelling"}
        assert await record(client, run_id) == [("running", "researcher")]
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
        go.set()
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


async def test_cancel_before_the_kick_while_a_long_write_holds_the_writer(tmp_path):
    """The same Cancel while a long write holds the writer: the run has heard the Stop before any reply (it is asked at
    once, in memory, before any write, a stale claim's record included), and the reply waits for the Stop's write
    behind that long write; once it is let go, the reply is cancelling, the Stop in the record, and the run ends
    cancelled, researcher, with nothing sent."""
    driver, watches = driver_of("title"), []
    async with launched(driver, tmp_path, watches) as (client, watch):
        harness = client.state["harness"]
        await driver.setup(client)
        reached, go = paused_after_the_answers_commit(harness)
        starting = asyncio.create_task(driver.start(client))
        await asyncio.wait_for(reached.wait(), 10)
        [(run_id, turn)] = await rows(client, "SELECT id, source_turn_id FROM runs WHERE workflow = 'title'")
        harness.registry.dropped.append(turn)  # a stale claim's record still to write: it finds that turn ended
        async with writer_busy(client) as free:
            cancel = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
            await until(lambda: harness.registry.runs[run_id].cancel_requested.is_set())  # heard at once
            await asyncio.sleep(0.2)
            assert not cancel.done()  # its reply waits for the Stop's write
            free.set()
            assert (await cancel).json() == {"run_id": run_id, "status": "cancelling"}
        assert await record(client, run_id) == [("running", "researcher")]
        go.set()
        await until(lambda: not any(active.kind == "turn" for active in list(harness.registry.runs.values())))
        await ended(client, run_id)
        starting.cancel()  # its request never comes once the run is stopped
        await asyncio.gather(starting, return_exceptions=True)
        assert await record(client, run_id) == [("cancelled", "researcher")]
        assert driver.calls(client) == 0
        await through(client, watch, "title", run_id)
    held_or_finished(watches)


@pytest.mark.parametrize("event", ["delete", "tighten", "lock", "budget"])
@pytest.mark.parametrize("name", ["title", "memory"])
async def test_between_the_commit_and_the_start(name, event, tmp_path):
    """Once the answer's commit has recorded the run and before its task exists, the turn waiting on the event loop with
    the writer free: it reads running (L1); then its conversation is deleted (its row goes, nothing is recreated, L3),
    the project is made Local only or review-locked (cancelled, revoked, L4), or the project's budget is lowered to just
    above what it has spent (the title fails; the extraction is cancelled at its limit). It makes no model request (what
    driver.calls counts: with the budget lowered, a cold extractor still lists its provider's endpoints, one GET with no
    project text, before it is refused) and applies nothing, and a run left ends through its entry's path."""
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


# A run this process has already finished is never held again (backend/runs.py Registry.add_background), whoever asks:
# the kick (tests/test_detached_tail.py), Harness.start_again and _background's re-add after a shutdown that timed out.


@contextlib.asynccontextmanager
async def unheld_index_run(tmp_path):
    """An app, its General project's index run recorded running and held by nothing (as Harness.record_in records one
    while the app is closing), and the ids every background run's task began with."""
    async with started(tmp_path / "data") as client:
        harness, run_id, began = client.state["harness"], new_id(), []
        [(general,)] = await rows(client, "SELECT id FROM projects WHERE kind = 'general'")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "INSERT INTO runs (id, project_id, kind, workflow, inputs) VALUES (?, ?, 'background', 'index', '{}')",
            (run_id, general)))

        def starting(active, _real=harness._background):  # every background run's task begins here
            began.append(active.run_id)
            return _real(active)
        harness._background = starting
        yield client, run_id, began


async def test_start_again_whose_read_found_a_run_a_kick_then_finished_starts_no_second_task(tmp_path):
    async with unheld_index_run(tmp_path) as (client, run_id, began):
        harness = client.state["harness"]
        read, holding, real_read = asyncio.Event(), asyncio.Event(), harness._read

        async def paused_read(fn):  # start_again's read of the run, held up once it has read it running
            found = await real_read(fn)
            if any(isinstance(c, str) and c.startswith("SELECT 1 FROM runs WHERE id = ?")
                   for c in fn.__code__.co_consts):
                read.set()
                await holding.wait()
            return found
        harness._read = paused_read
        again = asyncio.create_task(harness.start_again(run_id))
        await asyncio.wait_for(read.wait(), 10)
        await harness.kick_background()  # holds it and starts it, and it ends
        await until(lambda: run_id in harness.registry.finished and not harness.registry.is_active(run_id))
        holding.set()
        await again
        await background_idle(client)
        assert began.count(run_id) == 1
        assert await record(client, run_id) == [("succeeded", None)]


async def test_a_run_finished_after_a_shutdown_that_timed_out_is_not_held_again_once_the_app_admits_again(tmp_path):
    """Its terminal write still under way when the shutdown's wait ends, then a resume, then the write commits: the
    run is finished and let go, and _background's re-add for a run stopped by a shutdown starts no second task."""
    async with unheld_index_run(tmp_path) as (client, run_id, began):
        harness = client.state["harness"]
        reached, written, finish = threading.Event(), threading.Event(), harness._finish_local

        def paused(conn, active, *args, **kwargs):  # its terminal write waits until `written`
            if active.run_id == run_id:
                reached.set()
                assert written.wait(10)
            return finish(conn, active, *args, **kwargs)
        harness._finish_local = paused
        await harness.kick_background()
        assert await asyncio.to_thread(reached.wait, 10)
        assert await harness.shutdown(timeout=0.1) == 1  # its write is still under way
        await harness.resume()  # admitting again; the kick finds it held
        written.set()
        await until(lambda: run_id in harness.registry.finished and not harness.registry.is_active(run_id))
        await background_idle(client)
        assert began == [run_id]
        assert await record(client, run_id) == [("succeeded", None)]


async def test_every_entry_but_the_unwritten_child_run_has_a_driver():
    """G1c item 17, the census extended (tests/test_lifecycle_census.py checks each named driver is one): every kind a
    backend module writes or runs is driven through these scenarios; the child run, which none writes yet, waits for its
    writer."""
    assert [name for name, entry in CONTRACT.items() if not entry.driver] == [
        name for name, entry in CONTRACT.items() if "writer" in entry.differs] == ["child"]
