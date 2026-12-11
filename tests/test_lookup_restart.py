"""A lookup started again with its record as a close left it: at the launch after a quit or a crash (real kills are in
tests/test_lookup_restart_kill.py and tests/test_lifecycle_kill.py), or in the same session once a restore that did
not go ahead resumes it (slice-1 spec F3a step 3 and 6.1).

A paper is settled when a source answered (resolved or not found) for the identifier it gives now, the version the
lookup was made for is still its file, and, resolved, its row still has its resolution (backend/materials.py
_look_up and _stands). A settled paper is not asked for again and nothing more is written for it; an identifier is
asked for its papers that are not settled. An outcome that was no answer (unavailable), an answer never written, an
identifier a paper gives in place of the one it settled, and a paper whose resolution or file changed since are asked
for or checked again. Each case asserts the requests, in order, against the repository's mock services. Unless a case
says otherwise its papers come from a reference file, so no file is read first."""

import asyncio
import json
import shutil
import threading

import pytest

import backend.extraction as extraction
import backend.lookup as lookup
import backend.runs as runs_module
import synthetic_materials as synthetic
from backend.db import DatabaseClosedError, new_id
from scholia_app import (MockProvider, MockScholarly, background_idle, openalex_work, read_in_process, run_finished,
                         started)
from test_identifier_lookup import ask_of, quick  # noqa: F401  (quick: no pacing, short retries)
from test_materials import added, listing, project_of, rows, until
from test_reference_import import imported, ris

pytestmark = pytest.mark.asyncio

FIRST, UNKNOWN, HELD, LAST = (f"10.5555/restart.{name}" for name in ("first", "unknown", "held", "last"))
OTHER = "10.5555/restart.other"
# OpenAlex has each of them but UNKNOWN, which no service has (not_found); each record has an id of its own
RECORDS = {doi: {**openalex_work(doi, f"The {doi} Record"), "id": f"https://openalex.org/W000000000{n}"}
           for n, doi in enumerate((FIRST, HELD, LAST, OTHER), start=1)}
OPENALEX = "api.openalex.org"
NONE_MD = ("none.md", b"# None\n\nNo identifier in this one.\n")


def papers(*dois):
    return ris(*((f"A Paper {doi}", f"DO  - {doi}\n") for doi in dois))


def uploads(*dois):
    """One Markdown file of the researcher's for each DOI, its text giving it."""
    return [(f"paper{n}.md", f"# Paper {n}\n\nText {n}.\n\ndoi:{doi}\n".encode()) for n, doi in enumerate(dois)]


def openalex(doi):
    return OPENALEX, f"/works/doi:{doi}"


def crossref(doi):
    return "api.crossref.org", f"/works/{doi}"


def asked(mock):
    """What the services were asked, in order: (host, path)."""
    return [(host, path) for host, path, _ in mock.requests]


def held_at(monkeypatch, doi, sent):
    """Hold the lookup at doi's turn until the app closes, once: before its request (sent false), or once its request
    has been answered (sent true), so its answer is never written. Later lookups of doi go on as usual."""
    real, reached = lookup.resolve, asyncio.Event()

    async def resolve(client, scheme, value, pace):
        if value != doi or reached.is_set():
            return await real(client, scheme, value, pace)
        if sent:
            await real(client, scheme, value, pace)
        reached.set()
        await asyncio.Event().wait()  # the app's close cancels it
    monkeypatch.setattr(lookup, "resolve", resolve)
    return reached


async def quit_at(data, mock, monkeypatch, dois, sent, level="normal"):
    """A lookup of a reference file's papers, one for each of dois, closed with the app once it holds at HELD:
    (its project, its run, its papers by DOI, their rows as the close left them)."""
    reached = held_at(monkeypatch, HELD, sent)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client, level=level)
        result = await imported(client, project, papers(*dois))
        if level == "local_only":
            [ask] = await ask_of(client, project)
            assert (await client.post(f"/api/runs/{ask['run_id']}/asks/{ask['ask_id']}",
                                      json={"option": "lookup"})).status_code == 200
        await asyncio.wait_for(reached.wait(), 10)
        ids = dict(zip(dois, result["imported"]))
        before = await rows(client, "SELECT * FROM materials WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
                            json.dumps(result["imported"]))
    return project, result["lookup_run_id"], ids, before


async def steps(client, run_id):
    """The run's steps, in order: (paper, outcome)."""
    return await rows(client, "SELECT json_extract(data, '$.material_id'), json_extract(data, '$.outcome')"
                              " FROM run_events WHERE run_id = ? AND type = 'step_finished' ORDER BY seq", run_id)


async def outbound(client):
    """Each outbound audit row to a scholarly service, in order: (destination, decision, approved)."""
    return [(entry["destination"], entry["decision"], entry["approved"]) for (data,) in await rows(
        client, "SELECT data FROM audit_log WHERE event = 'outbound' AND data ->> 'kind' = 'scholarly_api'"
                " ORDER BY seq") for entry in [json.loads(data)]]


async def ended(client, run_id):
    """(status, result) of the run, once it has ended."""
    run = await run_finished(client, run_id)
    return run["status"], run["result"]


async def left_running(client, run_id, more=None):
    """The run as a crash between its last outcome's commit and its terminal record leaves it, with more(conn)
    written in the same transaction."""
    def write(conn):
        conn.execute("UPDATE runs SET status = 'running', finished_at = NULL, summary = NULL WHERE id = ?", (run_id,))
        if more is not None:
            more(conn)
    await asyncio.to_thread(client.state["db"].write, write)


def doi_of(paper, doi):
    """A paper's record set to give doi (as a re-import or a Merge sets it), in the database."""
    return lambda conn: conn.execute("UPDATE materials SET csl = json_set(csl, '$.DOI', ?) WHERE id = ?", (doi, paper))


async def background_idle_but(client, run_id):
    """Once every background run but run_id (held at its turn) has ended: the index runs its title changes asked for."""
    async def idle():
        return not await rows(client, "SELECT 1 FROM runs WHERE status = 'running' AND id != ?"
                                      " AND waiting IS NOT 'ask'", run_id)
    await until(idle, "the other background runs ended")


