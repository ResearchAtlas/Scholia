"""Detached post-answer work: title runs, their guard, cancel, and the recovery rules.

A title run is written in the turn's primary commit and runs outside the turn.
It writes the title only if the conversation's title is unchanged since the run
was queued (title_rev) and was not set by the researcher. On every start it
finishes from a recorded step with no model call, restarts while it has made
fewer than 2 attempts, or is marked interrupted; a finished run never re-runs.
Crash kill points are in test_durability_kill.py.
"""

import asyncio
import contextlib
import inspect
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from backend.budget_router import MODEL_TIERS
from backend.db import new_id
from scholia_app import FakeKeyring, MockProvider, background_idle, events, send, started

pytestmark = pytest.mark.asyncio


async def new_conversation(client, **body):
    return (await client.post("/api/conversations", json=body)).json()["id"]


async def rows(client, sql, *args):
    return await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(sql, args).fetchall())


async def title_run(client):
    [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE kind = 'background' AND workflow = 'title'")
    return run_id


async def wait_for(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def hold_titles(provider, text="A generated title"):
    release = asyncio.Event()

    async def reply(body):
        await release.wait()
        return provider.answer(text, cost=0.0003)

    provider.title_replies.append(reply)
    return release


async def conversation(client, conversation_id):
    return (await client.get(f"/api/conversations/{conversation_id}")).json()


async def test_the_first_answer_queues_one_title_run_that_counts_toward_the_project_only(tmp_path):
    provider = MockProvider()
    provider.title_replies.append(provider.answer("Cohort studies explained", cost=0.0003))
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await background_idle(client)
        await send(client, conversation_id, "and a second question")
        await background_idle(client)

        found = await conversation(client, conversation_id)
        assert (found["title"], found["title_source"], found["title_rev"]) == ("Cohort studies explained", "generated", 1)
        assert len(provider.titles) == 1  # the second turn queued no title
        assert provider.titles[0]["messages"][1]["content"] == "What is a cohort study?"  # the researcher's words only
        run_id = await title_run(client)
        assert await rows(client, "SELECT status, attempts, settled_cost_usd, conversation_id, source_turn_id IS NOT NULL"
                                  " FROM runs WHERE id = ?", run_id) == [("succeeded", 1, 0.0003, None, 1)]
        assert await rows(client, "SELECT paying_conversation_id, settled_usd, basis FROM budget_reservations"
                                  " WHERE run_id = ?", run_id) == [(None, 0.0003, "reported")]
        activity = (await client.get("/api/activity")).json()["runs"]
        assert [(r["workflow"], r["status"], r["cost_usd"], r["project_kind"]) for r in activity
                if r["workflow"] == "title"] == [("title", "succeeded", 0.0003, "general")]


async def test_a_conversation_named_by_the_researcher_gets_no_title_run(tmp_path):
    async with started(tmp_path / "data") as client:
        conversation_id = await new_conversation(client, title="My own name")
        await send(client, conversation_id)
        await background_idle(client)
        assert await rows(client, "SELECT count(*) FROM runs WHERE kind = 'background' AND workflow = 'title'") == [(0,)]
        assert (await conversation(client, conversation_id))["title"] == "My own name"


@pytest.mark.parametrize("new_title", ["Renamed by me", "A generated title"])
async def test_a_rename_while_the_title_run_waits_wins_even_with_the_same_text(tmp_path, new_title):
    provider = MockProvider()
    release = hold_titles(provider)
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await wait_for(lambda: provider.titles)
        renamed = (await client.put(f"/api/conversations/{conversation_id}", json={"title": new_title})).json()
        assert (renamed["title_source"], renamed["title_rev"]) == ("researcher", 1)
        release.set()
        await background_idle(client)

        found = await conversation(client, conversation_id)
        assert (found["title"], found["title_source"], found["title_rev"]) == (new_title, "researcher", 1)
        assert await rows(client, "SELECT status FROM runs WHERE kind = 'background' AND workflow = 'title'") == [
            ("succeeded",)]


async def test_the_next_message_is_accepted_while_the_title_runs(tmp_path):
    provider = MockProvider()
    release = hold_titles(provider)
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await wait_for(lambda: provider.titles)
        assert (await send(client, conversation_id, "next"))[-1]["status"] == "succeeded"
        release.set()
        await background_idle(client)
        assert (await conversation(client, conversation_id))["title"] == "A generated title"


async def test_stop_on_the_turn_leaves_its_title_run_and_cancel_in_the_list_stops_it(tmp_path):
    provider = MockProvider()
    hold_titles(provider)  # never released
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        turn = (await send(client, conversation_id))[0]["run_id"]
        await wait_for(lambda: provider.titles)
        title = await title_run(client)

        assert (await client.post(f"/api/runs/{turn}/cancel")).json()["status"] == "succeeded"
        assert client.state["harness"].registry.is_active(title)  # Stop on the turn left it running

        assert (await client.post(f"/api/runs/{title}/cancel")).json()["status"] == "cancelled"
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", title) == [
            ("cancelled", "researcher")]
        [(estimate, settled, basis)] = await rows(
            client, "SELECT estimate_usd, settled_usd, basis FROM budget_reservations WHERE run_id = ?", title)
        assert (settled, basis) == (estimate, "estimated")
        assert (await conversation(client, conversation_id))["title"] is None


async def test_deleting_the_conversation_while_its_title_run_waits_recreates_nothing(tmp_path):
    provider = MockProvider()
    release = hold_titles(provider)
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await wait_for(lambda: provider.titles)
        title = await title_run(client)
        [(project,)] = await rows(client, "SELECT project_id FROM conversations")

        assert (await client.delete(f"/api/conversations/{conversation_id}")).json() == {"ok": True}
        release.set()
        await background_idle(client)

        assert await rows(client, "SELECT count(*) FROM conversations") == [(0,)]
        assert await rows(client, "SELECT count(*) FROM runs") == [(0,)]
        assert (await client.get(f"/api/conversations/{conversation_id}")).status_code == 404
        # Both calls' spending stays in the project, without links, settled once.
        spending = await rows(client, "SELECT run_id, paying_conversation_id, project_id, status FROM budget_reservations"
                                      " WHERE settled_usd > 0")  # the memory extraction's free call aside (S1-21a)
        assert sorted(spending) == [(None, None, project, "settled")] * 2
        assert not client.state["harness"].registry.is_active(title)


async def test_a_failed_title_call_fails_only_the_title_run(tmp_path):
    provider = MockProvider()
    provider.title_replies.append((500, {"error": {"message": "boom"}}))
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        assert (await send(client, conversation_id))[-1]["status"] == "succeeded"
        await background_idle(client)
        assert await rows(client, "SELECT status FROM runs WHERE kind = 'background' AND workflow = 'title'") == [
            ("failed",)]
        found = await conversation(client, conversation_id)
        assert (found["title"], found["turns"][0]["status"]) == (None, "succeeded")


async def test_a_title_reply_holding_half_a_surrogate_pair_ends_its_run_with_the_replacement_character(tmp_path):
    # PR 57's Fable recheck (P3): a provider's JSON escape gave half a pair, the terminal write could not store it, and
    # the title run stayed running for good. A model's text gets the replacement character, as a file's text does.
    provider = MockProvider()
    provider.title_replies.append((200, b'{"choices": [{"message": {"role": "assistant", "content": "Wage \\ud83d floors"}}],'
                                        b' "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5,'
                                        b' "cost": 0.0003}}'))
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        assert (await send(client, conversation_id))[-1]["status"] == "succeeded"
        await background_idle(client)
        assert await rows(client, "SELECT status FROM runs WHERE kind = 'background' AND workflow = 'title'") == [
            ("succeeded",)]
        assert (await conversation(client, conversation_id))["title"] == "Wage \ufffd floors"


# The recovery rules, applied when the app starts


async def seed_title_run(client, conversation_id, *, attempts, status="running", recorded=None, outcome="ok"):
    """A title run as a crash would leave it; recorded is the output of a finished step."""
    run_id = new_id()

    def write(conn):
        project, rev = conn.execute("SELECT project_id, title_rev FROM conversations WHERE id = ?",
                                    (conversation_id,)).fetchone()
        (turn,) = conn.execute("SELECT run_id FROM turns WHERE conversation_id = ?", (conversation_id,)).fetchone()
        conn.execute(
            "INSERT INTO runs (id, project_id, kind, workflow, source_turn_id, attempts, status, inputs)"
            " VALUES (?, ?, 'background', 'title', ?, ?, ?, ?)",
            (run_id, project, turn, attempts, status, json.dumps({
                "conversation_id": conversation_id, "title_rev": rev, "provider": "openrouter",
                "model": MODEL_TIERS["mid"][0]})))  # a model OpenRouter offers by default (Recommended)
        if recorded is not None:
            step = {"step": 0, "outcome": outcome, **({"output": recorded} if outcome == "ok" else {})}
            conn.execute("INSERT INTO run_events (run_id, seq, type, data) VALUES (?, 0, 'step_finished', ?)",
                         (run_id, json.dumps(step)))
    await asyncio.to_thread(client.state["db"].write, write)
    return run_id


@pytest.mark.parametrize("attempts, recorded, calls, status, title", [
    (1, "Recorded title", 0, "succeeded", "Recorded title"),  # finished from the record, no model call
    (2, "Recorded title", 0, "succeeded", "Recorded title"),
    (1, "malformed", 0, "failed", None),  # a recorded failure is finished from the record too, never retried
    (0, None, 1, "succeeded", "A short title"),  # restarted
    (1, None, 1, "succeeded", "A short title"),  # its second and last attempt
    (2, None, 0, "interrupted", None),  # no attempt left
])
async def test_a_background_run_left_running_follows_the_recovery_rules(tmp_path, attempts, recorded, calls, status, title):
    data, keyring = tmp_path / "data", FakeKeyring()
    async with started(data, keyring=keyring) as client:
        conversation_id = await new_conversation(client, title="Named first, so no title run is queued")
        await send(client, conversation_id)
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE conversations SET title = NULL, title_source = NULL"))
        failed = recorded == "malformed"
        run_id = await seed_title_run(client, conversation_id, attempts=attempts, recorded=recorded,
                                      outcome="malformed" if failed else "ok")

    provider = MockProvider()
    async with started(data, provider, keyring=keyring, setup=False) as client:
        await background_idle(client)
        assert len(provider.titles) == calls
        assert await rows(client, "SELECT status, attempts FROM runs WHERE id = ?", run_id) == [
            (status, attempts + calls)]
        assert (await conversation(client, conversation_id))["title"] == title


async def test_a_finished_background_run_never_runs_again(tmp_path):
    data, keyring = tmp_path / "data", FakeKeyring()
    async with started(data, keyring=keyring) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await background_idle(client)
        run_id = await title_run(client)
    provider = MockProvider()
    async with started(data, provider, keyring=keyring, setup=False) as client:
        await background_idle(client)
        assert provider.chats == []
        assert await rows(client, "SELECT status, attempts FROM runs WHERE id = ?", run_id) == [("succeeded", 1)]


async def test_cancelling_a_title_run_twice_ends_it_once_and_it_never_restarts(tmp_path):
    provider = MockProvider()
    hold_titles(provider)  # never released
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await wait_for(lambda: provider.titles)
        title = await title_run(client)
        first = (await client.post(f"/api/runs/{title}/cancel")).json()
        second = (await client.post(f"/api/runs/{title}/cancel")).json()
        assert first["status"] == second["status"] == "cancelled"
        await background_idle(client)
        await client.state["harness"].kick_background()  # nothing left to start
        await background_idle(client)
        assert len(provider.titles) == 1
        assert await rows(client, "SELECT status, attempts FROM runs WHERE id = ?", title) == [("cancelled", 1)]
        assert (await client.post(f"/api/runs/{title}/cancel")).json()["status"] == "cancelled"


async def test_a_second_message_while_the_title_is_pending_queues_no_second_title(tmp_path):
    provider = MockProvider()
    release = hold_titles(provider, text="The first title")
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id, "first")
        await wait_for(lambda: provider.titles)
        await send(client, conversation_id, "second")
        release.set()
        await background_idle(client)
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'title'") == [(1,)]
        assert len(provider.titles) == 1
        assert (await conversation(client, conversation_id))["title"] == "The first title"


