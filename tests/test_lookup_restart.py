"""A lookup started again with its record as a close left it: at the launch after a quit (a crash is
tests/test_lifecycle_kill.py's lookup case), or in the same session once a restore that did not go ahead resumes it.
An identifier whose outcome committed before the close is not asked for again and its outcome is not written again;
one asked whose answer was never written, one its sources gave no answer for (unavailable), and one its paper gives
now in place of the one it settled are asked for (slice-1 spec F3a step 3 and 6.1). Its papers come from a reference
file, so no file is read first."""

import asyncio
import json

import pytest

import backend.lookup as lookup
from scholia_app import MockProvider, MockScholarly, openalex_work, run_finished, started
from test_identifier_lookup import ask_of, quick  # noqa: F401  (quick: no pacing, short retries)
from test_materials import project_of, rows
from test_reference_import import imported, ris

pytestmark = pytest.mark.asyncio

FIRST, UNKNOWN, HELD, LAST = (f"10.5555/restart.{name}" for name in ("first", "unknown", "held", "last"))
# OpenAlex has each of them but UNKNOWN, which no service has (not_found); each record has an id of its own
RECORDS = {doi: {**openalex_work(doi, f"The {doi} Record"), "id": f"https://openalex.org/W000000000{n}"}
           for n, doi in enumerate((FIRST, HELD, LAST), start=1)}
OPENALEX = "api.openalex.org"


def papers(*dois):
    return ris(*((f"A Paper {doi}", f"DO  - {doi}\n") for doi in dois))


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


@pytest.mark.xfail(strict=True, reason="a lookup started again at a launch asks again for every identifier its record"
                                       " settled before the app closed (backend/materials.py _look_up)")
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
        run = await run_finished(client, run_id)
        assert (run["status"], run["result"]) == ("succeeded", {"identifiers": 4, "resolved": 3})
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


@pytest.mark.xfail(strict=True, reason="a lookup started again by Harness.resume asks again for every identifier its"
                                       " record settled before the shutdown (backend/materials.py _look_up)")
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


async def test_a_lookup_started_again_after_a_quit_asks_again_for_an_identifier_no_source_answered(tmp_path,
                                                                                                    monkeypatch):
    # FIRST's sources gave no answer before the close (unavailable: OpenAlex three times, then Crossref, which has no
    # record of it): the launch asks for it again, with HELD and LAST, and it resolves; the run succeeds.
    data, mock = tmp_path / "data", MockScholarly(openalex=RECORDS)
    mock.answers = {OPENALEX: [503, 503, 503]}
    project, run_id, ids, _ = await quit_at(data, mock, monkeypatch, (FIRST, HELD, LAST), sent=False)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        run = await run_finished(client, run_id)
        assert (run["status"], run["result"]) == ("succeeded", {"identifiers": 3, "resolved": 3})
        assert asked(mock) == [*[openalex(FIRST)] * 3, crossref(FIRST), openalex(FIRST), openalex(HELD), openalex(LAST)]
        assert await steps(client, run_id) == [(ids[FIRST], "unavailable"), (ids[FIRST], "resolved"),
                                               (ids[HELD], "resolved"), (ids[LAST], "resolved")]
        assert len(await outbound(client)) == len(mock.requests)


async def test_a_lookup_started_again_asks_for_the_identifier_its_paper_gives_now_not_the_one_it_settled(tmp_path):
    # FIRST resolved, then the run left running as a crash before its terminal record leaves it, and its paper's record
    # changed meanwhile to give OTHER (as a re-import would): the launch asks for OTHER, once, and not FIRST again.
    other = "10.5555/restart.other"
    data, mock = tmp_path / "data", MockScholarly(openalex={**RECORDS, other: openalex_work(other, "The Other Record")})
    async with started(data, MockProvider(scholarly=mock)) as client:
        project = await project_of(client)
        result = await imported(client, project, papers(FIRST))
        run_id, [paper] = result["lookup_run_id"], result["imported"]
        assert (await run_finished(client, run_id))["status"] == "succeeded"

        def left_running(conn):
            conn.execute("UPDATE runs SET status = 'running', finished_at = NULL, summary = NULL WHERE id = ?",
                         (run_id,))
            conn.execute("UPDATE materials SET csl = json_set(csl, '$.DOI', ?) WHERE id = ?", (other, paper))
        await asyncio.to_thread(client.state["db"].write, left_running)
    async with started(data, MockProvider(scholarly=mock), setup=False) as client:
        assert (await run_finished(client, run_id))["status"] == "succeeded"
        assert asked(mock) == [openalex(FIRST), openalex(other)]
        assert await steps(client, run_id) == [(paper, "resolved"), (paper, "resolved")]
        assert (await client.get(f"/api/materials/{paper}")).json()["lookup"]["identifier"] == f"doi:{other}"