async def asks_of(client, project):
    """The project's open questions."""
    return (await listing(client, project))["asks"]


# Started again after a quit, or resumed


@pytest.mark.parametrize("level", ["normal", "local_only"])
@pytest.mark.parametrize("sent", [False, True], ids=["before its request", "its answer lost"])
async def test_a_lookup_started_again_after_a_quit_asks_only_for_what_it_had_not_settled(tmp_path, monkeypatch,
                                                                                         sent, level):
    # Closed at HELD's turn, FIRST resolved and UNKNOWN not found before: the launch asks for HELD (again, when its
    # answer was lost) and LAST, in order, and nothing of FIRST or UNKNOWN; each paper has one outcome in the run, in
    # order; each request one outbound audit row; FIRST's and UNKNOWN's rows are as the close left them (its times and
    # retraction check not written again); a Local only project's question, answered before the close, is not asked
    # again; and the run counts all four identifiers.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    dois = (FIRST, UNKNOWN, HELD, LAST)
    project, run_id, ids, before = await quit_at(data, mock, monkeypatch, dois, sent, level)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 4, "resolved": 3})
        assert asked(mock) == [openalex(FIRST), openalex(UNKNOWN), crossref(UNKNOWN), *[openalex(HELD)] * (1 + sent),
                               openalex(LAST)]
        assert await steps(client, run_id) == [(ids[FIRST], "resolved"), (ids[UNKNOWN], "not_found"),
                                               (ids[HELD], "resolved"), (ids[LAST], "resolved")]
        assert await outbound(client) == [(f"https://{host}:443", "allow", level == "local_only")
                                          for host, _, _ in mock.requests]
        after = {row[0]: row for row in await rows(client, "SELECT * FROM materials WHERE id IN (?, ?) ORDER BY id",
                                                   ids[FIRST], ids[UNKNOWN])}
        assert [row for row in before if row[0] in after] == list(after.values())
        assert await rows(client, "SELECT count(*) FROM run_events WHERE run_id = ? AND type = 'ask'", run_id) == [
            (1 if level == "local_only" else 0,)]


async def test_a_lookup_resumed_after_a_refused_restore_asks_only_for_what_it_had_not_settled(tmp_path, monkeypatch):
    # The same start again in one session: stopped for a shutdown the database outlives, then resumed, as a restore
    # that did not go ahead does (backend/runs.py Harness.resume).
    mock = MockScholarly(openalex=RECORDS)
    reached = held_at(monkeypatch, HELD, sent=False)
    async with started(tmp_path / "data", MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await imported(client, project, papers(FIRST, UNKNOWN, HELD, LAST))
        await asyncio.wait_for(reached.wait(), 10)
        harness = client.state["harness"]
        await harness.shutdown()
        await harness.resume()
        assert (await run_finished(client, result["lookup_run_id"]))["status"] == "succeeded"
        assert asked(mock) == [openalex(FIRST), openalex(UNKNOWN), crossref(UNKNOWN), openalex(HELD), openalex(LAST)]
        ids = dict(zip((FIRST, UNKNOWN, HELD, LAST), result["imported"]))
        assert await steps(client, result["lookup_run_id"]) == [
            (ids[FIRST], "resolved"), (ids[UNKNOWN], "not_found"), (ids[HELD], "resolved"), (ids[LAST], "resolved")]


@pytest.mark.parametrize("twice", [False, True], ids=["", "its paper named twice"])
@pytest.mark.parametrize("level", ["normal", "local_only"])
async def test_a_lookup_whose_every_identifier_was_settled_before_its_final_record_asks_nothing(tmp_path, level,
                                                                                               twice):
    # Every identifier answered, then the run left running as a crash before its terminal record leaves it (and, in
    # one case, its first paper named twice in its inputs): the launch asks nothing, writes nothing on the papers, and
    # ends succeeded counting both identifiers; a Local only project's question is not asked again.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client, level=level)
        result = await imported(client, project, papers(FIRST, UNKNOWN))
        if level == "local_only":
            [ask] = await ask_of(client, project)
            assert (await client.post(f"/api/runs/{ask['run_id']}/asks/{ask['ask_id']}",
                                      json={"option": "lookup"})).status_code == 200
        run_id, ids = result["lookup_run_id"], result["imported"]
        assert (await run_finished(client, run_id))["status"] == "succeeded"
        before = await rows(client, "SELECT * FROM materials ORDER BY id")
        await left_running(client, run_id, (lambda conn: conn.execute(
            "UPDATE runs SET inputs = json_set(inputs, '$.material_ids', json(?)) WHERE id = ?",
            (json.dumps(ids + ids[:1]), run_id))) if twice else None)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 2, "resolved": 1})
        assert asked(mock) == [openalex(FIRST), openalex(UNKNOWN), crossref(UNKNOWN)]
        assert await steps(client, run_id) == [(ids[0], "resolved"), (ids[1], "not_found")]
        assert await rows(client, "SELECT * FROM materials ORDER BY id") == before
        assert len(await outbound(client)) == len(mock.requests)
        assert await rows(client, "SELECT count(*) FROM run_events WHERE run_id = ? AND type = 'ask'", run_id) == [
            (1 if level == "local_only" else 0,)]


async def test_a_lookup_started_again_twice_asks_each_identifier_once(tmp_path, monkeypatch):
    # FIRST unavailable before the first close (at HELD's turn); the second launch resolves FIRST and HELD and is
    # closed with LAST's request answered and not written; the third asks for LAST alone.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    mock.answers = {OPENALEX: [503, 503, 503]}
    project, run_id, ids, _ = await quit_at(data, mock, monkeypatch, (FIRST, UNKNOWN, HELD, LAST), False)
    reached = held_at(monkeypatch, LAST, sent=True)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        await asyncio.wait_for(reached.wait(), 20)
        before = await rows(client, "SELECT * FROM materials ORDER BY id")
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 4, "resolved": 3})
        assert asked(mock) == [*[openalex(FIRST)] * 3, crossref(FIRST), openalex(UNKNOWN), crossref(UNKNOWN),
                               openalex(FIRST), openalex(HELD), openalex(LAST), openalex(LAST)]
        assert await steps(client, run_id) == [
            (ids[FIRST], "unavailable"), (ids[UNKNOWN], "not_found"), (ids[FIRST], "resolved"),
            (ids[HELD], "resolved"), (ids[LAST], "resolved")]
        after = await rows(client, "SELECT * FROM materials WHERE id != ? ORDER BY id", ids[LAST])
        assert after == [row for row in before if row[0] != ids[LAST]]
        assert len(await outbound(client)) == len(mock.requests)