async def test_a_provider_named_with_a_colon_titles_its_conversations(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        settings = (await client.get("/api/settings")).json()
        response = await client.put("/api/settings", json={"hash": settings["hash"], "updates": {
            '"providers"."lab:v2".kind': "openai-compatible", '"providers"."lab:v2".base_url': "http://127.0.0.1:9/v1"}})
        assert response.status_code == 200, response.text
        assert (await client.put("/api/keys/lab:v2", json={"key": "k"})).status_code == 200
        conversation_id = await new_conversation(client)
        assert (await send(client, conversation_id, provider="lab:v2", model="m:1"))[-1]["status"] == "succeeded"
        await background_idle(client)
        assert await rows(client, "SELECT status FROM runs WHERE workflow = 'title'") == [("succeeded",)]
        assert provider.titles[0]["model"] == "m:1"


@pytest.mark.parametrize("ended", ["failed", "cancelled", "interrupted"])
async def test_a_title_run_that_ended_without_a_title_is_never_replaced(tmp_path, ended):
    provider = MockProvider()
    provider.title_replies.append((500, {"error": {"message": "boom"}}))
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await background_idle(client)
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE runs SET status = ? WHERE workflow = 'title'", (ended,)))
        await send(client, conversation_id, "another message")
        await background_idle(client)
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'title'") == [(1,)]
        assert len(provider.titles) == 1


async def test_a_cancel_that_arrives_before_the_title_is_written_wins(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)

        async def cancel_then_answer(body):  # the Stop arrives while the title is on its way back
            active = client.state["harness"].registry.runs[await title_run(client)]
            active.cancel_reason = "researcher"
            active.cancel_requested.set()
            return provider.answer("Too late", cost=0.0003)

        provider.title_replies.append(cancel_then_answer)
        await send(client, conversation_id)
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE workflow = 'title'") == [
            ("cancelled", "researcher")]
        assert (await conversation(client, conversation_id))["title"] is None
        # Its call finished and reported its cost, which is kept, once.
        [(basis,)] = await rows(client, "SELECT basis FROM budget_reservations WHERE run_id = ?", await title_run(client))
        assert basis == "reported"


@pytest.mark.parametrize("status", ["interrupted", "failed", "succeeded"])
async def test_every_finishing_write_of_a_background_run_honours_a_cancel_that_came_first(tmp_path, status):
    from backend.runs import ActiveRun
    async with started(tmp_path / "data") as client:
        conversation_id = await new_conversation(client, title="Named first, so no title run is queued")
        await send(client, conversation_id)
        run_id = await seed_title_run(client, conversation_id, attempts=2)
        active = ActiveRun(run_id, "background", None)
        active.cancel_reason = "researcher"
        active.cancel_requested.set()  # the Stop came while the finishing write was queued
        harness = client.state["harness"]
        await asyncio.to_thread(client.state["db"].write, lambda conn: harness._finish_background(
            conn, active, status, "Too late" if status == "succeeded" else None,
            {"conversation_id": conversation_id, "title_rev": 0}))
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("cancelled", "researcher")]
        assert (await conversation(client, conversation_id))["title"] == "Named first, so no title run is queued"


async def test_a_stop_that_comes_while_the_title_commits_is_told_the_title_was_written(tmp_path, monkeypatch):
    import threading
    from backend import runs as runs_module
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        checked, resume = threading.Event(), threading.Event()
        real = runs_module.Harness._finish_background

        def paused_after_the_check(self, conn, active, *args, **kwargs):
            # the title run only: the turn's memory extraction, another background run, may finish first (CI run
            # 44790842779, where it took this pause and the title run then met the cancel)
            title_run = conn.execute("SELECT workflow FROM runs WHERE id = ?", (active.run_id,)).fetchone()[0] == "title"
            running = active.cancel_requested.is_set()
            real(self, conn, active, *args, **kwargs)  # checks, writes the title, then pauses before COMMIT
            if title_run and not running:
                checked.set()
                assert resume.wait(10)

        monkeypatch.setattr(runs_module.Harness, "_finish_background", paused_after_the_check)
        await send(client, conversation_id)
        assert await asyncio.to_thread(checked.wait, 10)
        title = await title_run(client)
        active = client.state["harness"].registry.runs[title]
        cancel = asyncio.create_task(client.post(f"/api/runs/{title}/cancel"))
        await wait_for(active.cancel_requested.is_set)  # the stop has come while the title commits (PR 63's recheck r2)
        resume.set()
        assert (await cancel).json()["status"] == "succeeded"  # the reply says how it ended
        await background_idle(client)
        assert (await conversation(client, conversation_id))["title"] == "A short title"
        assert await rows(client, "SELECT status FROM runs WHERE id = ?", title) == [("succeeded",)]


async def test_a_stop_before_a_background_runs_task_first_runs_ends_it_cancelled(tmp_path):
    async with started(tmp_path / "data") as client:
        conversation_id = await new_conversation(client, title="Named first, so no title run is queued")
        await send(client, conversation_id)
        run_id = await seed_title_run(client, conversation_id, attempts=0)
        harness = client.state["harness"]
        active = harness.registry.add_background(run_id)
        active.task = asyncio.create_task(harness._background(active))
        harness._request_cancel(active, "researcher")  # before the task's first step
        await active.task
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("cancelled", "researcher")]
        assert not harness.registry.is_active(run_id)
        assert client.provider.titles == []


async def test_a_background_run_stopped_before_its_task_exists_stays_held_until_it_ends(tmp_path):
    async with started(tmp_path / "data") as client:
        conversation_id = await new_conversation(client, title="Named first, so no title run is queued")
        await send(client, conversation_id)
        await background_idle(client)
        run_id = await seed_title_run(client, conversation_id, attempts=0)
        harness = client.state["harness"]
        active = harness.registry.add_background(run_id)  # held, as record_background holds it, its task to come
        harness._request_cancel(active, "revoked")  # a deletion's revocation arrives first
        assert harness.registry.is_active(run_id)  # still held: it reads running, never interrupted
        [listed] = [r for r in (await client.get("/api/activity")).json()["runs"] if r["run_id"] == run_id]
        assert listed["status"] == "running"
        active.task = asyncio.create_task(harness._background(active))  # it sees the request as it starts
        await active.task
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("cancelled", "revoked")]
        assert not harness.registry.is_active(run_id) and run_id in harness.registry.finished
        assert client.provider.titles == []


@pytest.mark.parametrize("handler", ["cancelled", "budget"])
async def test_a_background_run_whose_terminal_write_fails_reads_interrupted_once_released(tmp_path, monkeypatch,
                                                                                            handler):
    from backend import runs as runs_module, spending
    async with started(tmp_path / "data") as client:
        conversation_id = await new_conversation(client, title="Named first, so no title run is queued")
        await send(client, conversation_id)
        await background_idle(client)
        run_id = await seed_title_run(client, conversation_id, attempts=0)
        harness = client.state["harness"]

        def failing(*args, **kwargs):  # the terminal write raises, so nothing of it commits
            raise RuntimeError("the terminal write failed")

        monkeypatch.setattr(runs_module.Harness, "_finish_background", failing)
        if handler == "budget":
            async def over_budget(*args):
                raise spending.BudgetExceeded("project", 0.01, 0.01, 0.001)

            monkeypatch.setattr(harness, "_background_call", over_budget)
        active = harness.registry.add_background(run_id)
        active.task = asyncio.create_task(harness._background(active))
        if handler == "cancelled":
            harness._request_cancel(active, "researcher")  # its cancellation handler writes the terminal record
        with pytest.raises(RuntimeError):
            await active.task
        assert not harness.registry.is_active(run_id) and run_id not in harness.registry.finished
        assert await rows(client, "SELECT status FROM runs WHERE id = ?", run_id) == [("running",)]
        [listed] = [r for r in (await client.get("/api/activity")).json()["runs"] if r["run_id"] == run_id]
        assert listed["status"] == "interrupted"  # its record says running and nothing here holds it


async def test_a_title_runs_record_holds_no_message_text_and_its_call_reads_the_source_turn(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id, "A distinctive question about cohorts")
        await background_idle(client)
        [(inputs,)] = await rows(client, "SELECT inputs FROM runs WHERE workflow = 'title'")
        assert "distinctive" not in inputs and set(json.loads(inputs)) == {
            "conversation_id", "title_rev", "provider", "model"}
        [title_request] = provider.titles
        assert title_request["messages"][-1]["content"] == "A distinctive question about cohorts"


async def test_running_background_runs_stay_on_the_activity_list(tmp_path):
    old, older, new1, new2 = new_id(), new_id(), new_id(), new_id()
    async with started(tmp_path / "data") as client:
        def insert(conn):
            general = conn.execute("SELECT id FROM projects WHERE kind = 'general'").fetchone()[0]
            for run_id, status, started_at in ((old, "running", "2026-01-02T00:00:00.000Z"),
                                               (older, "running", "2026-01-01T00:00:00.000Z"),
                                               (new1, "succeeded", "2026-02-01T00:00:00.000Z"),
                                               (new2, "failed", "2026-03-01T00:00:00.000Z")):
                conn.execute("INSERT INTO runs (id, project_id, kind, workflow, status, started_at)"
                             " VALUES (?, ?, 'background', 'title', ?, ?)", (run_id, general, status, started_at))
        await asyncio.to_thread(client.state["db"].write, insert)
        listed = (await client.get("/api/activity?limit=1")).json()["runs"]
        assert [r["run_id"] for r in listed] == [old, older, new2]  # every running one, then the limit


# S1-33 fix batch 3 (PR 52 cycle 3, E2): a background call its receipt never recorded is closed by its run's own handler
# as its attempts say, as a turn's is, never left open for recovery to charge at its estimate.


def fails_once_armed(monkeypatch, target, name):
    """target.<name> raises once, the first time it is called after the returned list is armed (True appended)."""
    real, armed = getattr(target, name), []

    def failing(*args, **kwargs):
        if armed and armed[0] is True:
            armed[0] = False
            raise RuntimeError("the receipt's write failed")
        return real(*args, **kwargs)
    monkeypatch.setattr(target, name, failing)
    return armed