async def test_a_lookup_started_again_after_a_quit_asks_again_for_an_identifier_no_source_answered(tmp_path,
                                                                                                    monkeypatch):
    # FIRST's sources gave no answer before the close (unavailable: OpenAlex three times, then Crossref, which has no
    # record of it): the launch asks for it again, with HELD and LAST, and it resolves; the run succeeds.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    mock.answers = {OPENALEX: [503, 503, 503]}
    project, run_id, ids, _ = await quit_at(data, mock, monkeypatch, (FIRST, HELD, LAST), sent=False)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 3, "resolved": 3})
        assert asked(mock) == [*[openalex(FIRST)] * 3, crossref(FIRST), openalex(FIRST), openalex(HELD), openalex(LAST)]
        assert await steps(client, run_id) == [(ids[FIRST], "unavailable"), (ids[FIRST], "resolved"),
                                               (ids[HELD], "resolved"), (ids[LAST], "resolved")]
        assert len(await outbound(client)) == len(mock.requests)


@pytest.mark.parametrize("at, done", [(FIRST, 1), (HELD, 2)], ids=["first", "once one more is answered"])
async def test_the_settled_identifiers_count_in_the_progress_as_soon_as_the_run_has_read_its_record(tmp_path,
                                                                                                    monkeypatch, at,
                                                                                                    done):
    # FIRST unavailable and UNKNOWN not found before the close at HELD's turn. Held at FIRST's request, the first of
    # its list, the launch already counts UNKNOWN, settled; held at HELD's, FIRST, answered since, as well.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    mock.answers = {OPENALEX: [503, 503, 503]}
    _, run_id, _, _ = await quit_at(data, mock, monkeypatch, (FIRST, UNKNOWN, HELD), False)
    reached = held_at(monkeypatch, at, sent=False)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        await asyncio.wait_for(reached.wait(), 20)
        [run] = (await client.get("/api/activity", params={"run_id": run_id})).json()["runs"]
        assert run["progress"] == {"done": done, "total": 3}


# What a paper gives, and whether its answer still stands


async def test_a_lookup_started_again_asks_for_the_identifier_its_paper_gives_now_not_the_one_it_settled(tmp_path):
    # FIRST resolved, then the run left running as a crash before its terminal record leaves it, and its paper's record
    # changed meanwhile to give OTHER (as a re-import would): the launch asks for OTHER, once, and not FIRST again.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await imported(client, project, papers(FIRST))
        run_id, [paper] = result["lookup_run_id"], result["imported"]
        assert (await run_finished(client, run_id))["status"] == "succeeded"
        await left_running(client, run_id, doi_of(paper, OTHER))
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert (await run_finished(client, run_id))["status"] == "succeeded"
        assert asked(mock) == [openalex(FIRST), openalex(OTHER)]
        assert await steps(client, run_id) == [(paper, "resolved"), (paper, "resolved")]
        assert (await client.get(f"/api/materials/{paper}")).json()["lookup"]["identifier"] == f"doi:{OTHER}"


async def test_an_identifier_another_paper_comes_to_give_is_asked_for_that_paper_alone(tmp_path):
    # Paper a resolved FIRST and b resolved HELD; b's record then gives FIRST. The launch asks FIRST for b (b's row has
    # no answer for it), leaves a as it was, and its result counts the one identifier the batch's papers give now.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await imported(client, project, papers(FIRST, HELD))
        run_id, (a, b) = result["lookup_run_id"], result["imported"]
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 2, "resolved": 2})
        [before] = await rows(client, "SELECT * FROM materials WHERE id = ?", a)
        await left_running(client, run_id, doi_of(b, FIRST))
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 1, "resolved": 1})
        assert asked(mock) == [openalex(FIRST), openalex(HELD), openalex(FIRST)]
        assert await steps(client, run_id) == [(a, "resolved"), (b, "resolved"), (b, "resolved")]
        assert await rows(client, "SELECT * FROM materials WHERE id = ?", a) == [before]


async def test_an_identifier_asked_for_one_paper_is_not_sent_again_once_its_file_is_replaced_though_another_settled_it(
        tmp_path):
    # Paper a settled FIRST; b's record then gives FIRST too, so the launch asks FIRST for b alone. Its first attempt
    # gets no answer, and b is given a file before the next: the gate's check before that attempt is b's, not a's, so
    # the run sends nothing more and records b replaced. (b's new version has a lookup of its own, which asks FIRST
    # once.)
    data = tmp_path / "data"
    async with started(data, MockProvider(scholarly=MockScholarly(openalex=RECORDS))) as client:
        project = await project_of(client)
        result = await imported(client, project, papers(FIRST, HELD))
        run_id, (a, b) = result["lookup_run_id"], result["imported"]
        assert (await run_finished(client, run_id))["status"] == "succeeded"
        await left_running(client, run_id, doi_of(b, FIRST))
    mock = MockScholarly(openalex=RECORDS)
    mock.hold, mock.held, mock.answers = asyncio.Event(), {OPENALEX}, {OPENALEX: [503]}
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        await asyncio.wait_for(mock.started.wait(), 20)  # FIRST's first attempt, for b, is out
        replaced = await added(client, project, NONE_MD, material_id=b)
        mock.hold.set()
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 1, "resolved": 1})
        assert (await run_finished(client, replaced["lookup_run_id"]))["status"] == "succeeded"
        assert asked(mock) == [openalex(FIRST)] * 2  # the run's first attempt, and the new version's lookup
        assert await steps(client, run_id) == [(a, "resolved"), (b, "resolved"), (b, "replaced")]


async def test_an_identifier_a_paper_gives_again_after_another_was_answered_for_it_is_asked_again(tmp_path):
    # One paper's record gives FIRST, then HELD, then FIRST again, each answered by a start of the same run: the
    # run kept one identifier for the paper, so FIRST is asked again for it.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await imported(client, project, papers(FIRST))
        run_id, [paper] = result["lookup_run_id"], result["imported"]
        await ended(client, run_id)
    for doi in (HELD, FIRST):
        async with started(data, MockProvider(scholarly=mock), setup=False) as client:
            await ended(client, run_id)
            await left_running(client, run_id, doi_of(paper, doi))
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 1, "resolved": 1})
        assert asked(mock) == [openalex(FIRST), openalex(HELD), openalex(FIRST)]


async def test_a_paper_whose_resolution_was_cleared_since_its_answer_is_asked_for_again(tmp_path):
    # FIRST resolved, retracted. Its resolution and retraction check are then cleared, its record giving FIRST as
    # before (set in the database, as a Zotero re-import that moved the record away and back leaves the row): the
    # launch asks again and restores both.
    retracted = {**RECORDS, FIRST: {**RECORDS[FIRST], "is_retracted": True}}
    data, mock = tmp_path / "data", MockScholarly(openalex=retracted)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await imported(client, project, papers(FIRST))
        run_id = result["lookup_run_id"]
        await ended(client, run_id)
        assert await rows(client, "SELECT resolved_at IS NULL, retraction FROM materials") == [(0, "retracted")]
        await left_running(client, run_id, lambda conn: conn.execute(
            "UPDATE materials SET resolved_at = NULL, retraction = 'unknown', retraction_checked_at = NULL"))
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 1, "resolved": 1})
        assert await rows(client, "SELECT resolved_at IS NULL, retraction FROM materials") == [(0, "retracted")]
        assert asked(mock) == [openalex(FIRST), openalex(FIRST)]


async def test_a_settled_paper_whose_file_was_replaced_since_is_recorded_replaced_with_no_request(tmp_path,
                                                                                                monkeypatch):
    # Uploads settled FIRST (resolved) and UNKNOWN (not found) before the close at HELD's turn, and both files were
    # replaced (by one with no identifier) before the close: their answers were for the files they had, so the launch
    # checks them again and records them replaced, with no request, and counts FIRST unresolved.
    reached = held_at(monkeypatch, HELD, sent=False)
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await added(client, project, *uploads(FIRST, UNKNOWN, HELD))
        run_id, (a, u, b) = result["lookup_run_id"], [m["id"] for m in result["materials"]]
        await asyncio.wait_for(reached.wait(), 20)
        assert await steps(client, run_id) == [(a, "resolved"), (u, "not_found")]
        for paper in (a, u):
            replaced = await added(client, project, NONE_MD, material_id=paper)
            assert (await run_finished(client, replaced["lookup_run_id"]))["status"] == "succeeded"
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 3, "resolved": 1})
        assert asked(mock) == [openalex(FIRST), openalex(UNKNOWN), crossref(UNKNOWN), openalex(HELD)]
        assert await steps(client, run_id) == [(a, "resolved"), (u, "not_found"), (a, "replaced"), (u, "replaced"),
                                               (b, "resolved")]


async def test_a_paper_that_keeps_an_earlier_runs_resolution_but_got_no_answer_in_this_one_is_asked_again(
        tmp_path, monkeypatch):
    # FIRST resolved by a first run whose HELD got no answer (it failed). Its Retry gets no answer for FIRST either
    # (unavailable), the paper keeping the first run's resolution, and is closed at HELD's turn. The launch asks for
    # FIRST again: an outcome that was no answer settles nothing, whatever the paper's row holds.
    data = tmp_path / "data"
    mock = MockScholarly(openalex={FIRST: RECORDS[FIRST]})  # no record of HELD yet: Crossref is asked, and fails
    mock.answers = {"api.crossref.org": [503] * 3}
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await imported(client, project, papers(FIRST, HELD))
        first, (paper, held) = result["lookup_run_id"], result["imported"]
        assert await ended(client, first) == ("failed", {"reason": "unavailable"})
        assert await steps(client, first) == [(paper, "resolved"), (held, "unavailable")]
        mock.openalex[HELD], mock.answers[OPENALEX] = RECORDS[HELD], [503] * 3  # FIRST's, in the Retry
        reached = held_at(monkeypatch, HELD, sent=False)
        again = (await client.post(f"/api/runs/{first}/retry")).json()["run_id"]
        await asyncio.wait_for(reached.wait(), 20)
        assert await steps(client, again) == [(paper, "unavailable")]
        assert await rows(client, "SELECT resolved_at IS NOT NULL FROM materials WHERE id = ?", paper) == [(1,)]
        made = len(mock.requests)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, again) == ("succeeded", {"identifiers": 2, "resolved": 2})
        assert asked(mock)[made:] == [openalex(FIRST), openalex(HELD)]
        assert await steps(client, again) == [(paper, "unavailable"), (paper, "resolved"), (held, "resolved")]


async def test_a_paper_the_researcher_edited_before_its_answer_came_is_settled_by_it(tmp_path, monkeypatch):
    # The researcher edits an upload's details while FIRST's request is out: the answer, written over details that are
    # the researcher's, sets no resolution. Closed at HELD's turn, the launch does not ask for FIRST again.
    reached = held_at(monkeypatch, HELD, sent=False)
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    mock.hold, mock.held = asyncio.Event(), {OPENALEX}
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await added(client, project, *uploads(FIRST, HELD))
        run_id, (a, b) = result["lookup_run_id"], [m["id"] for m in result["materials"]]
        await asyncio.wait_for(mock.started.wait(), 20)  # FIRST's request is out
        assert (await client.patch(f"/api/materials/{a}", json={"title": "As I Call It"})).status_code == 200
        mock.hold.set()
        await asyncio.wait_for(reached.wait(), 20)
        assert await steps(client, run_id) == [(a, "resolved")]
        assert await rows(client, "SELECT resolved_at IS NULL, checked_by FROM materials WHERE id = ?", a) == [
            (1, "researcher")]
        await background_idle_but(client, run_id)
        [before] = await rows(client, "SELECT * FROM materials WHERE id = ?", a)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 2, "resolved": 2})
        assert asked(mock) == [openalex(FIRST), openalex(HELD)]
        assert await steps(client, run_id) == [(a, "resolved"), (b, "resolved")]
        assert await rows(client, "SELECT * FROM materials WHERE id = ?", a) == [before]