@pytest.mark.parametrize("workflow", ["title", "memory"])
async def test_a_background_call_that_never_connected_is_released_when_its_receipt_write_fails(
        tmp_path, monkeypatch, workflow):
    # E2 (SPEC:425: a reservation for a step never dispatched is released): the request never connected and the write
    # recording that failed once. The run's handler closes the call as its attempt says, released, so recovery finds
    # nothing open to charge, and an extraction's allowance is whole (spending.run_cost counts none of it).
    import httpx
    from backend import spending
    armed = fails_once_armed(monkeypatch, spending, "release")

    def unreachable(body):
        armed.append(True)
        raise httpx.ConnectError("connection refused")
    provider = MockProvider()
    (provider.title_replies if workflow == "title" else provider.memory_replies).append(unreachable)
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client, **({} if workflow == "title" else {"title": "Named"}))
        await send(client, conversation_id)
        await background_idle(client)
        assert armed == [False]  # the receipt's write did fail
        [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE kind = 'background' AND workflow = ?", workflow)
        before = await rows(client, "SELECT status, settled_usd FROM budget_reservations WHERE run_id = ?", run_id)
        assert before == [("released", None)]
        attempts = [json.loads(d) for (d,) in await rows(
            client, "SELECT data FROM run_events WHERE run_id = ? AND type = 'model_attempt'", run_id)]
        assert [(a["outcome"], a["dispatched"]) for a in attempts] == [("network", False)]
        await client.state["harness"].recover(kick=False)  # as at the next start: nothing left to settle
        assert await rows(client, "SELECT status, settled_usd FROM budget_reservations WHERE run_id = ?", run_id) == before
        assert await rows(client, "SELECT count(*) FROM run_events WHERE run_id = ? AND type = 'model_attempt'",
                          run_id) == [(1,)]
        cost = await asyncio.to_thread(client.state["db"].read, lambda conn: spending.run_cost(conn, run_id))
        assert cost == 0


@pytest.mark.parametrize("workflow", ["title", "memory"])
async def test_a_background_call_whose_reply_cannot_be_decoded_is_sent_once_and_charged_its_estimate(tmp_path, workflow):
    # PR 52 cycle 4 (G1; design review A2, its test 3): a title's or an extraction's reply nested too deeply to decode.
    # Before, its request was released at $0 and sent again (a title after the next turn, an extraction each turn).
    # Now its attempt is recorded as sent: the call is charged its estimate and the run ends from its record, and
    # neither the next turn nor recovery sends it again.
    provider = MockProvider()
    (provider.title_replies if workflow == "title" else provider.memory_replies).append(
        (200, b"[" * 10000 + b"]" * 10000))
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client, **({} if workflow == "title" else {"title": "Named"}))
        await send(client, conversation_id)
        await background_idle(client)
        [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE kind = 'background' AND workflow = ?", workflow)
        [(estimate, status, settled, basis)] = await rows(
            client, "SELECT estimate_usd, status, settled_usd, basis FROM budget_reservations WHERE run_id = ?", run_id)
        assert (status, settled, basis) == ("settled", estimate, "estimated")
        assert await rows(client, "SELECT json_extract(data, '$.outcome'), json_extract(data, '$.dispatched')"
                                  " FROM run_events WHERE run_id = ? AND type = 'model_attempt'", run_id) == [("malformed", 1)]
        assert await rows(client, "SELECT status FROM runs WHERE id = ?", run_id) != [("running",)]
        await send(client, conversation_id, "And then?")
        await background_idle(client)
        await client.state["harness"].recover(kick=False)
        assert await rows(client, "SELECT count(*) FROM run_events WHERE run_id = ? AND type = 'model_attempt'",
                          run_id) == [(1,)]
        # the title's one request; an extraction's, one each turn
        assert len(provider.titles if workflow == "title" else provider.extractions) == (1 if workflow == "title" else 2)


async def test_a_reported_background_call_whose_receipt_write_fails_keeps_its_reported_charge(tmp_path, monkeypatch):
    # E2's other side: the extraction's request went out and reported its cost, then the receipt's write failed once.
    # Its run's handler settles it at that reported cost, never left open for recovery's estimate.
    from backend import runs
    armed = fails_once_armed(monkeypatch, runs, "_settle_attempts")
    provider = MockProvider()

    def reported(body):
        armed.append(True)
        return provider.answer('{"records": []}', cost=0.0007)
    provider.memory_replies.append(reported)
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client, title="Named")
        await send(client, conversation_id)
        await background_idle(client)
        assert armed == [False]
        [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE kind = 'background' AND workflow = 'memory'")
        assert await rows(client, "SELECT status, settled_usd, basis FROM budget_reservations WHERE run_id = ?",
                          run_id) == [("settled", 0.0007, "reported")]


# M3 G1f: the runs an answer's commit records (backend/runs.py Harness._commit_answer) are held from inside that
# transaction, before its COMMIT, and started once it has committed, as Harness.record_in's are: never read interrupted
# meanwhile, never started twice, and never left held without a task.


async def nothing():
    """A kick that starts nothing (the turn's end's, stubbed)."""


def paused_after_the_answers_commit(harness):
    """The turn waits on the event loop once its answer's commit has returned, before its next line, the writer and the
    loop free, so another write can commit meanwhile: (reached, go), asyncio events, set once it waits, and to go on."""
    reached, go, real = asyncio.Event(), asyncio.Event(), harness._ended

    async def ended(active, fn):
        final = await real(active, fn)
        if active.kind == "turn" and final["status"] == "succeeded" and not reached.is_set():
            reached.set()
            await go.wait()
        return final
    harness._ended = ended
    return reached, go


async def answer_runs(client, conversation_id):
    """{workflow: run id} of the runs the conversation's answer recorded."""
    return dict(await rows(client, "SELECT r.workflow, r.id FROM runs r JOIN turns t ON t.run_id = r.source_turn_id"
                                   " WHERE t.conversation_id = ?", conversation_id))


async def each_ran_once(client, provider):
    assert sorted(await rows(client, "SELECT workflow, status, attempts FROM runs WHERE kind = 'background'")) == [
        ("memory", "succeeded", 1), ("title", "succeeded", 1)]
    assert (len(provider.titles), len(provider.extractions)) == (1, 1)


async def test_the_answers_commit_holds_each_run_it_records_before_it_commits(tmp_path):
    async with started(tmp_path / "data") as client:
        harness = client.state["harness"]
        seen, commit = [], harness._commit_answer

        def observed(conn, claim, answer, ctx):  # in the answer's transaction, its inserts made, before its COMMIT
            final = commit(conn, claim, answer, ctx)
            registry = harness.registry
            seen.extend((workflow, registry.is_active(run_id), getattr(registry.runs.get(run_id), "task", 0))
                        for run_id, workflow in conn.execute("SELECT id, workflow FROM runs WHERE source_turn_id = ?",
                                                             (claim.run_id,)))
            return final
        harness._commit_answer = observed
        conversation_id = await new_conversation(client)  # untitled, its project's memory on: it records two runs
        assert (await send(client, conversation_id))[-1]["status"] == "succeeded"
        await background_idle(client)
        assert sorted(seen) == [("memory", True, None), ("title", True, None)]  # held, each task still to come
        assert sorted(await rows(client, "SELECT workflow, status FROM runs WHERE kind = 'background'")) == [
            ("memory", "succeeded"), ("title", "succeeded")]


async def test_the_runs_it_records_start_once_it_has_committed_without_the_turns_end_kick(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        client.state["harness"].kick_background = nothing  # the turn's end starts nothing
        await send(client, await new_conversation(client))
        await background_idle(client)
        await each_ran_once(client, provider)


async def test_a_kick_or_another_turns_end_while_they_wait_to_start_starts_nothing_more(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        first, other = await new_conversation(client), await new_conversation(client, title="Named")
        reached, go = paused_after_the_answers_commit(harness)
        sending = asyncio.create_task(send(client, first))
        await asyncio.wait_for(reached.wait(), 10)
        held = await answer_runs(client, first)
        await harness.kick_background()  # a kick while they are held, their tasks still to come
        await send(client, other)  # another turn ends, and its end kicks
        await wait_for(lambda: all(task.done() for task in harness._tasks))  # that kick has run
        assert [harness.registry.runs[run_id].task for run_id in held.values()] == [None, None]
        assert await rows(client, "SELECT sum(attempts) FROM runs WHERE id IN (?, ?)", *held.values()) == [(0,)]
        go.set()
        await sending
        await background_idle(client)
        assert await rows(client, "SELECT status, attempts FROM runs WHERE id IN (?, ?)", *held.values()) == [
            ("succeeded", 1)] * 2
        assert (len(provider.titles), len(provider.extractions)) == (1, 2)  # the other turn's extraction too


async def test_an_answers_commit_that_fails_after_its_inserts_leaves_no_run_no_hold_and_no_task(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        held, began, commit, background = [], [], harness._commit_answer, harness._background

        def failing(conn, claim, answer, ctx):  # its inserts made, it fails before its COMMIT: all of it rolls back
            commit(conn, claim, answer, ctx)
            held.extend(harness.registry.is_active(run_id) for (run_id,) in conn.execute(
                "SELECT id FROM runs WHERE source_turn_id = ?", (claim.run_id,)))
            raise RuntimeError("the answer's write failed after its inserts")

        def starting(active):  # every background run's task begins here
            began.append(active.run_id)
            return background(active)
        harness._commit_answer, harness._background = failing, starting
        found = await send(client, await new_conversation(client))
        assert [event.get("error") for event in found if event["type"] == "chat_response"] == ["save_failed"]
        assert held == [True, True]  # both were held inside the write
        await harness.kick_background()  # a later kick starts nothing
        await background_idle(client)
        assert await rows(client, "SELECT count(*) FROM runs WHERE kind = 'background'") == [(0,)]
        assert (list(harness.registry.runs), began, provider.titles, provider.extractions) == ([], [], [], [])


async def test_an_error_raised_after_the_answers_commit_still_starts_the_runs_it_recorded(tmp_path, monkeypatch):
    from backend import runs as runs_module
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        harness.kick_background = nothing  # only the commit's own start can start them
        say, raised = runs_module._say, []

        def failing(active, owed):  # once the answer's transaction has committed, in the await that wrote it
            if active.kind == "turn" and active.run_id in harness.registry.finished and not raised:
                raised.append(active.run_id)
                raise RuntimeError("an error after the commit")
            return say(active, owed)
        monkeypatch.setattr(runs_module, "_say", failing)
        await send(client, await new_conversation(client))
        await background_idle(client)
        assert raised and await rows(client, "SELECT status FROM runs WHERE id = ?", raised[0]) == [("succeeded",)]
        await each_ran_once(client, provider)


async def test_a_stop_on_the_turn_once_its_answer_committed_is_told_succeeded_and_its_runs_go_on(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        harness.kick_background = nothing  # they start from the commit
        reached, go = paused_after_the_answers_commit(harness)
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        await asyncio.wait_for(reached.wait(), 10)
        [(turn,)] = await rows(client, "SELECT run_id FROM turns WHERE conversation_id = ?", conversation_id)
        stop = asyncio.create_task(client.post(f"/api/runs/{turn}/cancel"))  # cancels the turn's await of its commit
        await wait_for(harness.registry.runs[turn].cancel_requested.is_set)
        go.set()
        assert (await stop).json() == {"run_id": turn, "status": "succeeded"}
        assert (await sending)[-1]["status"] == "succeeded"
        await background_idle(client)
        await each_ran_once(client, provider)


def paused_once_the_answers_checks_passed(monkeypatch):
    """The writer waits in the answer's transaction once its checks have passed (a Stop or shutdown no longer refuses
    it) and before it records its runs: (reached, go), threading events."""
    from backend import runs as runs_module
    reached, go, let_go = threading.Event(), threading.Event(), runs_module._let_go

    def paused(conn, run_id):
        turn = conn.execute("SELECT kind FROM runs WHERE id = ?", (run_id,)).fetchone() == ("turn",)
        if turn and not reached.is_set():
            reached.set()
            assert go.wait(10)
        return let_go(conn, run_id)
    monkeypatch.setattr(runs_module, "_let_go", paused)
    return reached, go


class PausedRuns(dict):
    """Registry.runs whose first insert on the writer thread waits until `go`, once Registry.add_background has read
    `closed` (still false) and before the run is held, so a shutdown can begin and ask every held run to stop
    meanwhile."""

    def __init__(self, runs):
        super().__init__(runs)
        self.reached, self.go = threading.Event(), threading.Event()

    def __setitem__(self, run_id, active):
        if threading.current_thread().name.startswith("scholia-db-writer") and not self.reached.is_set():
            self.reached.set()
            assert self.go.wait(10)
        super().__setitem__(run_id, active)


def paused_before_the_second_hold(registry):
    """The writer waits, once the answer's commit has held its title run, before it asks to hold its memory run:
    (reached, go), threading events."""
    reached, go, add, writer_calls = threading.Event(), threading.Event(), registry.add_background, []

    def adding(run_id, *args):
        if threading.current_thread().name.startswith("scholia-db-writer"):
            writer_calls.append(run_id)
            if len(writer_calls) == 2:
                reached.set()
                assert go.wait(10)
        return add(run_id, *args)
    registry.add_background = adding
    return reached, go


# Each moment the app may close at while the answer's commit records its runs, and what its commit finds of each run
# inside its transaction: (workflow, held, asked to stop).
CLOSING = {
    # The shutdown begins once the commit has passed its checks: it holds both while closed, asked nothing.
    "before_the_holds": [("memory", True, False), ("title", True, False)],
    # The title run's hold read `closed` before the shutdown began and landed after it asked every held run to stop.
    "in_the_title_hold": [("memory", True, False), ("title", True, False)],
    # The title run held, and asked to stop by the shutdown; the memory run held after it closed.
    "between_the_holds": [("memory", True, False), ("title", True, True)],
    # The shutdown begins once the commit has committed, before its runs start.
    "before_the_start": [("memory", True, False), ("title", True, False)],
}


@pytest.mark.parametrize("after", ["resume", "launch"])
@pytest.mark.parametrize("when", list(CLOSING))
async def test_a_close_during_the_answers_commit_sends_nothing_and_its_runs_start_once_after(tmp_path, monkeypatch,
                                                                                            when, after):
    """The app closes (Harness.shutdown) at each moment of CLOSING while the answer's commit records its runs. The
    commit holds each run even while the app is closed (Registry.add_background, closed_too), so none is ever recorded
    running and held by nothing while the app is open; each starts stopped for the shutdown, a stop that leaves it
    running, and is let go once that is written, so the shutdown returns with nothing held. Its answer is saved,
    nothing is sent while the app is closed, and each run starts once at a resume or at the next launch."""
    data, keyring, provider = tmp_path / "data", FakeKeyring(), MockProvider()
    async with started(data, provider, keyring=keyring) as client:
        harness = client.state["harness"]
        registry, commit, seen = harness.registry, harness._commit_answer, []

        def observed(conn, claim, answer, ctx):  # in its transaction, its runs recorded, before its COMMIT
            final = commit(conn, claim, answer, ctx)
            seen.extend((workflow, registry.is_active(run_id), registry.is_active(run_id)
                         and registry.runs[run_id].cancel_requested.is_set())
                        for run_id, workflow in conn.execute("SELECT id, workflow FROM runs WHERE source_turn_id = ?",
                                                             (claim.run_id,)))
            return final
        harness._commit_answer = observed
        if when == "before_the_start":
            reached, go = paused_after_the_answers_commit(harness)
        elif when == "before_the_holds":
            reached, go = paused_once_the_answers_checks_passed(monkeypatch)
        elif when == "in_the_title_hold":
            registry.runs = PausedRuns(registry.runs)
            reached, go = registry.runs.reached, registry.runs.go
        else:
            reached, go = paused_before_the_second_hold(registry)
        sending = asyncio.create_task(send(client, await new_conversation(client)))
        if when == "before_the_start":
            await asyncio.wait_for(reached.wait(), 10)
        else:
            assert await asyncio.to_thread(reached.wait, 10)
        closing = asyncio.create_task(harness.shutdown())
        await wait_for(lambda: registry.closed)  # every run it held was asked to stop as it closed
        go.set()
        assert await closing == 0
        assert sorted(seen) == CLOSING[when]
        found = await sending  # the answer's commit had passed its checks: saved, and said so
        assert [(event["result_saved"], found[-1]["status"]) for event in found
                if event["type"] == "chat_response"] == [(True, "succeeded")]
        assert sorted(await rows(client, "SELECT workflow, status FROM runs WHERE kind = 'background'")) == [
            ("memory", "running"), ("title", "running")]
        assert (list(registry.runs), provider.titles, provider.extractions) == ([], [], [])
        if after == "resume":
            await harness.resume()
            await background_idle(client)
            await each_ran_once(client, provider)
    if after == "launch":
        provider = MockProvider()
        async with started(data, provider, keyring=keyring, setup=False) as client:
            await background_idle(client)
            await each_ran_once(client, provider)


async def test_the_turns_end_still_starts_a_background_run_recorded_running_and_unheld(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client, title="Named first, so no title run is queued")
        await send(client, conversation_id)
        await background_idle(client)
        run_id = await seed_title_run(client, conversation_id, attempts=0)  # held by nothing: it reads interrupted
        assert not client.state["harness"].registry.is_active(run_id)
        await send(client, conversation_id, "another message")
        await background_idle(client)
        assert await rows(client, "SELECT status, attempts FROM runs WHERE id = ?", run_id) == [("succeeded", 1)]
        assert len(provider.titles) == 1


async def test_a_second_message_sent_at_once_is_accepted_and_records_no_second_title(tmp_path):
    provider = MockProvider()
    titled, extracted = hold_titles(provider, text="The first title"), asyncio.Event()

    async def extraction(body):
        await extracted.wait()
        return provider.answer('{"records": []}', cost=0)
    provider.memory_replies.append(extraction)
    async with started(tmp_path / "data", provider) as client:
        conversation_id = await new_conversation(client)
        await send(client, conversation_id, "first")
        assert (await send(client, conversation_id, "second"))[-1]["status"] == "succeeded"  # at once
        titled.set()
        extracted.set()
        await background_idle(client)
        assert await rows(client, "SELECT workflow, count(*), count(DISTINCT source_turn_id) FROM runs"
                                  " WHERE kind = 'background' GROUP BY workflow ORDER BY workflow") == [
            ("memory", 2, 2), ("title", 1, 1)]
        assert (len(provider.titles), len(provider.extractions)) == (1, 2)
        assert (await conversation(client, conversation_id))["title"] == "The first title"


CANCEL_READ = "SELECT status FROM runs WHERE id = ?"  # Harness.cancel's read of the run's record, for its reply


def paused_cancel_read(harness):
    """Harness.cancel's read of the record waits, before it reads, until `read`: (reading, read), asyncio events."""
    reading, read, real = asyncio.Event(), asyncio.Event(), harness._read

    async def paused(fn):
        if CANCEL_READ in fn.__code__.co_consts:
            reading.set()
            await read.wait()
        return await real(fn)
    harness._read = paused
    return reading, read


async def test_a_cancel_whose_run_starts_while_its_reply_reads_the_record_is_answered_cancelling(tmp_path):
    """Cancel on a run the answer's commit holds, its task still to come; that task starts while the reply reads the
    record, and has not ended (its terminal write waits): the reply is cancelling, decided from before the read, never
    running, and the run ends cancelled with nothing sent."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        reached, go = paused_after_the_answers_commit(harness)
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        await asyncio.wait_for(reached.wait(), 10)
        title = (await answer_runs(client, conversation_id))["title"]
        reading, read = paused_cancel_read(harness)
        writing, written, finish = threading.Event(), threading.Event(), harness._finish_background

        def paused_finish(conn, active, *args, **kwargs):  # the title run's terminal write waits until `written`
            if active.run_id == title:
                writing.set()
                assert written.wait(10)
            return finish(conn, active, *args, **kwargs)
        harness._finish_background = paused_finish
        cancel = asyncio.create_task(client.post(f"/api/runs/{title}/cancel"))
        await asyncio.wait_for(reading.wait(), 10)  # asked to stop, its task still to come
        go.set()  # the commit's runs start: the title run's task begins and waits in its terminal write
        assert await asyncio.to_thread(writing.wait, 10)
        assert harness.registry.runs[title].task is not None  # started, not ended
        read.set()
        assert (await cancel).json() == {"run_id": title, "status": "cancelling"}
        written.set()
        await sending
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", title) == [
            ("cancelled", "researcher")]
        assert provider.titles == []


async def unheld_title_run(client, untitled=False, **seeded):
    """A title run recorded running and held by nothing (it reads interrupted), as a crash or a failed ending leaves
    it, in a conversation the researcher named, or, untitled, one whose title it would write: (its conversation, its
    id)."""
    conversation_id = await new_conversation(client, title="Named first, so no title run is queued")
    await send(client, conversation_id)
    await background_idle(client)
    if untitled:
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE conversations SET title = NULL, title_source = NULL WHERE id = ?", (conversation_id,)))
    return conversation_id, await seed_title_run(client, conversation_id, **seeded)


@pytest.mark.parametrize("recorded", [None, "Recorded title"])
@pytest.mark.parametrize("then", ["kick", "start_again", "resume", "launch"])
async def test_a_cancel_on_a_run_held_by_nothing_records_the_stop_and_its_next_start_ends_it(tmp_path, then, recorded):
    """The recorded Stop (ticket 74) on a title run nothing holds, with or without a finished step recorded: the reply
    is how it reads, interrupted, and its record keeps running with the researcher's reason; a second Stop changes
    nothing. The next ordinary start (a kick, start_again, a resume after a shutdown, or the next launch after a
    graceful close) ends it cancelled, researcher, with no request, no attempt and no title written."""
    data, keyring, provider = tmp_path / "data", FakeKeyring(), MockProvider()
    attempts = 0 if recorded is None else 1
    async with started(data, provider, keyring=keyring) as client:
        harness = client.state["harness"]
        conversation_id, run_id = await unheld_title_run(client, untitled=True, attempts=attempts, recorded=recorded)
        if then == "resume":
            assert await harness.shutdown() == 0  # the app closing, its runs let go: then a Stop, then a resume
        for _ in range(2):  # a second Stop changes nothing
            assert (await client.post(f"/api/runs/{run_id}/cancel")).json() == {"run_id": run_id,
                                                                                 "status": "interrupted"}
            assert await rows(client, "SELECT status, cancel_reason, attempts FROM runs WHERE id = ?", run_id) == [
                ("running", "researcher", attempts)]
        [listed] = (await client.get("/api/activity", params={"run_id": run_id})).json()["runs"]
        assert (listed["status"], listed["cancel_reason"]) == ("interrupted", "researcher")
        if then != "launch":
            await (harness.kick_background() if then == "kick" else harness.start_again(run_id) if then == "start_again"
                   else harness.resume())
            await background_idle(client)
            await ended_as_stopped(client, provider, conversation_id, run_id, attempts)
    if then == "launch":
        provider = MockProvider()
        async with started(data, provider, keyring=keyring, setup=False) as client:
            await background_idle(client)
            await ended_as_stopped(client, provider, conversation_id, run_id, attempts)


async def ended_as_stopped(client, provider, conversation_id, run_id, attempts):
    assert await rows(client, "SELECT status, cancel_reason, attempts FROM runs WHERE id = ?", run_id) == [
        ("cancelled", "researcher", attempts)]
    assert provider.titles == [] and (await conversation(client, conversation_id))["title"] is None


async def test_a_cancel_that_finds_its_run_held_by_nothing_records_it_and_a_kick_while_it_answers_ends_it(tmp_path):
    """Cancel on a run recorded running and held by nothing records the Stop (the recorded Stop, ticket 74); a kick
    holds it while the reply reads the record, and its start reads the Stop and ends it: cancelled, researcher, with no
    request and no attempt, and the reply says so."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        conversation_id, run_id = await unheld_title_run(client, attempts=0)
        reading, read = paused_cancel_read(harness)
        cancel = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
        await asyncio.wait_for(reading.wait(), 10)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("running", "researcher")]
        await harness.kick_background()  # holds it anew; its start reads the Stop
        await wait_for(lambda: not harness.registry.is_active(run_id))
        read.set()
        assert (await cancel).json() == {"run_id": run_id, "status": "cancelled"}
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason, attempts FROM runs WHERE id = ?", run_id) == [
            ("cancelled", "researcher", 0)]
        assert provider.titles == []


@contextlib.asynccontextmanager
async def writer_busy(client):
    """The writer busy with a long write until the returned event is set: a write asked for meanwhile waits behind it."""
    reached, go = threading.Event(), threading.Event()

    def long(conn):
        reached.set()
        assert go.wait(10)
    writing = asyncio.create_task(asyncio.to_thread(client.state["db"].write, long))
    assert await asyncio.to_thread(reached.wait, 10)
    try:
        yield go
    finally:
        go.set()
        await writing


@pytest.mark.parametrize("holder", ["kick", "start_again", "resume"])
async def test_a_holder_taken_during_the_stops_write_is_asked_to_stop_too(tmp_path, holder):
    """Cancel on a run held by nothing, its Stop's write queued behind a long write; meanwhile a kick, start_again or a
    resume holds the run, and its start reads the record before the Stop is in it. Once the write has committed, the
    Cancel looks at the registry again and asks that holder to stop: the reply is cancelled, and nothing is sent."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        conversation_id, run_id = await unheld_title_run(client, attempts=0)
        if holder == "resume":
            harness.registry.closed = True  # as a shutdown leaves it: nothing held, nothing admitted
        async with writer_busy(client) as go:
            cancel = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
            await wait_for(lambda: run_id in harness.stopped)  # it looked at the registry, found nothing, and writes
            await (harness.kick_background() if holder == "kick" else harness.start_again(run_id) if holder ==
                   "start_again" else harness.resume())
            await wait_for(lambda: getattr(harness.registry.runs.get(run_id), "provider", None))  # past its start read
            held = harness.registry.runs[run_id]
            go.set()
            assert (await cancel).json() == {"run_id": run_id, "status": "cancelled"}
        assert held.cancel_requested.is_set() and held.cancel_reason == "researcher"  # asked, not stopped another way
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("cancelled", "researcher")]
        assert provider.titles == []
        assert {status for (status,) in await rows(client, "SELECT status FROM budget_reservations WHERE run_id = ?",
                                                   run_id)} <= {"released"}
        assert (await conversation(client, conversation_id))["title"] == "Named first, so no title run is queued"


async def test_a_holder_taken_during_the_stops_write_that_finishes_from_a_recorded_step_applies_nothing(tmp_path):
    """Cancel on a title run held by nothing whose finished step is recorded, its Stop's write queued behind a long
    write; a kick holds the run and its start reads the record before the Stop is in it, so it finishes from that step
    (recovery rule 2) with no model call. Its final write runs once the Stop's has committed and before the Cancel
    looks at the registry again (the writer goes on before the event loop comes back to the Cancel), so the run has
    not heard the Stop: its final write reads it in the record, and ends the run cancelled with the title not applied."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness, db = client.state["harness"], client.state["db"]
        conversation_id, run_id = await unheld_title_run(client, untitled=True, attempts=1, recorded="Recorded title")
        queued, read, look = threading.Event(), asyncio.Event(), asyncio.Event()
        real_write, real_through, real_read = db.write, harness._write_through, harness._read

        def write(fn, committed=None):  # the Stop's write, as it is queued
            if "Harness.cancel" in fn.__qualname__:
                queued.set()
            return real_write(fn, committed)

        async def through(fn):  # the Cancel comes back from its write only once `look` is set
            found = await real_through(fn)
            if "Harness.cancel" in fn.__qualname__:
                await look.wait()
            return found

        async def reading(fn):  # the run's start read, done
            found = await real_read(fn)
            if any(isinstance(c, str) and "t.user_message" in c for c in fn.__code__.co_consts):
                read.set()
            return found
        db.write, harness._write_through, harness._read = write, through, reading
        async with writer_busy(client) as go:
            cancel = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
            assert await asyncio.to_thread(queued.wait, 10)
            await harness.kick_background()
            await asyncio.wait_for(read.wait(), 10)  # its start read found no Stop in the record
            held = harness.registry.runs[run_id]
            go.set()
            await wait_for(lambda: not harness.registry.is_active(run_id))  # ended, before the Cancel looks again
            assert not held.cancel_requested.is_set()
            look.set()
            assert (await cancel).json() == {"run_id": run_id, "status": "cancelled"}
        assert await rows(client, "SELECT status, cancel_reason, attempts FROM runs WHERE id = ?", run_id) == [
            ("cancelled", "researcher", 1)]
        assert provider.titles == [] and (await conversation(client, conversation_id))["title"] is None


async def test_a_holder_taken_during_the_stops_write_whose_task_is_still_to_come_is_answered_cancelling(
        tmp_path, monkeypatch):
    """A kick takes the run during the Stop's write and its task cannot be made, so it stays held with none: the
    Cancel's second look asks it, and the reply is cancelling, as for any run held with its task still to come, never
    running, as its record reads."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        _, run_id = await unheld_title_run(client, attempts=0)
        async with writer_busy(client) as go:
            cancel = asyncio.create_task(harness.cancel(run_id))
            await wait_for(lambda: run_id in harness.stopped)
            failing_starts(monkeypatch, 1)
            await harness.kick_background()  # it logs the start that failed and goes on (each run on its own)
            held = harness.registry.runs[run_id]
            assert held.task is None
            go.set()
            assert await cancel == {"run_id": run_id, "status": "cancelling"}
        assert held.cancel_requested.is_set()
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("running", "researcher")]
        assert provider.titles == []


@pytest.mark.parametrize("during", ["its read", "its write"])
async def test_a_cancel_dropped_during_its_read_or_write_still_records_the_stop_and_asks_a_holder_taken_meanwhile(
        tmp_path, during):
    """The same, the Cancel's request dropped (its client gone) while it reads the record before its write, or while its
    write waits: the write still commits, the holder the kick took meanwhile is still asked, and the request ends
    cancelled."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        _, run_id = await unheld_title_run(client, attempts=0)
        reading, read, real_read = asyncio.Event(), asyncio.Event(), harness._read
        writing, real_write = threading.Event(), client.state["db"].write

        async def held_read(fn):  # the Cancel's read before its write waits until `read`
            if during == "its read" and any(isinstance(c, str) and c.startswith("SELECT 1 FROM runs WHERE")
                                            for c in fn.__code__.co_consts):
                reading.set()
                await read.wait()
            return await real_read(fn)

        order, request_cancel = [], harness._request_cancel

        def write(fn, committed=None):  # the Cancel's write, as it is queued (behind the long write)
            if "Harness.cancel" not in fn.__qualname__:
                return real_write(fn, committed)
            writing.set()
            written = real_write(fn, committed)
            order.append("written")
            return written

        def asked(active, reason):  # the holder asked to stop, in order with the Cancel's write
            if active.run_id == run_id:
                order.append("asked")
            request_cancel(active, reason)
        harness._read, client.state["db"].write, harness._request_cancel = held_read, write, asked
        async with writer_busy(client) as go:
            cancel = asyncio.create_task(harness.cancel(run_id))
            if during == "its read":
                await asyncio.wait_for(reading.wait(), 10)
            else:
                assert await asyncio.to_thread(writing.wait, 10)
            await harness.kick_background()
            await wait_for(lambda: getattr(harness.registry.runs.get(run_id), "provider", None))
            held = harness.registry.runs[run_id]
            cancel.cancel()  # the request is dropped
            read.set()
            go.set()
            with pytest.raises(asyncio.CancelledError):
                await cancel
            assert order == ["written", "asked"]  # the second look came after the write, not as the request dropped
            assert held.cancel_requested.is_set() and held.cancel_reason == "researcher"
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("cancelled", "researcher")]
        assert provider.titles == []


def stop_write_fails(db):
    """Harness.cancel's write of the Stop fails on the writer (a full or failing disk): it rolls back, and raises."""
    real = db.write

    def write(fn, committed=None):
        if "Harness.cancel" in fn.__qualname__:
            def failing(conn):
                raise sqlite3.OperationalError("disk I/O error")
            return real(failing, committed)
        return real(fn, committed)
    db.write = write


@pytest.mark.parametrize("held", ["at its call", "taken during the write"])
async def test_a_stop_whose_write_fails_is_answered_with_an_error_and_the_run_asked_still_ends_cancelled(tmp_path, held):
    """The Stop's write fails: the reply is an error, never cancelling (nothing holds the Stop past a restart), though
    the run was asked to stop: a title run at its call (its own cancelled write held on the event loop until the reply,
    so the Stop is still to record when its write fails), or a holder a kick took during that write, which the Cancel's
    second look still asks. Each ends cancelled, researcher, by its own write, with nothing more sent."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        if held == "at its call":
            hold_titles(provider)  # never released
            conversation_id = await new_conversation(client)
            await send(client, conversation_id)
            await wait_for(lambda: provider.titles)
            run_id = (await answer_runs(client, conversation_id))["title"]
            stop_write_fails(client.state["db"])
            replied, write = asyncio.Event(), harness._write

            async def held_write(fn):  # its cancelled record (_background's stop) waits for the reply
                if fn.__qualname__.endswith("_background.<locals>.stop"):
                    await replied.wait()
                return await write(fn)
            harness._write = held_write
            reply = await client.post(f"/api/runs/{run_id}/cancel")
            replied.set()
        else:
            _, run_id = await unheld_title_run(client, attempts=0)
            stop_write_fails(client.state["db"])
            async with writer_busy(client) as go:
                cancel = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
                await wait_for(lambda: run_id in harness.stopped)
                await harness.kick_background()
                await wait_for(lambda: getattr(harness.registry.runs.get(run_id), "provider", None))
                go.set()
                reply = await cancel
        assert (reply.status_code, reply.json()["code"]) == (500, "stop_not_recorded")
        frontend = Path(__file__).resolve().parents[1] / "frontend/src/i18n"
        said = {language: json.loads((frontend / f"{language}.json").read_text()).get("errors.stop_not_recorded")
                for language in ("en", "zh-CN")}
        assert said == {  # said in the researcher's words, not as an unknown error: the run may go on, or start again
            "en": "The cancellation could not be saved, so the run may continue or start again. Try again.",
            "zh-CN": "未能保存这次取消，因此该任务可能会继续运行或重新开始。请重试。"}
        await wait_for(lambda: not harness.registry.is_active(run_id))
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("cancelled", "researcher")]
        assert len(provider.titles) == (1 if held == "at its call" else 0)


async def test_a_cancel_dropped_while_its_failing_write_waits_ends_cancelled_once_another_recorded_the_stop(tmp_path):
    """Cancel A's request is dropped (its client gone) while its write of the Stop is under way; another Cancel records
    the Stop; then A's write fails. A is no error (the Stop is recorded), and its request, dropped, ends cancelled: it
    never answers as if it had been heard to its end."""
    async with started(tmp_path / "data", MockProvider()) as client:
        harness = client.state["harness"]
        _, run_id = await unheld_title_run(client, attempts=0)
        real, entered, go, refused = harness._write, asyncio.Event(), asyncio.Event(), []

        async def failing(fn):  # A's write of the Stop: held, then refused
            if "Harness.cancel" not in fn.__qualname__:
                return await real(fn)
            harness._write = real
            entered.set()
            await go.wait()
            refused.append(True)
            raise sqlite3.OperationalError("disk I/O error")
        harness._write = failing
        a = asyncio.create_task(harness.cancel(run_id))
        await asyncio.wait_for(entered.wait(), 10)
        a.cancel()  # its request is dropped while its write is under way
        await asyncio.sleep(0)
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(  # another Cancel records the Stop
            "UPDATE runs SET cancel_reason = 'researcher' WHERE id = ?", (run_id,)))
        go.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(a, 10)
        assert refused == [True]  # A waited for its write, which failed, rather than ending at once as it was dropped
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("running", "researcher")]


async def test_a_cancel_whose_caller_caught_a_cancellation_before_is_not_dropped_when_its_needless_write_fails(tmp_path):
    """The same order with no request dropped: the Cancel's caller had caught a cancellation of its own before it asked
    (its task still counts it), another Cancel records the Stop, and this Cancel's write fails. Nothing dropped this
    request, so it answers as the run reads, never raising a cancellation that came before it."""
    async with started(tmp_path / "data", MockProvider()) as client:
        harness = client.state["harness"]
        _, run_id = await unheld_title_run(client, attempts=0)
        real, entered, go, caught = harness._write, asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def failing(fn):  # its write of the Stop: held, then refused
            if "Harness.cancel" not in fn.__qualname__:
                return await real(fn)
            harness._write = real
            entered.set()
            await go.wait()
            raise sqlite3.OperationalError("disk I/O error")

        async def caller():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:  # caught, and still counted by its task (never uncancelled)
                caught.set()
            return await harness.cancel(run_id)
        harness._write = failing
        a = asyncio.create_task(caller())
        await asyncio.sleep(0)
        a.cancel()
        await asyncio.wait_for(caught.wait(), 10)
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(  # another Cancel records the Stop
            "UPDATE runs SET cancel_reason = 'researcher' WHERE id = ?", (run_id,)))
        go.set()
        assert await asyncio.wait_for(a, 10) == {"run_id": run_id, "status": "interrupted"}  # held by nothing
        assert a.cancelling() == 1  # the earlier cancellation, still counted


@pytest.mark.parametrize("meanwhile", ["another Cancel recorded the Stop", "the run ended", "a tightening revoked it"])
async def test_a_stop_whose_write_fails_once_it_needs_none_is_answered_as_the_run_reads(tmp_path, meanwhile):
    """Between a Cancel's read (the Stop still to record) and its write, which fails, another Cancel records the Stop,
    the run ends, or a tightening revokes it: the Stop needs no write of this Cancel's by then, so the reply is how the
    run reads, never stop_not_recorded."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        db = client.state["db"]
        _, run_id = await unheld_title_run(client, attempts=0)
        real = db.write

        def write(fn, committed=None):  # this Cancel's write: what came meanwhile commits first, then it fails
            if "Harness.cancel" in fn.__qualname__:
                real(lambda conn: conn.execute({
                    "another Cancel recorded the Stop": "UPDATE runs SET cancel_reason = 'researcher' WHERE id = ?",
                    "the run ended": "UPDATE runs SET status = 'failed',"
                                     " finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                    "a tightening revoked it": "UPDATE runs SET cancel_reason = 'revoked' WHERE id = ?"}[meanwhile],
                    (run_id,)))

                def failing(conn):
                    raise sqlite3.OperationalError("disk I/O error")
                return real(failing, committed)
            return real(fn, committed)
        db.write = write
        reply = await client.post(f"/api/runs/{run_id}/cancel")
        assert (reply.status_code, reply.json()) == (200, {"run_id": run_id, "status": "failed" if meanwhile.startswith(
            "the run") else "interrupted"})


async def test_a_tightening_between_a_stops_read_and_its_write_keeps_the_revocation(tmp_path):
    """Between a Cancel's read (the Stop still to record) and its write, a tightening revokes the run: the write, whose
    predicate wants no reason recorded yet, changes nothing, so the record keeps the revocation."""
    async with started(tmp_path / "data", MockProvider()) as client:
        db = client.state["db"]
        _, run_id = await unheld_title_run(client, attempts=0)
        real = db.write

        def write(fn, committed=None):  # the tightening commits just before this Cancel's write
            if "Harness.cancel" in fn.__qualname__:
                real(lambda conn: conn.execute("UPDATE runs SET cancel_reason = 'revoked' WHERE id = ?", (run_id,)))
            return real(fn, committed)
        db.write = write
        assert (await client.post(f"/api/runs/{run_id}/cancel")).json() == {"run_id": run_id, "status": "interrupted"}
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == [
            ("running", "revoked")]


@pytest.mark.parametrize("case", ["a turn held by nothing", "a child run held by nothing", "a run that has ended",
                                  "a run that ended interrupted", "no such run"])
async def test_a_stop_with_nothing_to_record_takes_no_write_and_never_answers_that_it_could_not(tmp_path, case):
    """The recorded Stop is read first and written only for a run it is for. On a turn or a child run recorded running
    and held by nothing, a run that has ended (succeeded, or interrupted), or no such run, a Cancel takes no write: with the Stop's write set to
    fail and a long write holding the writer it is answered at once with how the run reads (a write would wait there,
    then fail as stop_not_recorded), and nothing is written in the run's record. A child run is written as S1-27 would
    write one (no backend module does yet), under its turn's workflow."""
    async with started(tmp_path / "data") as client:
        harness, db = client.state["harness"], client.state["db"]
        conversation_id = await new_conversation(client)  # untitled: its answer records a title run
        [turn] = [event["run_id"] for event in await send(client, conversation_id) if event["type"] == "run_started"]
        await background_idle(client)
        run_id, reply = {"a turn held by nothing": (turn, "interrupted"), "a child run held by nothing": (new_id(),
                         "interrupted"), "a run that has ended": (await title_run(client), "succeeded"),
                         "a run that ended interrupted": (await title_run(client), "interrupted"),
                         "no such run": (new_id(), None)}[case]
        if case == "a turn held by nothing":  # as a lost claim leaves it
            await asyncio.to_thread(db.write, lambda conn: conn.execute(
                "UPDATE runs SET status = 'running', finished_at = NULL WHERE id = ?", (turn,)))
            harness.registry.finished.discard(turn)
        elif case == "a run that ended interrupted":  # as a launch ends a run it does not start again
            await asyncio.to_thread(db.write, lambda conn: conn.execute(
                "UPDATE runs SET status = 'interrupted' WHERE id = ?", (run_id,)))
        elif case == "a child run held by nothing":
            await asyncio.to_thread(db.write, lambda conn: conn.execute(
                "INSERT INTO runs (id, project_id, conversation_id, parent_run_id, kind, workflow)"
                " SELECT ?, project_id, conversation_id, id, 'child', workflow FROM runs WHERE id = ?", (run_id, turn)))
        before = await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id)
        stop_write_fails(db)
        async with writer_busy(client):
            answered = await asyncio.wait_for(client.post(f"/api/runs/{run_id}/cancel"), 5)
        assert (answered.status_code, answered.json().get("status")) == ((404, None) if reply is None else (200, reply))
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id) == before


def ending_fails_once(harness, run_id):
    """The run's next final write (Harness._finish_background) raises, so nothing of it commits."""
    failing, finish = [run_id], harness._finish_background

    def failing_once(conn, active, *args, **kwargs):
        if active.run_id in failing:
            failing.remove(active.run_id)
            raise RuntimeError("its ending failed")
        return finish(conn, active, *args, **kwargs)
    harness._finish_background = failing_once


async def test_a_recorded_stop_whose_ending_failed_is_ended_by_the_next_start_with_what_it_left_open_settled(tmp_path):
    """A Cancel of a title run at its call: the Stop is recorded, then the run's own cancelled write fails (nothing of it
    commits: its sent call's reservation stays open), so it reads interrupted, and the reply says so. A kick in the same
    launch ends it from its record, cancelled, researcher, sending nothing more, and settles what it left open as
    recovery does at a launch: at its estimate, marked estimated, the run's cost that settlement."""
    provider = MockProvider()
    hold_titles(provider)  # never released
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await wait_for(lambda: provider.titles)  # its request is out
        title = (await answer_runs(client, conversation_id))["title"]
        ending_fails_once(harness, title)
        task = harness.registry.runs[title].task
        assert (await client.post(f"/api/runs/{title}/cancel")).json() == {"run_id": title, "status": "interrupted"}
        with pytest.raises(RuntimeError):
            await task
        [(reservation, estimate)] = await rows(client, "SELECT id, estimate_usd FROM budget_reservations"
                                                       " WHERE run_id = ? AND status = 'open'", title)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", title) == [
            ("running", "researcher")]
        await harness.kick_background()
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason, attempts, settled_cost_usd FROM runs WHERE id = ?",
                          title) == [("cancelled", "researcher", 1, estimate)]
        assert await rows(client, "SELECT status, basis, settled_usd FROM budget_reservations WHERE id = ?",
                          reservation) == [("settled", "estimated", estimate)]
        assert len(provider.titles) == 1 and (await conversation(client, conversation_id))["title"] is None