async def test_an_identifier_two_papers_give_settled_for_both_is_not_asked_again(tmp_path, monkeypatch):
    # Two uploads give FIRST (a retracted record); both settled before the close at HELD's turn: the launch asks for
    # HELD alone, and both rows, their retraction flag with them, are as the close left them.
    reached = held_at(monkeypatch, HELD, sent=False)
    data, mock = tmp_path / "data", MockScholarly(openalex={**RECORDS, FIRST: {**RECORDS[FIRST], "is_retracted": True}})
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await added(client, project, *uploads(FIRST, FIRST, HELD))
        run_id, (a, b, c) = result["lookup_run_id"], [m["id"] for m in result["materials"]]
        await asyncio.wait_for(reached.wait(), 20)
        await background_idle_but(client, run_id)
        before = await rows(client, "SELECT * FROM materials WHERE id IN (?, ?) ORDER BY id", a, b)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 2, "resolved": 2})
        assert asked(mock) == [openalex(FIRST), openalex(HELD)]
        assert await steps(client, run_id) == [(a, "resolved"), (b, "resolved"), (c, "resolved")]
        assert await rows(client, "SELECT * FROM materials WHERE id IN (?, ?) ORDER BY id", a, b) == before
        assert await rows(client, "SELECT DISTINCT retraction FROM materials WHERE id IN (?, ?)", a, b) == [
            ("retracted",)]
        await background_idle(client)
        assert await rows(client, "SELECT workflow FROM runs WHERE status = 'running' AND waiting IS NOT 'ask'") == []


async def test_an_identifier_two_papers_gave_one_since_replaced_is_not_asked_again(tmp_path, monkeypatch):
    # FIRST is given by uploads a and b. While its request is out, b's file is replaced: the answer is written for a
    # (resolved) and not for b (replaced). Closed at HELD's turn. The launch has nothing to ask of FIRST: a has its
    # answer, and b's file is still not the one that gave it (checked again and recorded again, with no request).
    reached = held_at(monkeypatch, HELD, sent=False)
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    mock.hold, mock.held = asyncio.Event(), {OPENALEX}
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await added(client, project, *uploads(FIRST, FIRST, HELD))
        run_id, (a, b, c) = result["lookup_run_id"], [m["id"] for m in result["materials"]]
        await asyncio.wait_for(mock.started.wait(), 20)  # FIRST's request is out
        replaced = await added(client, project, NONE_MD, material_id=b)
        assert (await run_finished(client, replaced["lookup_run_id"]))["status"] == "succeeded"
        mock.hold.set()
        await asyncio.wait_for(reached.wait(), 20)
        assert await steps(client, run_id) == [(a, "resolved"), (b, "replaced")]
        await background_idle_but(client, run_id)
        [before] = await rows(client, "SELECT * FROM materials WHERE id = ?", a)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 2, "resolved": 2})
        assert asked(mock) == [openalex(FIRST), openalex(HELD)]
        assert await steps(client, run_id) == [(a, "resolved"), (b, "replaced"), (b, "replaced"), (c, "resolved")]
        assert await rows(client, "SELECT * FROM materials WHERE id = ?", a) == [before]


@pytest.mark.parametrize("source", ["upload", pytest.param("reference_file", marks=pytest.mark.xfail(
    strict=True, reason="a reference file's paper whose details the researcher edited after it resolved is identified"
                        " by its file alone, so a start records no_identifier for it; this test says its lookup"
                        " should stay as it was"))])
async def test_a_settled_paper_the_researcher_then_edited_is_left_as_it_was(tmp_path, monkeypatch, source):
    reached = held_at(monkeypatch, HELD, sent=False)
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        if source == "upload":
            result = await added(client, project, *uploads(FIRST, HELD))
            first = result["materials"][0]["id"]
        else:
            result = await imported(client, project, papers(FIRST, HELD))
            first = result["imported"][0]
        run_id = result["lookup_run_id"]
        await asyncio.wait_for(reached.wait(), 20)
        assert (await client.patch(f"/api/materials/{first}", json={"title": "As I Call It"})).status_code == 200
        await background_idle_but(client, run_id)
        shown = (await client.get(f"/api/materials/{first}")).json()["lookup"]
        assert (shown["outcome"], shown["identifier"]) == ("resolved", f"doi:{FIRST}")
        [before] = await rows(client, "SELECT * FROM materials WHERE id = ?", first)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        await run_finished(client, run_id)
        after = (await client.get(f"/api/materials/{first}")).json()["lookup"]
        assert asked(mock) == [openalex(FIRST), openalex(HELD)]
        assert await rows(client, "SELECT * FROM materials WHERE id = ?", first) == [before]
        assert (after["outcome"], after["identifier"]) == ("resolved", f"doi:{FIRST}")
        assert [step for step in await steps(client, run_id) if step[0] == first] == [(first, "resolved")]


async def test_a_paper_with_no_identifier_has_its_outcome_recorded_once(tmp_path, monkeypatch):
    reached = held_at(monkeypatch, HELD, sent=False)
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await added(client, project, NONE_MD, *uploads(FIRST, HELD))
        run_id, (none, first, held) = result["lookup_run_id"], [m["id"] for m in result["materials"]]
        await asyncio.wait_for(reached.wait(), 20)
        await background_idle_but(client, run_id)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 2, "resolved": 2})
        assert asked(mock) == [openalex(FIRST), openalex(HELD)]
        assert await steps(client, run_id) == [(none, "no_identifier"), (first, "resolved"), (held, "resolved")]
        shown = (await client.get(f"/api/materials/{none}")).json()["lookup"]
        assert (shown["outcome"], shown["identifier"]) == ("no_identifier", None)


async def test_a_paper_deleted_while_the_restarted_run_works_ends_it_and_leaves_the_settled_papers(tmp_path,
                                                                                                 monkeypatch):
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    project, run_id, ids, before = await quit_at(data, mock, monkeypatch, (FIRST, UNKNOWN, HELD, LAST), False)
    reached = held_at(monkeypatch, LAST, sent=False)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        await asyncio.wait_for(reached.wait(), 20)
        assert (await client.delete(f"/api/materials/{ids[LAST]}")).status_code in (200, 204)
        run = await run_finished(client, run_id)
        assert (run["status"], run["cancel_reason"]) == ("cancelled", "revoked")
        assert asked(mock) == [openalex(FIRST), openalex(UNKNOWN), crossref(UNKNOWN), openalex(HELD)]
        was = {row[0]: row for row in before}
        for paper in (ids[FIRST], ids[UNKNOWN]):
            assert await rows(client, "SELECT * FROM materials WHERE id = ?", paper) == [was[paper]]
        assert await rows(client, "SELECT count(*) FROM materials WHERE id = ?", ids[LAST]) == [(0,)]
        assert await steps(client, run_id) == [(ids[FIRST], "resolved"), (ids[UNKNOWN], "not_found"),
                                               (ids[HELD], "resolved")]


# A paper that was not read


def stopped_reading(monkeypatch, file):
    """Read in this process, file's first reading going on until it is stopped; its reading tried again reads it
    (`readings`: what was read, in order). The others are read as usual."""
    real, readings = extraction.extract, []

    def held(data, kind, stop=lambda: None, progress=lambda d, t: None):
        readings.append(data)
        while data == file and readings.count(file) == 1:  # until it is stopped
            stop()
            threading.Event().wait(0.01)
        return real(data, kind, stop, progress)

    read_in_process(monkeypatch)
    monkeypatch.setattr(extraction, "extract", held)
    return readings


async def test_a_paper_recorded_not_read_whose_record_then_gives_a_doi_is_asked_for(tmp_path, monkeypatch):
    # A reference file's paper with no identifier is given a file whose reading is stopped: its lookup records it not
    # read. Its record then gains a DOI with no reading committed (set in the database, as a confirmed Merge sets it),
    # and the run is left running as a crash before its terminal record leaves it. The launch asks for the DOI.
    file = b"# Plain\n\nNo identifier here.\n"
    stopped_reading(monkeypatch, file)
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        [paper] = (await imported(client, project, ris(("A Paper With None", ""))))["imported"]
        result = await added(client, project, ("r.md", file), material_id=paper)
        run_id = result["lookup_run_id"]
        stop = await client.post(f"/api/runs/{result['materials'][0]['run_id']}/cancel")
        assert stop.json()["status"] == "cancelled"
        assert await ended(client, run_id) == ("failed", {"reason": "not_read"})
        assert await steps(client, run_id) == [(paper, "not_read")]
        await left_running(client, run_id, doi_of(paper, FIRST))
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 1, "resolved": 1})
        assert asked(mock) == [openalex(FIRST)]
        assert await steps(client, run_id) == [(paper, "not_read"), (paper, "resolved")]


async def test_a_paper_recorded_not_read_and_then_looked_up_by_its_own_run_is_asked_for_again(tmp_path, monkeypatch):
    # A stated limit, pinned as it is: the batch's lookup records the PDF not read (its reading was stopped) and holds
    # at another identifier. The reading, tried again, commits and records the PDF's own lookup, which asks its DOI and
    # resolves it. The app closes. The launch starts the batch's run again, which finds the PDF read and asks the same
    # DOI a second time; it ends succeeded.
    slow, doi = synthetic.paper_pdf(), synthetic.DOI
    readings = stopped_reading(monkeypatch, slow)
    reached = held_at(monkeypatch, HELD, sent=False)
    data = tmp_path / "data"
    mock = MockScholarly(openalex={**RECORDS, doi: openalex_work(doi, "The Slow Paper, Resolved")})
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await added(client, project, ("paper.pdf", slow), *uploads(HELD))
        batch, (first, held_paper) = result["lookup_run_id"], result["materials"]
        await until(lambda: readings.count(slow), "the PDF's reading began")
        assert (await client.post(f"/api/runs/{first['run_id']}/cancel")).json()["status"] == "cancelled"
        await asyncio.wait_for(reached.wait(), 20)  # the batch's lookup recorded the PDF not read, and holds
        assert await steps(client, batch) == [(first["id"], "not_read")]
        again = await client.post(f"/api/runs/{first['run_id']}/retry")
        assert again.status_code == 201
        assert (await run_finished(client, again.json()["run_id"]))["status"] == "succeeded"  # its reading committed
        await background_idle_but(client, batch)  # and the lookup that commit recorded has asked for its DOI
        assert asked(mock) == [openalex(doi)]
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, batch) == ("succeeded", {"identifiers": 2, "resolved": 2})
        await background_idle(client)
        assert asked(mock) == [openalex(doi), openalex(doi), openalex(HELD)]  # the limit: its DOI a second time
        assert await steps(client, batch) == [(first["id"], "not_read"), (first["id"], "resolved"),
                                              (held_paper["id"], "resolved")]
        assert [(status, json.loads(summary)) for status, summary in await rows(
            client, "SELECT status, summary FROM runs WHERE workflow = 'lookup' ORDER BY rowid")] == [
            ("succeeded", {"identifiers": 2, "resolved": 2}), ("succeeded", {"identifiers": 1, "resolved": 1})]


# A Local only project's question


def read_again(client, version, doi):
    """The version read again by its extractor, its text now giving doi (as tests/test_identifier_lookup.py's
    test_a_restarted_lookup_whose_identifiers_changed_asks_again does for a PDF)."""
    def write(conn):
        (sha,) = conn.execute("SELECT file_sha256 FROM material_versions WHERE id = ?", (version,)).fetchone()
        extraction_id = new_id()
        conn.execute("INSERT INTO extractions (id, file_sha256, extractor, extractor_version, status, pages,"
                     " ocr_pages) VALUES (?, ?, ?, ?, 'complete', 1, 0)",
                     (extraction_id, sha, *extraction.extractor_of(extraction.MARKDOWN)))
        conn.execute("INSERT INTO passages (id, extraction_id, ordinal, page, kind, text) VALUES (?, ?, 0, 1,"
                     " 'paragraph', ?)", (new_id(), extraction_id, f"doi:{doi}"))
    return asyncio.to_thread(client.state["db"].write, write)