async def test_a_run_stopped_before_its_task_whose_cancelled_write_fails_is_ended_by_its_turns_end_kick(tmp_path):
    """A Cancel of the title run the answer's commit holds, its task still to come, is answered cancelling; its task
    then starts, and its cancelled write fails once, so it is let go still running. The same turn's end kick holds it
    again: its start reads the Stop in its record and ends it cancelled, researcher, with no request, attempt or
    reservation (where it would otherwise have made its call)."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        reached, go = paused_after_the_answers_commit(harness)
        kicking, kick = asyncio.Event(), harness.kick_background

        async def held_kick():  # the turn's end kick, once its run's ending has failed
            await kicking.wait()
            await kick()
        harness.kick_background = held_kick
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        await asyncio.wait_for(reached.wait(), 10)
        title = (await answer_runs(client, conversation_id))["title"]
        assert (await client.post(f"/api/runs/{title}/cancel")).json() == {"run_id": title, "status": "cancelling"}
        held = harness.registry.runs[title]
        ending_fails_once(harness, title)
        go.set()
        await wait_for(lambda: held.task is not None)
        with pytest.raises(RuntimeError):
            await held.task
        assert not harness.registry.is_active(title) and title not in harness.registry.finished
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", title) == [
            ("running", "researcher")]
        kicking.set()
        await sending
        await wait_for(lambda: not harness.registry.is_active(title) and title in harness.registry.finished)
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason, attempts FROM runs WHERE id = ?", title) == [
            ("cancelled", "researcher", 0)]
        assert await rows(client, "SELECT count(*) FROM budget_reservations WHERE run_id = ?", title) == [(0,)]
        assert provider.titles == []


async def test_a_restore_refused_while_the_answers_commit_records_its_runs_leaves_neither_held_by_nothing(
        tmp_path, monkeypatch):
    """A restore's shutdown begins once the answer's commit has passed its checks and before it records its runs, and
    gives up with that write still to commit (a count of 1: backups._replace then resumes the harness and refuses with
    work_running); the harness resumes, its kick finding neither run; then the write commits. Straight after that
    commit each run reads running, a Cancel of the title run is answered cancelling and stops it for good, and only the
    extraction is sent."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        checked, recording = paused_once_the_answers_checks_passed(monkeypatch)
        recorded, committing, commit = threading.Event(), threading.Event(), harness._commit_answer

        def paused_commit(conn, claim, answer, ctx):  # its runs recorded, before its COMMIT
            final = commit(conn, claim, answer, ctx)
            recorded.set()
            assert committing.wait(10)
            return final
        harness._commit_answer = paused_commit
        reached, go = paused_after_the_answers_commit(harness)
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        assert await asyncio.to_thread(checked.wait, 10)
        closing = asyncio.create_task(harness.shutdown(timeout=0.5))
        await wait_for(lambda: harness.registry.closed)
        recording.set()  # it records its runs while the app is closed
        assert await asyncio.to_thread(recorded.wait, 10)
        assert await closing == 1  # its turn is still in that write
        await harness.resume()  # as a refused restore does; its kick finds neither run, not yet committed
        committing.set()
        await asyncio.wait_for(reached.wait(), 10)  # committed; the turn not yet on
        runs = await answer_runs(client, conversation_id)
        listed = {row["workflow"]: row["status"] for row in (await client.get("/api/activity")).json()["runs"]
                  if row["run_id"] in runs.values()}
        assert listed == {"memory": "running", "title": "running"}
        assert (await client.post(f"/api/runs/{runs['title']}/cancel")).json() == {
            "run_id": runs["title"], "status": "cancelling"}
        go.set()
        await sending
        await background_idle(client)
        await harness.kick_background()
        await background_idle(client)
        assert await rows(client, "SELECT workflow, status, cancel_reason FROM runs WHERE kind = 'background'"
                                  " ORDER BY workflow") == [
            ("memory", "succeeded", None), ("title", "cancelled", "researcher")]
        assert (len(provider.titles), len(provider.extractions)) == (0, 1)


def failing_starts(monkeypatch, *numbers, refused=None):
    """asyncio.create_task fails for the background runs' tasks numbered in numbers (1 for the first asked for from
    here on), as a real failure does, its coroutine left to the caller; refused, a list if given, keeps each such
    coroutine, for a test to check the product closed it (one left open is only reported never awaited, which plain
    pytest lets pass). The run ids asked for, in order."""
    real, asked = asyncio.create_task, []

    def create_task(coro, *args, **kwargs):
        if getattr(coro, "cr_code", None) is not None and coro.cr_code.co_name == "_background":
            asked.append(coro.cr_frame.f_locals["active"].run_id)
            if len(asked) in numbers:
                if refused is not None:
                    refused.append(coro)
                raise RuntimeError("its task could not be created")
        return real(coro, *args, **kwargs)
    monkeypatch.setattr(asyncio, "create_task", create_task)
    return asked


def kicks_held_back(harness):
    """Every kick (a turn's end, a resume, one asked for here) waits until the event returned is set, so until then
    only the answer's commit can have started its runs."""
    kicking, kick = asyncio.Event(), harness.kick_background

    async def held():
        await kicking.wait()
        await kick()
    harness.kick_background = held
    return kicking


def stop_write_held(monkeypatch):
    """The first background run's stop for the shutdown waits in its write (_close_call) until `stopped` is set:
    (stopping, stopped), threading events, set once it waits, and to go on."""
    from backend import runs as runs_module
    stopping, stopped, close_call = threading.Event(), threading.Event(), runs_module._close_call

    def paused(conn, call, data_dir):
        if not stopping.is_set():
            stopping.set()
            assert stopped.wait(10)
        return close_call(conn, call, data_dir)
    monkeypatch.setattr(runs_module, "_close_call", paused)
    return stopping, stopped