@pytest.mark.parametrize("option", ["lookup", "skip"])
@pytest.mark.parametrize("change", ["another in its place", "one more"])
async def test_a_local_only_lookup_whose_identifiers_changed_since_the_answer_asks_before_any_is_sent(
        tmp_path, monkeypatch, change, option):
    # The answer covered FIRST and HELD. FIRST settled under it; closed at HELD's turn, HELD never sent. Before the
    # close a file read again gives OTHER: in HELD's place (the set changes, its size does not), or from a paper that
    # gave none (the set grows). The launch asks again, naming the services and the batch's identifiers as they are
    # now, and sends nothing on the first answer: answered skip, it ends declined with FIRST the only request ever
    # made; answered lookup, it sends what is left, once each, and never FIRST again.
    reached = held_at(monkeypatch, HELD, sent=False)
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client, level="local_only")
        result = await added(client, project, *uploads(FIRST, HELD), NONE_MD)
        [ask] = await ask_of(client, project)
        assert ask["params"]["identifiers"] == 2
        assert (await client.post(f"/api/runs/{ask['run_id']}/asks/{ask['ask_id']}",
                                  json={"option": "lookup"})).status_code == 200
        await asyncio.wait_for(reached.wait(), 20)
        run_id, (first, held, none) = result["lookup_run_id"], result["materials"]
        await read_again(client, (held if change == "another in its place" else none)["version_id"], OTHER)
    left = [OTHER] if change == "another in its place" else [HELD, OTHER]
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        [again] = await ask_of(client, project)
        assert again["run_id"] == run_id and again["ask_id"] != ask["ask_id"]
        assert (again["params"]["services"], again["params"]["identifiers"]) == (["crossref", "openalex"],
                                                                                 1 + len(left))
        assert asked(mock) == [openalex(FIRST)]
        answer = await client.post(f"/api/runs/{run_id}/asks/{again['ask_id']}", json={"option": option})
        assert answer.status_code == 200
        run = await run_finished(client, run_id)
        if option == "skip":  # it ended on the answer: a build that sent without it would have sent by now
            assert (run["status"], run["cancel_reason"], run["result"]) == ("cancelled", "researcher",
                                                                           {"reason": "declined"})
            assert asked(mock) == [openalex(FIRST)]
        else:
            assert (run["status"], run["result"]) == ("succeeded", {"identifiers": 1 + len(left),
                                                                    "resolved": 1 + len(left)})
            assert asked(mock) == [openalex(FIRST), *[openalex(doi) for doi in left]]
            assert [approved for _, _, approved in await outbound(client)] == [True] * (1 + len(left))
        assert [step for step in await steps(client, run_id) if step[0] == first["id"]] == [(first["id"], "resolved")]


@pytest.mark.xfail(strict=True, reason="a Local only lookup asks its question again whenever the batch's identifiers"
                                       " changed, also when nothing is left to send; this test says it should not ask"
                                       " then")
async def test_a_local_only_lookup_with_nothing_left_to_send_asks_nothing(tmp_path):
    # FIRST and UNKNOWN settled, the terminal record lost, and UNKNOWN's record lost its DOI meanwhile: the launch has
    # nothing to send. This says it then asks nothing.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client, level="local_only")
        result = await imported(client, project, papers(FIRST, UNKNOWN))
        [ask] = await ask_of(client, project)
        assert (await client.post(f"/api/runs/{ask['run_id']}/asks/{ask['ask_id']}",
                                  json={"option": "lookup"})).status_code == 200
        run_id, (_, unknown) = result["lookup_run_id"], result["imported"]
        assert (await run_finished(client, run_id))["status"] == "succeeded"
        await left_running(client, run_id, lambda conn: conn.execute(
            "UPDATE materials SET csl = json_remove(csl, '$.DOI') WHERE id = ?", (unknown,)))
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        async def asks_or_ended():  # until it asks, or ends
            asks = await asks_of(client, project)
            [run] = (await client.get("/api/activity", params={"run_id": run_id})).json()["runs"]
            return (asks, run["status"]) if asks or run["status"] != "running" else None
        assert await until(asks_or_ended, "the run asked or ended") == ([], "succeeded")
        assert asked(mock) == [openalex(FIRST), openalex(UNKNOWN), crossref(UNKNOWN)]


# A start that takes the work while the start before is still writing, and a folder older than an answer


def held_write(monkeypatch, db, which, fails=False):
    """db.write, holding the first write of fn for which which(fn) holds in its worker, before the database admits it,
    until `gate` is set, then making it, or failing it as a database closed on it (fails): (entered, gate)."""
    entered, gate, real = threading.Event(), threading.Event(), db.write

    def write(fn, *args, **kwargs):
        if which(fn) and not entered.is_set():
            entered.set()
            assert gate.wait(30), "never let go"
            if fails:
                raise DatabaseClosedError("the database is closed")
        return real(fn, *args, **kwargs)
    monkeypatch.setattr(db, "write", write)
    return entered, gate


async def test_a_stop_that_comes_while_an_answer_is_being_written_and_the_write_fails_ends_the_run_stopped(
        tmp_path, monkeypatch):
    # FIRST's answer is in its worker when the researcher stops the run; the write then fails. The run ends stopped,
    # with the researcher's reason, in this session, and nothing is asked after the Stop.
    monkeypatch.setattr(runs_module, "CANCEL_WAIT_SECONDS", 0.2)
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        entered, gate = held_write(monkeypatch, client.state["db"],
                                   lambda fn: "guarded" in getattr(fn, "__qualname__", ""), fails=True)
        try:
            project = await project_of(client)
            run_id = (await imported(client, project, papers(FIRST, LAST)))["lookup_run_id"]
            assert await asyncio.to_thread(entered.wait, 20)
            assert (await client.post(f"/api/runs/{run_id}/cancel")).status_code == 200
        finally:
            gate.set()
        run = await run_finished(client, run_id)
        assert (run["status"], run["cancel_reason"]) == ("cancelled", "researcher")
        assert asked(mock) == [openalex(FIRST)]
        assert await steps(client, run_id) == []


async def test_an_answer_written_after_a_shutdown_began_ends_the_start_with_nothing_more_sent(tmp_path, monkeypatch):
    # FIRST's answer is in its worker, waiting for the database, when the harness is shut down (its wait cut short).
    # Once the write lands, the start ends there: LAST is not asked, and the run's record reads running, with FIRST's
    # step alone, for the next start.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        harness = client.state["harness"]
        entered, gate = held_write(monkeypatch, client.state["db"],
                                   lambda fn: "guarded" in getattr(fn, "__qualname__", ""))
        try:
            project = await project_of(client)
            result = await imported(client, project, papers(FIRST, LAST))
            run_id, (first, _) = result["lookup_run_id"], result["imported"]
            assert await asyncio.to_thread(entered.wait, 20)
            task = harness.registry.runs[run_id].task
            assert await harness.shutdown(timeout=0.2) == 1  # the start still waits for its write
        finally:
            gate.set()
        await asyncio.wait_for(asyncio.wait({task}), 20)
        assert asked(mock) == [openalex(FIRST)]
        assert await rows(client, "SELECT status FROM runs WHERE id = ?", run_id) == [("running",)]
        assert await steps(client, run_id) == [(first, "resolved")]


async def test_an_answer_still_being_written_when_the_run_is_resumed_is_not_asked_for_again(tmp_path, monkeypatch):
    # FIRST's answer is in its worker, waiting for the database, when the harness is shut down for a restore that does
    # not go ahead, and resumed. The start that takes the run's work asks for FIRST only if it did not wait for that
    # write: it must find the answer written, ask for LAST alone and leave one step for FIRST.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    again, last, real_resolve, calls = asyncio.Event(), asyncio.Event(), lookup.resolve, []

    async def resolve(client, scheme, value, pace):
        calls.append(value)
        if calls.count(FIRST) == 2:
            again.set()
        if value == LAST:
            last.set()
            await asyncio.Event().wait()  # held until the app closes
        return await real_resolve(client, scheme, value, pace)
    monkeypatch.setattr(lookup, "resolve", resolve)
    async with started(data, MockProvider(scholarly=mock)) as client:
        harness = client.state["harness"]
        entered, gate = held_write(monkeypatch, client.state["db"],
                                   lambda fn: "guarded" in getattr(fn, "__qualname__", ""))
        try:
            project = await project_of(client)
            result = await imported(client, project, papers(FIRST, LAST))
            run_id, (first, _) = result["lookup_run_id"], result["imported"]
            assert await asyncio.to_thread(entered.wait, 20)
            await harness.shutdown(timeout=0.5)
            await harness.resume()
            # A start that did not wait for the write asks FIRST again now; one that waits cannot have started. A
            # bounded wait, which on a right build always runs out.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(again.wait(), 2)
        finally:
            gate.set()
        await asyncio.wait_for(last.wait(), 20)
        assert asked(mock) == [openalex(FIRST)]
        assert await steps(client, run_id) == [(first, "resolved")]


async def test_a_local_only_question_written_late_by_the_start_before_is_not_the_one_the_resumed_start_goes_by(
        tmp_path, monkeypatch):
    # The first start's question is in its worker, waiting for the database, when the harness is shut down and resumed
    # (a restore that did not go ahead). Meanwhile the paper's record comes to give OTHER. The resumed start may send
    # OTHER only under an answer to a question raised for OTHER.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    async with started(data, MockProvider(scholarly=mock)) as client:
        db, harness = client.state["db"], client.state["harness"]
        real_write = db.write
        entered, gate = held_write(monkeypatch, db, lambda fn: getattr(fn, "__name__", "") == "ask_again")
        try:
            project = await project_of(client, level="local_only")
            result = await imported(client, project, papers(FIRST))
            run_id, [paper] = result["lookup_run_id"], result["imported"]
            assert await asyncio.to_thread(entered.wait, 20)
            await harness.shutdown(timeout=0.5)
            await asyncio.to_thread(real_write, doi_of(paper, OTHER))
            await harness.resume()
            # A start that did not wait raises its own question now; one that waits cannot have started. A bounded
            # wait, which on a right build always runs out.
            with pytest.raises(AssertionError, match="not within"):
                await until(lambda: asks_of(client, project), "a question", timeout=2)
        finally:
            gate.set()

        async def two_raised_and_one_open():  # the late question lands, and the run asks afresh for OTHER
            raised = await rows(client, "SELECT count(*) FROM run_events WHERE run_id = ? AND type = 'ask'", run_id)
            now = await asks_of(client, project)
            return now if now and raised[0][0] >= 2 else None
        [ask] = await until(two_raised_and_one_open, "the question asked for OTHER")
        answer = await client.post(f"/api/runs/{run_id}/asks/{ask['ask_id']}", json={"option": "lookup"})
        assert answer.status_code == 200
        await ended(client, run_id)
        [(covers,)] = await rows(client, "SELECT json_extract(inputs, '$.covers') FROM runs WHERE id = ?", run_id)
        assert asked(mock) == [openalex(OTHER)]
        assert json.loads(covers) == {"ask_id": ask["ask_id"], "identifiers": [f"doi:{OTHER}"]}


async def test_a_copy_of_the_folder_taken_before_an_answer_asks_for_it(tmp_path, monkeypatch):
    # A stated limit, shown without a restore: the data folder copied while the app is closed with the run at FIRST's
    # turn stands in for a backup that predates FIRST's answer. The original goes on and settles FIRST; the copy,
    # opened, asks for FIRST, because its own record holds no answer.
    data, copy = tmp_path / "data", tmp_path / "copy"
    mock, other = MockScholarly(openalex=RECORDS), MockScholarly(openalex=RECORDS)
    reached = held_at(monkeypatch, FIRST, sent=False)
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        run_id = (await imported(client, project, papers(FIRST, LAST)))["lookup_run_id"]
        await asyncio.wait_for(reached.wait(), 20)
    shutil.copytree(data, copy)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 2, "resolved": 2})
    async with started(copy, MockProvider(scholarly=other), setup=False) as client:
        assert await ended(client, run_id) == ("succeeded", {"identifiers": 2, "resolved": 2})
    assert asked(mock) == asked(other) == [openalex(FIRST), openalex(LAST)]