async def held_with_no_task(client, runs):
    """Each run is held here with no task, recorded running with no attempt, and reads running in the list."""
    registry = client.state["harness"].registry
    assert [(registry.is_active(run_id), registry.runs[run_id].task) for run_id in runs] == [(True, None)] * len(runs)
    assert await rows(client, "SELECT status, attempts FROM runs WHERE id IN (%s)" % ", ".join("?" * len(runs)),
                      *runs) == [("running", 0)] * len(runs)
    listed = [row["status"] for row in (await client.get("/api/activity")).json()["runs"] if row["run_id"] in runs]
    assert listed == ["running"] * len(runs)


def saved(found):
    return [(event["result_saved"], event.get("error")) for event in found if event["type"] == "chat_response"] == [
        (True, None)] and found[-1]["status"] == "succeeded"


@pytest.mark.parametrize("failing", ["title", "memory"])
async def test_a_run_the_answers_commit_cannot_start_stays_held_and_the_answer_is_still_said_saved(
        tmp_path, monkeypatch, failing):
    """Starting the runs the answer's commit recorded fails at a task (the title run's, the first, or the memory
    run's, the second): the stream still says the answer was saved. The run given no task stays held with whatever it
    carries, recorded running with no attempt and read running, and neither a kick nor another turn's end starts it;
    the other run, started on its own by the answer's commit before any kick has run, runs once
    (Harness._start_answer_runs), a title run so started being still at its call through a kick and another turn's
    end."""
    provider = MockProvider()
    provider.memory_replies.append(provider.answer(json.dumps({"records": [{
        "type": "decision", "content": "We use interviews.", "status": "proposed", "span": "", "replaces": ""}]})))
    titled = hold_titles(provider)
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        conversation_id, other = await new_conversation(client), await new_conversation(client, title="Named")
        failing_starts(monkeypatch, 1 if failing == "title" else 2, refused=(refused := []))
        kicking = kicks_held_back(harness)
        assert saved(await send(client, conversation_id))
        assert [inspect.getcoroutinestate(coro) for coro in refused] == [inspect.CORO_CLOSED]  # never left unawaited
        runs = await answer_runs(client, conversation_id)
        await wait_for(lambda: provider.extractions if failing == "title" else provider.titles)  # the other run's call
        kicking.set()
        await harness.kick_background()
        await send(client, other)  # another turn ends, and its end kicks
        await wait_for(lambda: all(task.done() for task in harness._tasks))  # that kick has read, the title at its call
        titled.set()
        await wait_for(lambda: all(task.done() for task in harness._tasks))
        await wait_for(lambda: [run for run in harness.registry.runs if run not in runs.values()] == [])
        if failing == "title":
            await wait_for(lambda: not harness.registry.is_active(runs["memory"]))
            await held_with_no_task(client, [runs["title"]])
            assert await rows(client, "SELECT r.status, r.attempts, t.memory_status FROM runs r JOIN turns t"
                                      " ON t.run_id = r.source_turn_id WHERE r.id = ?", runs["memory"]) == [
                ("succeeded", 1, "indexed")]
            assert (len(provider.titles), len(provider.extractions)) == (0, 2)  # the other turn's extraction too
        else:
            await wait_for(lambda: not harness.registry.is_active(runs["title"]))
            await held_with_no_task(client, [runs["memory"]])
            assert await rows(client, "SELECT status, attempts FROM runs WHERE id = ?", runs["title"]) == [
                ("succeeded", 1)]
            assert (len(provider.titles), len(provider.extractions)) == (1, 1)


async def test_a_cancel_of_a_run_the_answers_commit_cannot_start_stays_with_it(tmp_path, monkeypatch):
    """A Cancel of the title run between the answer's commit and its start is answered cancelling; then its task
    cannot be made. It stays held with the Cancel it carries: the turn's end kick does not start it, nothing is sent
    for it in this launch, and a second Cancel is answered cancelling again. The Stop is in its record (the recorded
    Stop, ticket 74), so the next launch ends it cancelled, researcher, sending nothing."""
    data, keyring, provider = tmp_path / "data", FakeKeyring(), MockProvider()
    async with started(data, provider, keyring=keyring) as client:
        harness = client.state["harness"]
        reached, go = paused_after_the_answers_commit(harness)
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        await asyncio.wait_for(reached.wait(), 10)
        runs = await answer_runs(client, conversation_id)
        title = runs["title"]
        assert (await client.post(f"/api/runs/{title}/cancel")).json() == {"run_id": title, "status": "cancelling"}
        asked = failing_starts(monkeypatch, 1)
        kicking = kicks_held_back(harness)
        go.set()
        assert saved(await sending)
        # asked for by the answer's commit, no kick having run: the title run's task (which failed), then the memory's
        assert asked == [title, runs["memory"]]
        kicking.set()
        await wait_for(lambda: all(task.done() for task in harness._tasks))  # the turn's end kick has run
        assert asked == [title, runs["memory"]]  # and asked for neither again
        held = harness.registry.runs[title]
        assert (held.task, held.cancel_requested.is_set(), held.cancel_reason) == (None, True, "researcher")
        assert provider.titles == []
        assert (await client.post(f"/api/runs/{title}/cancel")).json() == {"run_id": title, "status": "cancelling"}
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", title) == [
            ("running", "researcher")]
    provider = MockProvider()
    async with started(data, provider, keyring=keyring, setup=False) as client:
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason, attempts FROM runs WHERE id = ?", title) == [
            ("cancelled", "researcher", 0)]
        assert provider.titles == []


async def test_a_close_between_the_answers_commit_and_a_title_start_that_fails_still_stops_then_runs_the_memory_run(
        tmp_path, monkeypatch):
    """The app closes once the answer has committed and before its runs start, and the title run's task cannot be
    made: the memory run, started on its own, starts stopped for the shutdown, which waits for its stop write (held up
    here); nothing is sent while the app is closed; the resume's kick runs the memory run once; the title run stays held
    with no task through the resume (Harness._start_answer_runs)."""
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        reached, go = paused_after_the_answers_commit(harness)
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        await asyncio.wait_for(reached.wait(), 10)
        runs = await answer_runs(client, conversation_id)
        asked = failing_starts(monkeypatch, 1)
        stopping, stopped = stop_write_held(monkeypatch)
        closing = asyncio.create_task(harness.shutdown())
        await wait_for(lambda: harness.registry.closed)
        go.set()
        assert await asyncio.to_thread(stopping.wait, 10)
        assert saved(await sending) and not closing.done()  # the shutdown still waits for the memory run's stop
        stopped.set()
        assert await closing == 0
        assert asked == [runs["title"], runs["memory"]]
        assert (list(harness.registry.runs), provider.titles, provider.extractions) == ([runs["title"]], [], [])
        await held_with_no_task(client, [runs["title"]])
        await harness.resume()
        await wait_for(lambda: provider.extractions and not harness.registry.is_active(runs["memory"]))
        assert await rows(client, "SELECT status, attempts FROM runs WHERE id = ?", runs["memory"]) == [
            ("succeeded", 1)]
        await held_with_no_task(client, [runs["title"]])
        assert (len(provider.titles), len(provider.extractions)) == (0, 1)


async def test_a_close_between_the_answers_commit_and_a_start_that_fails_sends_nothing_and_leaves_that_run_held(
        tmp_path, monkeypatch):
    """The app closes once the answer has committed and before its runs start, and the memory run's task cannot be
    made: the title run starts stopped for the shutdown, which waits for its stop write (held up here), though no other
    run started; nothing is sent while the app is closed; the memory run stays held with no task, so the resume's kick
    starts the title run alone; the next launch runs the memory run once and the title run not again."""
    data, keyring, provider = tmp_path / "data", FakeKeyring(), MockProvider()
    async with started(data, provider, keyring=keyring) as client:
        harness = client.state["harness"]
        reached, go = paused_after_the_answers_commit(harness)
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        await asyncio.wait_for(reached.wait(), 10)
        runs = await answer_runs(client, conversation_id)
        failing_starts(monkeypatch, 2)
        stopping, stopped = stop_write_held(monkeypatch)
        closing = asyncio.create_task(harness.shutdown())
        await wait_for(lambda: harness.registry.closed)
        go.set()
        assert await asyncio.to_thread(stopping.wait, 10)
        assert saved(await sending) and not closing.done()  # the shutdown still waits for the title run's stop
        stopped.set()
        assert await closing == 0
        assert (list(harness.registry.runs), provider.titles, provider.extractions) == ([runs["memory"]], [], [])
        await held_with_no_task(client, [runs["memory"]])
        await harness.resume()
        await wait_for(lambda: provider.titles and not harness.registry.is_active(runs["title"]))
        assert await rows(client, "SELECT status, attempts FROM runs WHERE id = ?", runs["title"]) == [("succeeded", 1)]
        await held_with_no_task(client, [runs["memory"]])
        assert provider.extractions == []
    provider = MockProvider()
    async with started(data, provider, keyring=keyring, setup=False) as client:
        await background_idle(client)
        assert sorted(await rows(client, "SELECT workflow, status, attempts FROM runs WHERE kind = 'background'")) == [
            ("memory", "succeeded", 1), ("title", "succeeded", 1)]
        assert (len(provider.titles), len(provider.extractions)) == (0, 1)


@pytest.mark.parametrize("kick", ["resume", "launch"])
async def test_a_kick_whose_first_start_fails_still_starts_the_other_run_once(tmp_path, monkeypatch, kick):
    """A kick reads two background runs recorded running and held by nothing (merges of the General project with
    nothing to merge, so each that starts ends failed at once), and the first one's task cannot be made: that run stays
    held with no task, as it is left, and the other is still started, once (Harness.kick_background, each run on its
    own), at a resume's kick and at a launch's."""
    data, ids = tmp_path / "data", [new_id(), new_id()]

    async def started_once(client, asked):
        registry = client.state["harness"].registry
        await wait_for(lambda: len(asked) == 2 and not registry.is_active(asked[1]))  # it ended, and was let go
        assert sorted(asked) == sorted(ids)  # each asked for once
        assert [inspect.getcoroutinestate(coro) for coro in refused] == [inspect.CORO_CLOSED]  # never left unawaited
        await held_with_no_task(client, asked[:1])
        assert await rows(client, "SELECT status FROM runs WHERE id = ?", asked[1]) == [("failed",)]
    async with started(data) as client:
        harness = client.state["harness"]
        assert await harness.shutdown() == 0  # none of them is held, as the resume or the next launch finds them
        [(general,)] = await rows(client, "SELECT id FROM projects WHERE kind = 'general'")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.executemany(
            "INSERT INTO runs (id, project_id, kind, workflow, inputs) VALUES (?, ?, 'background', 'merge', '{}')",
            [(run_id, general) for run_id in ids]))
        if kick == "resume":
            asked = failing_starts(monkeypatch, 1, refused=(refused := []))
            await harness.resume()
            await started_once(client, asked)
    if kick == "launch":
        asked = failing_starts(monkeypatch, 1, refused=(refused := []))
        async with started(data, setup=False) as client:
            await started_once(client, asked)


async def test_where_an_error_was_raised_is_logged_without_its_folders_on_windows_too():
    """The start-failure log lines say where the error was raised as file:line (backend.runs._where): a Windows path's
    folders, which may name the researcher's profile, are left out too."""
    from backend.runs import _where
    with pytest.raises(ValueError) as raised:
        exec(compile("raise ValueError()", "C:\\Users\\researcher\\Scholia\\backend\\runs.py", "exec"))
    assert _where(raised.value) == "runs.py:1"


async def test_a_cancel_whose_run_has_not_ended_within_the_wait_is_answered_cancelling(tmp_path, monkeypatch):
    """A Cancel of a title run at its call whose cancelled record is held up past the (shortened) wait: the record
    still says running, so the reply is cancelling; then it ends cancelled. Its cancelled write is held on the event
    loop before it reaches the writer, so the Cancel's own write (the recorded Stop) never waits behind it, whichever of
    the two is asked for first."""
    from backend import runs as runs_module
    provider = MockProvider()
    hold_titles(provider)  # never released
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await wait_for(lambda: provider.titles)
        title = (await answer_runs(client, conversation_id))["title"]
        writing, written, write = asyncio.Event(), asyncio.Event(), harness._write

        async def held_write(fn):  # its cancelled record (_background's stop) waits until `written`
            if fn.__qualname__.endswith("_background.<locals>.stop"):
                writing.set()
                await written.wait()
            return await write(fn)
        harness._write = held_write
        monkeypatch.setattr(runs_module, "CANCEL_WAIT_SECONDS", 0.2)
        cancel = asyncio.create_task(client.post(f"/api/runs/{title}/cancel"))
        await asyncio.wait_for(writing.wait(), 10)
        reply = await cancel  # the wait has passed while its write waits
        written.set()
        assert reply.json() == {"run_id": title, "status": "cancelling"}
        await background_idle(client)
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", title) == [
            ("cancelled", "researcher")]


async def test_while_the_turn_waits_for_its_runs_to_stop_as_the_app_closes_and_reopens_it_lets_go_of_the_conversation(
        tmp_path, monkeypatch):
    """The app closes once the answer has committed and before its runs start; they start stopped for the shutdown and
    the turn waits for their stops, whose write is held up; the shutdown gives up and the harness resumes (a refused
    restore). The turn waits only once its stream has ended, so the stream has said the answer is saved and its
    provider is not kept busy. Meanwhile the conversation takes the next message (spec 6.1: the turn ended at its
    commit), and a Stop on the turn, whose wait is shortened, is told it succeeded, as its record says. Then each run
    runs once."""
    from backend import runs as runs_module
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness, registry = client.state["harness"], client.state["harness"].registry
        reached, go = paused_after_the_answers_commit(harness)
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        await asyncio.wait_for(reached.wait(), 10)
        first = registry.turns[conversation_id]
        stopping, stopped, close_call = threading.Event(), threading.Event(), runs_module._close_call

        def paused(conn, call, data_dir):  # the first run's stop for the shutdown waits in its write until `stopped`
            if not stopping.is_set():
                stopping.set()
                assert stopped.wait(10)
            return close_call(conn, call, data_dir)
        monkeypatch.setattr(runs_module, "_close_call", paused)
        closing = asyncio.create_task(harness.shutdown(timeout=0.5))
        await wait_for(lambda: registry.closed)
        go.set()  # its runs start stopped, and the turn waits for them
        assert await asyncio.to_thread(stopping.wait, 10)
        assert await closing == 1  # the turn is still waiting
        await harness.resume()  # as a refused restore does
        # The turn waits for its runs only once its stream has ended: the stream has said the answer is saved while the
        # turn still waits for their held stop writes, and the finished turn keeps its provider busy no longer.
        assert saved(await asyncio.wait_for(sending, 10)) and not first.task.done()
        assert not harness.provider_busy(first.provider)
        monkeypatch.setattr(runs_module, "CANCEL_WAIT_SECONDS", 0.2)
        stop = await client.post(f"/api/runs/{first.run_id}/cancel")
        assert stop.json() == {"run_id": first.run_id, "status": "succeeded"}
        second = asyncio.create_task(client.post(f"/api/conversations/{conversation_id}/message/stream",
                                                 json={"content": "next"}))
        await wait_for(lambda: second.done() or registry.turns.get(conversation_id) not in (None, first))
        if second.done():  # refused at once
            assert second.result().status_code == 200, second.result().text
        stopped.set()
        response = await second
        assert response.status_code == 200 and events(response)[-1]["status"] == "succeeded"
        assert (await sending)[-1]["status"] == "succeeded"
        await background_idle(client)
        assert sorted(await rows(client, "SELECT workflow, status FROM runs WHERE kind = 'background'")) == [
            ("memory", "succeeded"), ("memory", "succeeded"), ("title", "succeeded")]
        assert (len(provider.titles), len(provider.extractions)) == (1, 2)


async def test_a_turn_that_waited_for_its_runs_through_a_resume_kicks_at_its_end(tmp_path):
    """The app closes once the answer has committed and before its runs start; they start stopped for the shutdown and
    the turn waits for their stop writes, held up on the event loop (the writer free); the shutdown gives up and the
    harness resumes (a refused restore). A background run recorded running after the resume's kick read (a merge of the
    General project with nothing to merge, which ends failed at once) is started by the turn's own end once the writes
    land, as when the turn waited inside its answer's start: it kicks after its wait, with the harness open again."""
    async with started(tmp_path / "data") as client:
        harness = client.state["harness"]
        reached, go = paused_after_the_answers_commit(harness)
        conversation_id = await new_conversation(client)
        sending = asyncio.create_task(send(client, conversation_id))
        await asyncio.wait_for(reached.wait(), 10)
        stopping, stopped, write = asyncio.Event(), asyncio.Event(), harness._write

        async def held_write(fn):  # the runs' stop writes wait before they reach the writer, until `stopped`
            if fn.__qualname__.endswith("_background.<locals>.stop"):
                stopping.set()
                await stopped.wait()
            return await write(fn)
        harness._write = held_write
        closing = asyncio.create_task(harness.shutdown(timeout=0.5))
        await wait_for(lambda: harness.registry.closed)
        go.set()  # its runs start stopped, and the turn waits for them
        await asyncio.wait_for(stopping.wait(), 10)
        assert await closing == 1  # the turn is still waiting
        await harness.resume()  # as a refused restore does; its kick has read
        [(general,)] = await rows(client, "SELECT id FROM projects WHERE kind = 'general'")
        merge = new_id()
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "INSERT INTO runs (id, project_id, kind, workflow, inputs) VALUES (?, ?, 'background', 'merge', '{}')",
            (merge, general)))
        assert saved(await sending)
        stopped.set()
        deadline = asyncio.get_running_loop().time() + 10
        while await rows(client, "SELECT status FROM runs WHERE id = ?", merge) != [("failed",)]:
            assert asyncio.get_running_loop().time() < deadline, "nothing started the run recorded after the kick"
            await asyncio.sleep(0.02)
        await background_idle(client)


KICK_READ = "SELECT id FROM runs WHERE kind = 'background' AND status = 'running'"  # kick_background's read


async def test_a_kick_whose_read_found_a_run_that_has_finished_since_starts_no_second_task_for_it(tmp_path):
    """A kick reads the title run recorded running while it is at its call; before the kick holds what it read, the
    run finishes and is let go. The kick starts no second task for it (Harness.kick_background passes over a run that
    has finished here)."""
    provider = MockProvider()
    titled = hold_titles(provider)
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        background, began, real_read = harness._background, [], harness._read
        read, holding = asyncio.Event(), asyncio.Event()

        def starting(active):  # every background run's task begins here
            began.append(active.run_id)
            return background(active)

        async def paused_read(fn):  # the kick's read of the runs recorded running, held up once it has read
            found = await real_read(fn)
            if any(isinstance(c, str) and c.startswith(KICK_READ) for c in fn.__code__.co_consts):
                read.set()
                await holding.wait()
            return found
        harness._background = starting
        conversation_id = await new_conversation(client)
        await send(client, conversation_id)
        await wait_for(lambda: provider.titles)  # at its call
        title = (await answer_runs(client, conversation_id))["title"]
        harness._read = paused_read
        kick = asyncio.create_task(harness.kick_background())
        await asyncio.wait_for(read.wait(), 10)  # it read the title run as running
        titled.set()
        await wait_for(lambda: not harness.registry.is_active(title))  # finished, and let go
        holding.set()
        await kick
        await background_idle(client)
        assert began.count(title) == 1
        await each_ran_once(client, provider)


async def test_a_run_record_in_records_while_the_app_is_closing_is_held_by_nothing_and_starts_at_a_resume(tmp_path):
    """Harness.record_in, unlike the answer's commit, holds nothing while the app is closing: the run it records then is
    recorded running and unheld (no local work starts its follow-on runs stopped). Here its transaction commits before
    the resume, so the resume's kick reads it and starts it."""
    from backend.runs import ActiveRun
    async with started(tmp_path / "data") as client:
        harness, db = client.state["harness"], client.state["db"]
        [(project,)] = await rows(client, "SELECT id FROM projects WHERE kind = 'general'")
        owner, began, background = ActiveRun(new_id(), "background", None), [], harness._background

        def starting(active):  # every background run's task begins here
            began.append(active.run_id)
            return background(active)
        harness._background = starting
        assert await harness.shutdown() == 0
        await asyncio.to_thread(db.write, lambda conn: harness.record_in(conn, owner, project, "index", {}))
        [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE workflow = 'index' AND status = 'running'")
        assert owner.follows == [] and not harness.registry.is_active(run_id)
        await harness.resume()
        await background_idle(client)
        assert began == [run_id]
