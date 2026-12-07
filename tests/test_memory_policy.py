"""Memory's policy wherever it is used (S1-21a fix batches 1 to 3, the `gpt-6-astra` review and its rechecks; slice-1 spec
sections 8 and 10; Harold's readings and his decision of 2026-10-23): a record's scope and validity are fixed when it is
written. Personal records hold only the researcher's own profile and preference statements, written from a Normal,
unlocked project, with no paper text; a later tightening, lock or move never retracts or converts them, nor copies of
them; a locked project recalls none. A record in a request is current and allowed when it is dispatched; a late
extraction never undoes a forget; a late write never keeps a deleted paper's text; memory switched off stops an admitted
turn at its next paid request. Each test failed before its fix."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from agentic import Scripted, call, steps_reply, tool_messages
from backend import memory, runs
from scholia_app import MockProvider, background_idle, send, started
from test_detached_tail import wait_for
from test_materials import project_of
from test_memory import candidate, conversation_in, extracted, forget, memory_off, rows, set_project

pytestmark = pytest.mark.asyncio


async def personal(client, project, content="I prefer answers about participant Alice"):
    response = await client.post("/api/memory", json={"project_id": project, "type": "preference", "scope": "personal",
                                                      "content": content})
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def recalled(client, project):
    return await asyncio.to_thread(client.state["db"].read, lambda conn: [
        r["content"] for r in memory.recall_candidates(conn, project)])


async def tighten(client, project, how):
    if how == "lock":
        response = await client.post(f"/api/projects/{project}/review-lock", json={"locked": True})
    else:
        response = await client.post(f"/api/projects/{project}/sensitivity", json={"level": how})
    assert response.status_code == 200, response.text


async def turn_in(client, project, message):
    """A succeeded turn of project with this message, and a memory extraction run for it (as a primary commit writes)."""
    def write(conn):
        conversation, turn, run = memory.new_id(), memory.new_id(), memory.new_id()
        conn.execute("INSERT INTO conversations (id, project_id, title) VALUES (?, ?, 't')", (conversation, project))
        conn.execute("INSERT INTO runs (id, project_id, conversation_id, kind, workflow, status, inputs) VALUES"
                     " (?, ?, ?, 'turn', 'agent', 'succeeded', '{}')", (turn, project, conversation))
        conn.execute("INSERT INTO turns (run_id, conversation_id, seq, author, user_message, answer) VALUES"
                     " (?, ?, 0, 'researcher', ?, '{\"text\": \"ok\"}')", (turn, conversation, json.dumps({"text": message})))
        conn.execute("INSERT INTO runs (id, project_id, kind, workflow, source_turn_id, inputs) VALUES"
                     " (?, ?, 'background', 'x', ?, '{}')", (run, project, turn))
        return run
    return await asyncio.to_thread(client.state["db"].write, write)


async def test_a_private_projects_restatement_never_confirms_a_personal_proposal(tmp_path):
    # 2
    async with started(tmp_path / "data") as client:
        normal, private, other = await project_of(client, "N"), await project_of(client, "P", level="private"), \
            await project_of(client, "O")
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=normal, scope="personal", kind="preference", content="I prefer tables about Alice",
            status="proposed", sources=[("project", normal)]))
        run = await turn_in(client, private, "I prefer tables about Alice")
        await asyncio.to_thread(client.state["db"].write, lambda conn: memory.apply_extraction(conn, run, [
            {"type": "preference", "content": "I prefer tables about Alice", "status": "confirmed",
             "span": "i prefer tables about alice", "replaces": ""}]))
        assert await rows(client, "SELECT status FROM memory_records WHERE id = ?", proposal) == [("proposed",)]
        assert await recalled(client, other) == []
        # nor does its turn become a source that keeps the personal record (the internal review of M2 audit area 4)
        assert await rows(client, "SELECT source_kind, source_id FROM memory_sources WHERE memory_id = ?", proposal) == [
            ("project", normal)]


async def test_a_late_extraction_never_undoes_a_forget_made_in_another_project(tmp_path):
    # 4: the shared personal scope
    provider = MockProvider()
    release = asyncio.Event()

    async def held(body):
        await release.wait()
        return provider.answer(json.dumps({"records": [{"type": "preference", "content": "I prefer tables",
                                                        "status": "confirmed", "span": "i prefer tables",
                                                        "replaces": ""}]}), cost=0.001)
    async with started(tmp_path / "data", provider) as client:
        a, b = await project_of(client, "A"), await project_of(client, "B")
        provider.memory_replies.append(held)
        await send(client, await conversation_in(client, b), "I prefer tables")
        await wait_for(lambda: provider.extractions)
        in_a = await conversation_in(client, a)
        await send(client, in_a, "Remember: I prefer tables")
        await send(client, in_a, "Forget: I prefer tables")
        assert await rows(client, "SELECT count(*) FROM memory_records WHERE content = 'I prefer tables'") == [(0,)]
        release.set()
        await background_idle(client)
        assert await rows(client, "SELECT status FROM memory_records WHERE content = 'I prefer tables'"
                                  " AND status IN ('confirmed', 'inferred')") == []


async def test_a_forget_in_the_views_counts_as_later_too(tmp_path):
    async with started(tmp_path / "data") as client:
        a = await project_of(client, "A")
        run = await turn_in(client, a, "I prefer tables")
        record = await personal(client, a, "I prefer tables")
        assert (await forget(client, record)).json() == {"ok": True}
        await asyncio.to_thread(client.state["db"].write, lambda conn: memory.apply_extraction(conn, run, [
            {"type": "preference", "content": "I prefer tables", "status": "confirmed", "span": "i prefer tables",
             "replaces": ""}]))
        assert await rows(client, "SELECT status FROM memory_records WHERE content = 'I prefer tables'") == [("proposed",)]


async def test_a_reply_recorded_after_its_paper_was_deleted_keeps_none_of_its_text(tmp_path, monkeypatch):
    # 5: the receipt is recorded after the deletion committed; a terminal write that then fails must find nothing held
    from cited import Provider, cited, with_papers
    from test_search import WAGES
    provider = Provider()
    async with cited(tmp_path, provider) as client:
        project, [paper] = await with_papers(client, WAGES)

        async def deleting(body):  # the paper's deletion starts as the reply arrives, and commits before it is recorded
            deleted.append(asyncio.create_task(client.delete(f"/api/materials/{paper}")))
            return provider.answer(json.dumps({"records": [{"type": "event", "content": "CANARY wages rose",
                                                            "status": "proposed", "span": "", "replaces": ""}]}))
        deleted = []
        provider.memory_replies.append(deleting)
        write = runs.Harness._write

        async def recorded_after_the_deletion(self, fn):
            if deleted and fn.__qualname__.endswith("_call.<locals>.record"):
                assert (await deleted[0]).status_code == 200
            return await write(self, fn)
        monkeypatch.setattr(runs.Harness, "_write", recorded_after_the_deletion)
        real = runs.Harness._finish_background

        def failing(self, conn, active, *args, **kwargs):
            if conn.execute("SELECT workflow FROM runs WHERE id = ?", (active.run_id,)).fetchone()[0] == "memory":
                raise RuntimeError("the terminal write failed")
            return real(self, conn, active, *args, **kwargs)
        monkeypatch.setattr(runs.Harness, "_finish_background", failing)
        await send(client, await conversation_in(client, project), "What do minimum wages do to earnings?")
        await wait_for(lambda: deleted and deleted[0].done(), timeout=20)
        await asyncio.sleep(1.0)  # its receipt recorded, its terminal write failed
        assert "CANARY" not in json.dumps(await rows(client, "SELECT inputs FROM runs"))
        assert "CANARY" not in json.dumps(await rows(client, "SELECT data FROM run_events"))
        assert not await rows(client, "SELECT 1 FROM materials WHERE id = ?", paper)


async def test_memory_switched_off_mid_turn_stops_the_turns_memory_tools(tmp_path):
    # 6: the switch is read when it is used, not at admission
    from cited import cited, with_papers
    from test_search import WAGES
    switched = {}

    async def off_then_read(body):
        await memory_off(switched["client"], switched["project"])
        return steps_reply(provider, [call("read_memory"), call("update_progress", "c2", kind="next_step",
                                                                text="Screen them")])
    provider = Scripted(off_then_read, "Done.")
    async with cited(tmp_path, provider) as client:
        project, _ = await with_papers(client, WAGES)
        switched.update(client=client, project=project)
        await client.post("/api/memory", json={"project_id": project, "type": "decision", "content": "SECRET decision"})
        await send(client, await conversation_in(client, project), "Translate this: hello")
        read, noted = tool_messages(provider.agent_steps[1])
        assert "SECRET" not in read["content"] and "nothing is recalled" in read["content"]
        assert "not kept" in noted["content"]
        assert await rows(client, "SELECT count(*) FROM memory_records WHERE type = 'agent_note'") == [(0,)]


async def test_memory_switched_off_mid_turn_ends_a_turn_that_recalled_memory(tmp_path):
    # fix batch 2 (finding 4) replaces dropping the sections: the turn's first step and its reply held recalled memory,
    # so the turn ends at the next step boundary, revoked, rather than sending a later step
    from cited import cited, with_papers
    from test_search import WAGES
    switched = {}

    async def off_then_list(body):
        await memory_off(switched["client"], switched["project"])
        return steps_reply(provider, [call("list_materials")])
    provider = Scripted(off_then_list, "Done.")
    async with cited(tmp_path, provider) as client:
        project, _ = await with_papers(client, WAGES)
        switched.update(client=client, project=project)
        await client.post("/api/memory", json={"project_id": project, "type": "decision", "content": "SECRET decision"})
        stream = await send(client, await conversation_in(client, project), "What did we decide last time?")
        assert "SECRET" in json.dumps(provider.agent_steps[0])
        assert len(provider.agent_steps) == 1 and stream[-1]["cancel_reason"] == "revoked"


async def test_a_personal_inference_waits_in_things_to_confirm(tmp_path):
    # 8: ticket 31: personal inferred stays proposed and unused until confirmed
    provider = MockProvider()
    extracted(provider, candidate("I prefer short answers", "inferred", "preference", span="i prefer short answers"))
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        await send(client, await conversation_in(client, project), "I prefer short answers, I think")
        await background_idle(client)
        assert await rows(client, "SELECT scope, status FROM memory_records WHERE type = 'preference'") == [
            ("personal", "proposed")]
        review = (await client.get(f"/api/memory/review?project_id={project}")).json()
        assert [p["content"] for p in review["proposals"]] == ["I prefer short answers"]


async def test_a_request_with_recalled_memory_never_says_memory_is_unavailable(tmp_path):
    # 9
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        await client.post("/api/memory", json={"project_id": project, "type": "decision", "content": "We dropped the pilot"})
        await send(client, await conversation_in(client, project), "Why did I drop the pilot? We decided last time.")
        system = provider.answers[-1]["messages"][0]["content"]
        assert "We dropped the pilot" in system and "not available yet" not in system


# Fix batch 2 (gpt-6-astra recheck 2 on f8e5349): every source kind, status, switch and section


async def test_a_superseded_record_never_leaves_at_dispatch(tmp_path):
    # 3: only current statuses
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        record = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "We use interviews"})).json()
        await client.patch(f"/api/memory/{record['id']}", json={"version": 1, "content": "We use surveys"})
        assert await asyncio.to_thread(client.state["db"].read,
                                       lambda conn: memory.allowed(conn, project, [record["id"]])) is False


async def test_memory_off_mid_turn_ends_a_turn_whose_chain_holds_memory(tmp_path):
    # 4: the chain is never rewritten (model-route rule 5), so a turn that read memory stops at the next step boundary
    from cited import cited, with_papers
    from test_search import WAGES
    switched = {}

    async def read_then_off(body):
        return steps_reply(provider, [call("read_memory")])

    async def off_then_list(body):
        await memory_off(switched["client"], switched["project"])
        return steps_reply(provider, [call("list_materials", "c2")])
    provider = Scripted(read_then_off, off_then_list, "Done.")
    async with cited(tmp_path, provider) as client:
        project, _ = await with_papers(client, WAGES)
        switched.update(client=client, project=project)
        await client.post("/api/memory", json={"project_id": project, "type": "decision", "content": "CANARY decision"})
        stream = await send(client, await conversation_in(client, project), "Translate this: hello")
        assert len(provider.agent_steps) == 2  # no third request carries the memory tool's result
        assert stream[-1]["status"] == "cancelled" and stream[-1]["cancel_reason"] == "revoked"


async def test_a_decision_in_project_state_is_not_said_missing(tmp_path):
    # 6
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        conversation = await conversation_in(client, project)
        await send(client, conversation, "Remember: we decided our method is semi-structured interviews")
        await send(client, conversation, "Which method did we decide on last time?")
        system = provider.answers[-1]["messages"][0]["content"]
        # said conditionally, never against what the request holds (fix batch 2's review: an unrelated state record
        # must not remove it either)
        assert "semi-structured interviews" in system and memory.MISSING in system
        assert memory.MISSING.startswith("If neither USER MEMORY nor PROJECT STATE holds")


# Fix batch 2, internal review: dependencies only where the text may come from another record, flat, never a cascade


async def extraction_shown(client, project, message, shown, candidates):
    run = await turn_in(client, project, message)

    def extract(conn):
        conn.execute("UPDATE runs SET inputs = json_set(inputs, '$.memory_ids', json(?)) WHERE id = ?",
                     (json.dumps(shown), run))
        return memory.apply_extraction(conn, run, candidates)
    return await asyncio.to_thread(client.state["db"].write, extract)


async def test_records_extracted_generation_after_generation_stay_recalled_and_quick(tmp_path):
    import time
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        for generation in range(12):
            shown = [r for (r,) in await rows(client, "SELECT id FROM memory_records ORDER BY rowid DESC LIMIT 20")]
            await extraction_shown(client, project, f"We use method {generation} and tool {generation}", shown, [
                {"type": "decision", "content": f"We use method {generation} and tool {generation}", "status": "confirmed",
                 "span": f"we use method {generation} and tool {generation}", "replaces": ""},
                {"type": "event", "content": f"Answer said thing {generation}", "status": "proposed", "span": "",
                 "replaces": ""}])
        started_at = time.monotonic()
        found = await asyncio.to_thread(client.state["db"].read, lambda conn: memory.recall_candidates(conn, project))
        assert len(found) == 12 and time.monotonic() - started_at < 1.0


async def test_a_confirmed_preference_in_the_researchers_own_words_reaches_other_projects(tmp_path):
    async with started(tmp_path / "data") as client:
        b, c = await project_of(client, "B"), await project_of(client, "C")
        state = (await client.post("/api/memory", json={"project_id": b, "type": "decision", "content": "B's own"})).json()
        await extraction_shown(client, b, "I prefer APA citations always", [state["id"]], [
            {"type": "preference", "content": "I prefer APA citations always", "status": "confirmed",
             "span": "i prefer apa citations always", "replaces": ""}])
        assert await recalled(client, c) == ["I prefer APA citations always"]


async def test_forgetting_a_record_never_deletes_one_confirmed_from_the_researchers_words(tmp_path):
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        shown = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                         "content": "Decision A"})).json()["id"]
        await extraction_shown(client, project, "The sample is thirty nurses", [shown], [
            {"type": "project_state", "content": "The sample is thirty nurses", "status": "confirmed",
             "span": "the sample is thirty nurses", "replaces": ""}])
        assert (await forget(client, shown)).json() == {"ok": True}
        assert await rows(client, "SELECT content FROM memory_records WHERE type = 'project_state'") == [
            ("The sample is thirty nurses",)]


async def test_an_earlier_decision_question_keeps_its_cannot_be_found_line_beside_unrelated_state(tmp_path):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        await client.post("/api/memory", json={"project_id": project, "type": "project_state",
                                               "content": "Our research question is about wages"})
        await send(client, await conversation_in(client, project), "Which sampling method did we decide on last time?")
        assert memory.MISSING in provider.answers[-1]["messages"][0]["content"]


# Fix batch 3 (gpt-6-astra recheck 3 on 9dd3ff7; Harold's decision of 2026-10-23): a record's scope and validity are
# fixed when it is written. The reviewer's cases R1, R2, R6 and R7, asserting the decided rule.


def allowed_in(client, project, ids):
    return asyncio.to_thread(client.state["db"].read, lambda conn: memory.allowed(conn, project, ids))


async def noted_after_recalling(client, project, recalled_ids, text="Ask Alice"):
    """An agent's note written by a turn of project whose requests held recalled_ids."""
    run = await turn_in(client, project, "x")

    def noted(conn):
        turn = conn.execute("SELECT source_turn_id FROM runs WHERE id = ?", (run,)).fetchone()[0]
        conn.execute("UPDATE runs SET inputs = json_set(inputs, '$.memory_ids', json(?)) WHERE id = ?",
                     (json.dumps(recalled_ids), turn))
        return memory.note(conn, project_id=project, run_id=turn, kind="next_step", text=text, materials=())
    return await asyncio.to_thread(client.state["db"].write, noted)


@pytest.mark.parametrize("how", ["private", "local_only", "lock"])
async def test_a_later_tightening_never_retracts_or_converts_a_personal_record(tmp_path, how):
    # decision point 2: a request already holding it stays dispatchable; other projects still recall it; a locked
    # project recalls none, a Private or Local only one recalls personal records as before
    async with started(tmp_path / "data") as client:
        a, b = await project_of(client, "A"), await project_of(client, "B")
        record = await personal(client, a)
        conversation = await conversation_in(client, b)
        run = memory.new_id()
        db = client.state["db"]
        await asyncio.to_thread(db.write, lambda conn: conn.execute(
            "INSERT INTO runs (id, project_id, conversation_id, kind, workflow, inputs) VALUES (?, ?, ?, 'turn', 'agent', ?)",
            (run, b, conversation, json.dumps({"memory_ids": [record]}))))
        await tighten(client, a, how)
        assert await asyncio.to_thread(db.read, lambda conn: runs.may_dispatch(conn, run)) is True
        assert await rows(client, "SELECT scope, project_id FROM memory_records WHERE id = ?", record) == [("personal", a)]
        assert await recalled(client, b) == ["I prefer answers about participant Alice"]
        locked = how == "lock"
        found = await asyncio.to_thread(db.read, lambda conn: [r["content"] for r in memory.recall_candidates(
            conn, a, locked=locked)])
        assert found == ([] if locked else ["I prefer answers about participant Alice"])


async def test_r1_a_note_from_a_personal_record_stays_after_that_records_conversation_moves(tmp_path):
    # R1: B writes a note after recalling A's personal record; A's conversation moves into Private project C
    async with started(tmp_path / "data") as client:
        a, b = await project_of(client, "A"), await project_of(client, "B")
        c = await project_of(client, "C", level="private")
        in_a = await conversation_in(client, a)
        await send(client, in_a, "Remember: I prefer answers about participant Alice")
        [(source,)] = await rows(client, "SELECT id FROM memory_records WHERE scope = 'personal'")
        note = await noted_after_recalling(client, b, [source])
        assert (await client.post(f"/api/conversations/{in_a}/move", json={"project_id": c})).status_code == 200
        assert await rows(client, "SELECT scope FROM memory_records WHERE id = ?", source) == [("personal",)]
        assert await allowed_in(client, b, [source, note]) is True
        assert await recalled(client, b) == ["I prefer answers about participant Alice"]
        assert {k for k, _ in await rows(client, "SELECT source_kind, source_id FROM memory_sources WHERE memory_id = ?",
                                         note)} == {"run"}  # no derived sources: nothing follows another record


async def test_r2_an_answer_restating_a_personal_record_stays_sendable_after_its_project_tightens(tmp_path):
    # R2: B's answer restated A's personal record; A turns Private; B's history and extraction may still carry it
    async with started(tmp_path / "data") as client:
        a, b = await project_of(client, "A"), await project_of(client, "B")
        source = await personal(client, a)
        run = await turn_in(client, b, "x")
        await tighten(client, a, "private")

        def extract(conn):
            conn.execute("UPDATE runs SET inputs = json_set(inputs, '$.memory_ids', json(?)) WHERE id = ?",
                         (json.dumps([source]), run))
            return memory.apply_extraction(conn, run, [
                {"type": "event", "content": "Alice prefers tables", "status": "proposed", "span": "", "replaces": ""}])
        assert await asyncio.to_thread(client.state["db"].write, extract) is not None
        assert await allowed_in(client, b, [source]) is True


async def test_r6_r7_a_note_stays_in_where_we_left_off_and_the_export_after_its_source_tightens(tmp_path):
    # R6 and R7: B's note written after recalling A's personal record; A turns Private; B's Where we left off shows
    # it, and B's export (B is Normal) holds it without a passphrase: its validity was fixed when it was written
    from test_backups import archived_run, read
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        a, b = await project_of(client, "A"), await project_of(client, "B")
        source = await personal(client, a)
        note = await noted_after_recalling(client, b, [source], "Ask Alice about tables")
        await tighten(client, a, "private")
        assert await allowed_in(client, b, [note]) is True
        assert (await client.get(f"/api/projects/{b}/left-off")).json()["next_step"]["content"] == "Ask Alice about tables"
        export = await archived_run(client, f"/api/projects/{b}/export", {"destination": str(destination)})
        assert export.status == "succeeded"
    held = json.loads(read(destination / export.result["file"].rsplit("/", 1)[1], "memory.json"))
    assert [r["content"] for r in held] == ["Ask Alice about tables"]


async def test_a_project_record_resting_on_a_moved_turn_stays_its_projects(tmp_path):
    # decision point 3: project records never leave their project, except with a moved conversation (G9); one another
    # conversation also stands behind stays, and stays allowed
    async with started(tmp_path / "data") as client:
        normal, private = await project_of(client, "N"), await project_of(client, "P", level="private")
        moving, staying = await conversation_in(client, normal), await conversation_in(client, normal)
        await send(client, staying, "Remember: the sample is 30 nurses")
        await send(client, moving, "Correct: the sample is 40 nurses")  # its sources: both conversations' turns
        assert (await client.post(f"/api/conversations/{moving}/move", json={"project_id": private})).status_code == 200
        [(record, project)] = await rows(client, "SELECT id, project_id FROM memory_records"
                                                 " WHERE content = 'the sample is 40 nurses'")
        assert project == normal and await allowed_in(client, normal, [record]) is True


async def test_a_personal_record_carries_no_paper_and_an_answers_preference_stays_the_projects(tmp_path):
    # decision point 1: personal records hold only what the researcher states or confirms, with no paper text
    from cited import cited, with_papers
    from test_search import WAGES
    async with cited(tmp_path) as client:
        project, [paper] = await with_papers(client, WAGES)
        run = await turn_in(client, project, "I prefer short answers")

        def extract(conn):
            conn.execute("UPDATE runs SET inputs = json_set(inputs, '$.context_materials', json(?)) WHERE id = ?",
                         (json.dumps([paper]), run))
            return memory.apply_extraction(conn, run, [
                {"type": "preference", "content": "I prefer short answers", "status": "confirmed",
                 "span": "i prefer short answers", "replaces": ""},
                {"type": "preference", "content": "Prefers minimum wage studies", "status": "proposed", "span": "",
                 "replaces": ""}])
        await asyncio.to_thread(client.state["db"].write, extract)
        found = dict(await rows(client, "SELECT content, scope FROM memory_records WHERE type = 'preference'"))
        assert found == {"I prefer short answers": "personal", "Prefers minimum wage studies": "project"}
        assert await rows(client, "SELECT count(*) FROM memory_sources s JOIN memory_records m ON m.id = s.memory_id"
                                  " WHERE m.scope = 'personal' AND s.source_kind = 'material'") == [(0,)]


async def test_r3_editing_a_proposal_makes_a_new_version_so_a_request_holding_the_old_text_is_refused(tmp_path):
    # fix batch 4 (recheck 4, finding 2): one stable id across versions; the request names the version it holds
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use interviews", status="proposed",
            sources=[("project", project)]))
        run = await turn_in(client, project, "x")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE runs SET status = 'running', inputs = json_set(inputs, '$.memory_ids', json(?), '$.memory_versions',"
            " json(?)) WHERE id = ?", (json.dumps([proposal]), json.dumps({proposal: 1}), run)))
        dispatchable = lambda: asyncio.to_thread(client.state["db"].read,  # noqa: E731
                                                 lambda conn: runs.may_dispatch(conn, run))
        assert await dispatchable() is True
        edited = await client.patch(f"/api/memory/{proposal}", json={"version": 1, "content": "We use surveys"})
        assert edited.status_code == 200, edited.text
        assert edited.json()["id"] == proposal and edited.json()["version"] > 1
        assert await dispatchable() is False  # the request that held "interviews"
        assert await rows(client, "SELECT content, status FROM memory_records WHERE type = 'decision'") == [
            ("We use surveys", "confirmed")]  # nothing of the old text is kept


async def test_r4_memory_off_refuses_a_nested_paid_request_of_a_turn_holding_memory(tmp_path):
    # R4: switched off during the first step, which calls answer_from_library: its inner request is never sent
    from cited import cited, with_papers
    from test_search import WAGES
    switched = {}

    async def off_then_answer(body):
        await memory_off(switched["client"], switched["project"])
        return steps_reply(provider, [call("answer_from_library", question="What do minimum wages do?")])
    provider = Scripted(off_then_answer, "Done.", inner=["Minimum wages raise earnings [S1.1]."])
    async with cited(tmp_path, provider) as client:
        project, _ = await with_papers(client, WAGES)
        switched.update(client=client, project=project)
        await client.post("/api/memory", json={"project_id": project, "type": "decision", "content": "SECRET decision"})
        stream = await send(client, await conversation_in(client, project), "What did we decide last time?")
        assert "SECRET" in json.dumps(provider.agent_steps[0])
        assert provider.inners == [] and len(provider.agent_steps) == 1
        assert stream[-1]["status"] == "cancelled" and stream[-1]["cancel_reason"] == "revoked"


async def test_r5_forget_removes_a_held_extraction_output_that_was_shown_the_record(tmp_path):
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        shown = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                         "content": "Decision A"})).json()["id"]
        run = await turn_in(client, project, "x")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE runs SET inputs = json_set(inputs, '$.memory_ids', json(?), '$.held.output', json(?)) WHERE id = ?",
            (json.dumps([shown]), json.dumps({"records": [{"content": "CANARY restating Decision A"}]}), run)))
        assert (await forget(client, shown)).json() == {"ok": True}
        assert "CANARY" not in json.dumps(await rows(client, "SELECT inputs FROM runs"))


async def test_r8_every_source_kind_a_record_may_have_is_named_in_both_languages():
    # R8: the memory views name a record's sources by catalog key; no raw key is ever shown
    import re
    from pathlib import Path
    from backend.db import migrations
    kinds = re.search(r"NEW\.source_kind NOT IN \(([^)]*)\)", migrations._0008).group(1)
    root = Path(__file__).resolve().parents[1] / "frontend" / "src" / "i18n"
    for catalog in ("en.json", "zh-CN.json"):
        keys = json.loads((root / catalog).read_text(encoding="utf-8"))
        assert [k for k in re.findall(r"'(\w+)'", kinds) if f"memory.source.{k}" not in keys] == []


# Fix batch 3, internal review


async def test_a_record_saying_the_opposite_of_the_researchers_words_is_never_theirs(tmp_path):
    # P2: "not" and "no" are terms a confirmed record must find in the researcher's words, never dropped as common
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        run = await turn_in(client, project, "I prefer tables in every answer")
        await asyncio.to_thread(client.state["db"].write, lambda conn: memory.apply_extraction(conn, run, [
            {"type": "preference", "content": "I prefer not tables in every answer", "status": "confirmed",
             "span": "i prefer tables in every answer", "replaces": ""}]))
        assert await rows(client, "SELECT scope, status FROM memory_records") == [("project", "proposed")]


async def test_an_extraction_shown_a_proposal_edited_since_still_writes_as_proposals(tmp_path):
    # P3: an edited proposal is a replaced record (section 8), not a forgotten one: only a Forget's tombstone stops it
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use interviews", status="proposed",
            sources=[("project", project)]))
        run = await turn_in(client, project, "We sample thirty nurses")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE runs SET inputs = json_set(inputs, '$.memory_ids', json(?)) WHERE id = ?", (json.dumps([proposal]), run)))
        await client.patch(f"/api/memory/{proposal}", json={"version": 1, "content": "We use surveys"})
        written = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.apply_extraction(conn, run, [
            {"type": "project_state", "content": "We sample thirty nurses", "status": "confirmed",
             "span": "we sample thirty nurses", "replaces": ""}]))
        assert written is not None and written["counts"]["confirmed"] == 1


async def test_an_extraction_holding_no_record_is_refused_at_dispatch_once_memory_is_off(tmp_path, monkeypatch):
    # P3: memory off after the extraction's own check and before its request leaves: nothing is sent
    provider = MockProvider()
    extracted(provider, candidate("we sample thirty nurses", span="we sample thirty nurses"))
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        facts = runs.Harness._route_facts

        async def switched_off_meanwhile(self, *args, **kwargs):
            if sys._getframe(1).f_code.co_name == "_extraction_call":
                await memory_off(client, project)
            return await facts(self, *args, **kwargs)
        monkeypatch.setattr(runs.Harness, "_route_facts", switched_off_meanwhile)
        await send(client, await conversation_in(client, project), "We sample thirty nurses")
        await background_idle(client)
        assert provider.extractions == []
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE workflow = 'memory'") == [
            ("cancelled", "revoked")]


# Fix batch 3, internal recheck: the negation compared both ways, and never the second word


@pytest.mark.parametrize("content, said", [
    ("I like short answers", "I do not like short answers"), ("I want summaries", "I don't want summaries"),
    ("I want summaries", "I want no summaries"), ("Prefer tabs", "Prefer tabs, no spaces"),
    ("I want summaries", "I never want summaries"), ("我喜欢摘要", "我不喜欢摘要"), ("Python", "not Python"),
    ("tables", "no tables")])
async def test_a_record_dropping_the_researchers_negation_is_never_theirs(content, said):
    assert memory.cap({"content": content, "span": said, "status": "confirmed"}, said, "researcher") == "proposed"


async def test_the_researchers_own_negated_words_stay_theirs():
    said = "I do not want summaries in every answer"
    assert memory.cap({"content": said, "span": said, "status": "confirmed"}, said, "researcher") == "confirmed"


# Fix batch 4 (gpt-6-astra recheck 4 on b46b7b1)


@pytest.mark.parametrize("how", ["private", "local_only", "lock"])
async def test_a_personal_record_is_never_rewritten_once_its_project_is_tightened(tmp_path, how):
    # finding 1: every new write of personal text takes the write policy now, in one place (the database's trigger)
    async with started(tmp_path / "data") as client:
        a, b = await project_of(client, "A"), await project_of(client, "B")
        record = await personal(client, a, "I prefer tables")
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=a, scope="personal", kind="preference", content="I prefer short answers", status="proposed",
            sources=[("project", a)]))
        await tighten(client, a, how)
        edited = await client.patch(f"/api/memory/{record}", json={"version": 1, "content": "I prefer tables about Alice"})
        assert (edited.status_code, edited.json()["code"]) == (400, "personal_from_strict")
        kept = await client.post("/api/memory/review", json={"id": proposal, "action": "keep", "version": 1})
        assert (kept.status_code, kept.json()["code"]) == (400, "personal_from_strict")
        assert await recalled(client, b) == ["I prefer tables"]
        with pytest.raises(Exception, match="personal_from_strict"):
            await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
                conn, project_id=a, scope="personal", kind="preference", content="I prefer charts", status="confirmed",
                sources=[("project", a)]))


async def test_forgetting_an_edited_proposal_takes_what_an_extraction_held_for_it(tmp_path):
    # finding 2, first case: the edit keeps the record's id, so its Forget reaches the run that was shown it
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use interviews", status="proposed",
            sources=[("project", project)]))
        run = await turn_in(client, project, "x")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE runs SET inputs = json_set(inputs, '$.memory_ids', json(?), '$.held.output', json(?)) WHERE id = ?",
            (json.dumps([proposal]), json.dumps({"records": [{"content": "CANARY interviews"}]}), run)))
        await client.patch(f"/api/memory/{proposal}", json={"version": 1, "content": "We use surveys"})
        [(current,)] = await rows(client, "SELECT id FROM memory_records WHERE type = 'decision'")
        assert (await forget(client, current)).json() == {"ok": True}
        assert "CANARY" not in json.dumps(await rows(client, "SELECT inputs FROM runs"))
        assert await asyncio.to_thread(client.state["db"].write, lambda conn: memory.apply_extraction(conn, run, [
            {"type": "decision", "content": "We use interviews", "status": "proposed", "span": "",
             "replaces": ""}])) is None


async def test_a_late_extraction_never_restores_a_proposal_the_researcher_edited(tmp_path):
    # finding 2, second case (section 8, checklist L7): an edit in the views after the extraction started makes its
    # candidate a proposal naming the record
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use interviews", status="proposed",
            sources=[("project", project)]))
        run = await turn_in(client, project, "We use interviews")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE runs SET started_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-1 second'),"
            " inputs = json_set(inputs, '$.memory_ids', json(?)) WHERE id = ?", (json.dumps([proposal]), run)))
        await client.patch(f"/api/memory/{proposal}", json={"version": 1, "content": "We use surveys"})
        await asyncio.to_thread(client.state["db"].write, lambda conn: memory.apply_extraction(conn, run, [
            {"type": "decision", "content": "We use interviews", "status": "confirmed", "span": "we use interviews",
             "replaces": proposal}]))
        assert sorted(await rows(client, "SELECT content, status FROM memory_records WHERE type = 'decision'")) == [
            ("We use interviews", "proposed"), ("We use surveys", "confirmed")]


# Fix batch 4, internal review: the writers test the subject the database does (the record's own project)


async def test_a_command_in_a_normal_project_saves_a_tightened_projects_personal_proposal_as_its_own(tmp_path):
    async with started(tmp_path / "data") as client:
        a, b = await project_of(client, "A"), await project_of(client, "B")
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=a, scope="personal", kind="preference", content="I prefer short answers", status="proposed",
            sources=[("project", a)]))
        await tighten(client, a, "private")
        stream = await send(client, await conversation_in(client, b), "Remember: I prefer short answers")
        assert stream[-1]["status"] == "succeeded"
        assert sorted(await rows(client, "SELECT id = ?, project_id, status FROM memory_records", proposal)) == [
            (0, b, "confirmed"), (1, a, "proposed")]


async def test_an_extraction_restating_a_tightened_projects_personal_proposal_still_writes(tmp_path):
    async with started(tmp_path / "data") as client:
        a, b = await project_of(client, "A"), await project_of(client, "B")
        await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=a, scope="personal", kind="preference", content="I prefer short answers", status="proposed",
            sources=[("project", a)]))
        await tighten(client, a, "lock")
        run = await turn_in(client, b, "I prefer short answers")
        written = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.apply_extraction(conn, run, [
            {"type": "preference", "content": "I prefer short answers", "status": "confirmed",
             "span": "i prefer short answers", "replaces": ""}]))
        assert written["counts"]["confirmed"] == 1  # the researcher's words, saved here as with a command
        assert await rows(client, "SELECT project_id, status FROM memory_records WHERE project_id = ?", b) == [
            (b, "confirmed")]


# Fix batch 5 (connector thread PRRT_kwDOU3W1686vOf3W): a stale Forget in Things to confirm


async def test_a_stale_forget_never_deletes_a_proposal_kept_or_edited_since(tmp_path):
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        target = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "We use interviews"})).json()["id"]
        made = lambda content: asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(  # noqa: E731
            conn, project_id=project, scope="project", kind="decision", content=content, status="proposed",
            sources=[("project", project)], replaces=None))
        kept, edited = await made("We use surveys"), await made("We use diaries")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE memory_records SET supersedes_id = ? WHERE id = ?", (target, kept)))
        assert (await client.post("/api/memory/review", json={"id": kept, "action": "keep", "version": 1})).status_code == 200
        assert (await client.patch(f"/api/memory/{edited}", json={"version": 1, "content": "We use diaries, weekly"})
                ).status_code == 200
        for record in (kept, edited):  # shown at version 1, as proposals, in another window
            stale = await client.post("/api/memory/review", json={"id": record, "action": "forget", "version": 1})
            assert (stale.status_code, stale.json()["code"]) == (409, "version_changed")
        assert sorted(await rows(client, "SELECT content, status FROM memory_records")) == [
            ("We use diaries, weekly", "confirmed"), ("We use interviews", "superseded"), ("We use surveys", "confirmed")]
        assert await rows(client, "SELECT (SELECT count(*) FROM tombstones),"
                                  " (SELECT count(*) FROM audit_log WHERE event = 'deletion')") == [(0, 0)]
        current = (await rows(client, "SELECT version FROM memory_records WHERE id = ?", edited))[0][0]
        assert (await client.post("/api/memory/review", json={"id": edited, "action": "forget", "version": current})
                ).status_code == 409  # confirmed now: Forget it from the memory views, not Things to confirm


async def test_forgetting_an_out_of_date_proposal_never_takes_the_record_another_replaced(tmp_path):
    # fix batch 5, internal review: a proposal replaced nothing, so Forget of it takes no earlier version
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        target = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "We use interviews"})).json()["id"]

        def proposed(content):
            def write(conn):
                record = memory.write(conn, project_id=project, scope="project", kind="decision", content=content,
                                      status="proposed", sources=[("project", project)])
                conn.execute("UPDATE memory_records SET supersedes_id = ? WHERE id = ?", (target, record))
                return record
            return asyncio.to_thread(client.state["db"].write, write)
        first, second = await proposed("We use surveys"), await proposed("We use diaries")
        assert (await client.post("/api/memory/review", json={"id": first, "action": "keep", "version": 1})).status_code == 200
        forgot = await client.post("/api/memory/review", json={"id": second, "action": "forget", "version": 1})
        assert forgot.json() == {"ok": True}
        assert sorted(await rows(client, "SELECT content, status FROM memory_records")) == [
            ("We use interviews", "superseded"), ("We use surveys", "confirmed")]


# S1-21a follow-up MB11 (gpt-6-astra recheck 7): memory edited or superseded before dispatch ends the run revoked


async def test_recalled_memory_edited_mid_turn_ends_the_turn_revoked_with_continue(tmp_path):
    from cited import cited, with_papers
    from test_search import WAGES
    held = {}

    async def edit_then_list(body):
        changed = await held["client"].patch(f"/api/memory/{held['record']}", json={"version": 1, "content": "Changed"})
        assert changed.status_code == 200
        return steps_reply(provider, [call("list_materials")])
    provider = Scripted(edit_then_list, "Done.")
    async with cited(tmp_path, provider) as client:
        project, _ = await with_papers(client, WAGES)
        record = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "SECRET decision"})).json()["id"]
        held.update(client=client, record=record)
        stream = await send(client, await conversation_in(client, project), "What did we decide last time?")
        assert "SECRET" in json.dumps(provider.agent_steps[0]) and len(provider.agent_steps) == 1
        assert (stream[-1]["status"], stream[-1]["cancel_reason"]) == ("cancelled", "revoked")


@pytest.mark.parametrize("by", ["extraction", "keep"])
async def test_an_extractions_own_replacement_of_recalled_memory_leaves_the_turn_running_and_a_keep_ends_it(tmp_path, by):
    # M2 audit area 4, item 5 (Fable F3, probe D): a turn's extraction replacing a record the next turn holds no longer
    # revokes that turn (it keeps the version it read); the researcher's own Keep of a proposal replacing it still does
    from cited import cited, with_papers
    from backend.db import new_id
    from test_search import WAGES
    held = {}

    async def replace_then_list(body):
        def replace(conn):
            extraction = new_id()
            conn.execute("INSERT INTO runs (id, project_id, kind, workflow, inputs, status) VALUES (?, ?, 'background',"
                         " 'memory', '{}', 'succeeded')", (extraction, held["project"]))
            if by == "extraction":
                return memory.write(conn, project_id=held["project"], scope="project", kind="decision",
                                    content="We decided on 35 interviews", status="confirmed", run_id=extraction,
                                    sources=[("run", extraction)], replaces=held["record"],
                                    structured={"extracted": True})  # as apply_extraction marks its writes
            proposal = memory.write(conn, project_id=held["project"], scope="project", kind="decision",
                                    content="We decided on 35 interviews", status="proposed", run_id=extraction,
                                    sources=[("run", extraction)], structured={"extracted": True})
            conn.execute("UPDATE memory_records SET supersedes_id = ? WHERE id = ?", (held["record"], proposal))
            return memory.keep(conn, proposal, None)
        await asyncio.to_thread(held["client"].state["db"].write, replace)
        return steps_reply(provider, [call("list_materials")])
    provider = Scripted(replace_then_list, "Done.")
    async with cited(tmp_path, provider) as client:
        project, _ = await with_papers(client, WAGES)
        record = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "We decided on 30 interviews"})).json()["id"]
        held.update(client=client, record=record, project=project)
        stream = await send(client, await conversation_in(client, project), "What did we decide last time?")
        assert "30 interviews" in json.dumps(provider.agent_steps[0])
        if by == "extraction":
            assert stream[-1]["status"] == "succeeded" and len(provider.agent_steps) == 2
        else:
            assert (stream[-1]["status"], stream[-1]["cancel_reason"]) == ("cancelled", "revoked")


async def test_an_extraction_whose_shown_proposal_was_edited_ends_revoked(tmp_path, monkeypatch):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use interviews", status="proposed",
            sources=[("project", project)]))
        dispatch = runs.Harness._call

        async def edited_meanwhile(self, *args, **kwargs):  # after its request (and the versions it holds) was built
            if sys._getframe(1).f_code.co_name == "_extraction_call":
                edited = await client.patch(f"/api/memory/{proposal}", json={"version": 1, "content": "We use surveys"})
                assert edited.status_code == 200
            return await dispatch(self, *args, **kwargs)
        monkeypatch.setattr(runs.Harness, "_call", edited_meanwhile)
        await send(client, await conversation_in(client, project), "We sample thirty nurses")
        await background_idle(client)
        assert provider.extractions == []
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE workflow = 'memory'") == [
            ("cancelled", "revoked")]


async def test_forget_in_the_memory_views_acts_on_the_version_shown(tmp_path):
    # S1-21a follow-up MB10: a record edited in another window is not forgotten from a stale view
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        record = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "We use interviews"})).json()["id"]
        assert (await client.patch(f"/api/memory/{record}", json={"version": 1, "content": "We use surveys"})).status_code == 200
        stale = await client.delete(f"/api/memory/{record}", params={"version": 1})
        assert (stale.status_code, stale.json()["code"]) == (409, "version_changed")
        assert sorted(await rows(client, "SELECT content, status FROM memory_records")) == [
            ("We use interviews", "superseded"), ("We use surveys", "confirmed")]
        [(current, version)] = await rows(client, "SELECT id, version FROM memory_records WHERE status = 'confirmed'")
        assert (await client.delete(f"/api/memory/{current}", params={"version": version})).json() == {"ok": True}


# PR 51 review 1


async def test_forget_without_the_version_shown_is_refused(tmp_path):
    # P2 4: an unversioned Forget cannot say which version the researcher saw
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        record = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "We use interviews"})).json()["id"]
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use surveys", status="proposed",
            sources=[("project", project)]))
        assert (await client.delete(f"/api/memory/{record}")).status_code == 400
        for action in ("forget", "keep"):
            refused = await client.post("/api/memory/review", json={"id": proposal, "action": action})
            assert refused.status_code == 400, action
        assert await rows(client, "SELECT count(*) FROM memory_records WHERE type = 'decision'") == [(2,)]


async def test_a_progress_record_counted_up_takes_its_next_version(tmp_path):
    # P2 5: every change to a record's content raises its version, so an as-shown check sees it
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        await asyncio.to_thread(client.state["db"].write, lambda conn: memory.materials_added(conn, project, ["m1"]))
        [(record, version)] = await rows(client, "SELECT id, version FROM memory_records WHERE type = 'progress'")
        await asyncio.to_thread(client.state["db"].write, lambda conn: memory.materials_added(conn, project, ["m2"]))
        assert await rows(client, "SELECT version FROM memory_records WHERE id = ?", record) == [(version + 1,)]
        stale = await client.delete(f"/api/memory/{record}", params={"version": version})
        assert (stale.status_code, stale.json()["code"]) == (409, "version_changed")


async def test_keeping_a_proposal_always_takes_its_next_version(tmp_path):
    # PR 51 fix batch 1, internal review: Keep changes the record in place, so its version rises past every one shown
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        target = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "We use interviews"})).json()["id"]

        def proposed(content, replaces=None):
            def write(conn):
                record = memory.write(conn, project_id=project, scope="project", kind="decision", content=content,
                                      status="proposed", sources=[("project", project)])
                if replaces:
                    conn.execute("UPDATE memory_records SET supersedes_id = ? WHERE id = ?", (replaces, record))
                return record
            return asyncio.to_thread(client.state["db"].write, write)
        alone, replacing = await proposed("We sample nurses"), await proposed("We use surveys", target)
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(  # at its second version, as an
            "UPDATE memory_records SET version = 2 WHERE id = ?", (replacing,)))  # edit leaves one; its target is at 1
        for record in (alone, replacing):
            [(shown,)] = await rows(client, "SELECT version FROM memory_records WHERE id = ?", record)
            kept = await client.post("/api/memory/review", json={"id": record, "action": "keep", "version": shown})
            assert kept.status_code == 200, kept.text
            assert kept.json()["version"] > shown, record


async def test_a_record_moved_since_it_was_shown_is_not_forgotten_from_the_old_view(tmp_path):
    # PR 51 recheck 2 (P1 1, swept): a move is a change to the record, so every as-shown action (here the views'
    # Forget, which carries no project) sees it
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        private = await project_of(client, "Private one", level="private")
        moving = await conversation_in(client, project)
        await send(client, moving, "Remember: we exclude studies before 2000")
        [(record, shown)] = await rows(client, "SELECT id, version FROM memory_records WHERE type != 'progress'")
        assert (await client.post(f"/api/conversations/{moving}/move", json={"project_id": private})).status_code == 200
        stale = await client.delete(f"/api/memory/{record}", params={"version": shown})
        assert (stale.status_code, stale.json()["code"]) == (409, "version_changed")
        assert await rows(client, "SELECT project_id FROM memory_records WHERE id = ?", record) == [(private,)]


# PR 51 fix batch 3 (Q11, recheck 3): a memory refusal's revoked ending is durable


async def test_a_revoked_extraction_stays_revoked_when_its_ending_failed_and_it_is_recovered(tmp_path, monkeypatch):
    # the reviewer's case: the proposal is edited before dispatch, and the cancellation's write fails once; the run is
    # then recovered (kick_background) and must end cancelled/revoked, as the record says, never failed
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use interviews", status="proposed",
            sources=[("project", project)]))
        dispatch, finish, failed = runs.Harness._call, runs.Harness._finish_background, []

        async def edited_meanwhile(self, *args, **kwargs):
            if sys._getframe(1).f_code.co_name == "_extraction_call":
                # the turn's end kick has run, passing over the held run, so only the kick below recovers it
                await wait_for(lambda: all(task.done() for task in client.state["harness"]._tasks))
                edited = await client.patch(f"/api/memory/{proposal}", json={"version": 1, "content": "We use surveys"})
                assert edited.status_code == 200
            return await dispatch(self, *args, **kwargs)

        def failing_once(self, conn, active, status, *args, **kwargs):
            if status == "cancelled" and not failed:
                failed.append(active.run_id)
                raise RuntimeError("the cancellation's write failed")
            return finish(self, conn, active, status, *args, **kwargs)
        monkeypatch.setattr(runs.Harness, "_call", edited_meanwhile)
        monkeypatch.setattr(runs.Harness, "_finish_background", failing_once)
        await send(client, await conversation_in(client, project), "We sample thirty nurses")
        await background_idle(client)
        assert failed and await rows(client, "SELECT status FROM runs WHERE workflow = 'memory'") == [("running",)]
        await client.state["harness"].kick_background()
        await background_idle(client)
        assert provider.extractions == []
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE workflow = 'memory'") == [
            ("cancelled", "revoked")]


async def test_a_revoked_turn_stays_revoked_when_its_ending_failed_and_it_is_recovered(tmp_path, monkeypatch):
    from cited import cited, with_papers
    from test_search import WAGES
    held, finish, failed = {}, runs.Harness._finish_turn, []

    async def edit_then_list(body):
        changed = await held["client"].patch(f"/api/memory/{held['record']}", json={"version": 1, "content": "Changed"})
        assert changed.status_code == 200
        return steps_reply(provider, [call("list_materials")])

    def failing_once(self, conn, run_id, status, cancel_reason, *args, **kwargs):
        if status == "cancelled" or kwargs.get("claim") is not None and kwargs["claim"].cancel_requested.is_set():
            if not failed:
                failed.append(run_id)
                raise RuntimeError("the cancellation's write failed")
        return finish(self, conn, run_id, status, cancel_reason, *args, **kwargs)
    provider = Scripted(edit_then_list, "Done.")
    async with cited(tmp_path, provider) as client:
        project, _ = await with_papers(client, WAGES)
        record = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "SECRET decision"})).json()["id"]
        held.update(client=client, record=record)
        monkeypatch.setattr(runs.Harness, "_finish_turn", failing_once)
        await send(client, await conversation_in(client, project), "What did we decide last time?")
        assert failed and len(provider.agent_steps) == 1
        await client.state["harness"].recover(kick=False)  # as the next start does
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", failed[0]) == [
            ("cancelled", "revoked")]


async def test_no_record_state_read_is_left_for_unsaved_drafts(tmp_path):
    # Q16 (PR 51 recheck 5; the simplification, for Harold): with no unsaved text kept outside the editor, nothing asks
    # whether a kept draft's record exists: the state read Q15 added is gone
    async with started(tmp_path / "data") as client:
        assert (await client.get("/api/memory/state", params={"ids": "x"})).status_code == 404


# PR 51 fix batch 4 (Q14, recheck 4): the revocation is durable from the refusal itself, before any await


async def test_a_refused_extraction_whose_receipt_was_never_recorded_is_never_sent_again(tmp_path, monkeypatch):
    # the reviewer's case: refused for memory, then the refusal's receipt is never recorded (here its write fails);
    # resumed, it must end cancelled/revoked with no request, never be sent again
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use interviews", status="proposed",
            sources=[("project", project)]))
        dispatch, write, failed, edited = runs.Harness._call, runs.Harness._write, [], []

        async def edited_meanwhile(self, *args, **kwargs):
            if sys._getframe(1).f_code.co_name == "_extraction_call" and not edited:
                response = await client.patch(f"/api/memory/{proposal}", json={"version": 1, "content": "We use surveys"})
                assert response.status_code == 200
                edited.append(True)
            return await dispatch(self, *args, **kwargs)

        async def receipt_failing_once(self, fn):  # the extraction's refused step, whose receipt is never recorded
            if edited and fn.__qualname__.endswith("_call.<locals>.record") and not failed:
                failed.append(True)
                raise RuntimeError("the receipt's write failed")
            return await write(self, fn)
        monkeypatch.setattr(runs.Harness, "_call", edited_meanwhile)
        monkeypatch.setattr(runs.Harness, "_write", receipt_failing_once)
        await send(client, await conversation_in(client, project), "We sample thirty nurses")
        await background_idle(client)
        await client.state["harness"].kick_background()
        await background_idle(client)
        assert failed and provider.extractions == []
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE workflow = 'memory'") == [
            ("cancelled", "revoked")]


async def test_a_refused_turn_whose_receipt_failed_ends_revoked_with_continue(tmp_path, monkeypatch):
    from cited import cited, with_papers
    from test_search import WAGES
    held, write, failed = {}, runs.Harness._write, []

    async def edit_then_list(body):
        changed = await held["client"].patch(f"/api/memory/{held['record']}", json={"version": 1, "content": "Changed"})
        assert changed.status_code == 200
        held["edited"] = True
        return steps_reply(provider, [call("list_materials")])

    async def receipt_failing_once(self, fn):  # the second step's: refused (its first step's reply was recorded)
        if held.get("edited") and fn.__qualname__.endswith("_call.<locals>.record") and not failed:
            held["receipts"] = held.get("receipts", 0) + 1
            if held["receipts"] == 2:
                failed.append(True)
                raise RuntimeError("the receipt's write failed")
        return await write(self, fn)
    provider = Scripted(edit_then_list, "Done.")
    async with cited(tmp_path, provider) as client:
        project, _ = await with_papers(client, WAGES)
        record = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                          "content": "SECRET decision"})).json()["id"]
        held.update(client=client, record=record)
        monkeypatch.setattr(runs.Harness, "_write", receipt_failing_once)
        stream = await send(client, await conversation_in(client, project), "What did we decide last time?")
        assert failed and len(provider.agent_steps) == 1
        assert (stream[-1]["status"], stream[-1].get("cancel_reason")) == ("cancelled", "revoked")


async def test_a_refused_extraction_stopped_by_a_shutdown_before_its_receipt_is_never_sent_again(tmp_path, monkeypatch):
    # Q14, the reviewer's first case (internal review P3 1): refused for memory, then a shutdown stops it before the
    # refusal's receipt is recorded; restarted (kick_background, as the next launch does) it ends revoked, with no call
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        harness = client.state["harness"]
        project = await project_of(client)
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=project, scope="project", kind="decision", content="We use interviews", status="proposed",
            sources=[("project", project)]))
        dispatch, write, stopped, edited = runs.Harness._call, runs.Harness._write, [], []

        async def edited_meanwhile(self, *args, **kwargs):
            if sys._getframe(1).f_code.co_name == "_extraction_call" and not edited:
                response = await client.patch(f"/api/memory/{proposal}", json={"version": 1, "content": "We use surveys"})
                assert response.status_code == 200
                edited.append(True)
            return await dispatch(self, *args, **kwargs)

        async def shut_down_before_the_receipt(self, fn):
            if edited and fn.__qualname__.endswith("_call.<locals>.record") and not stopped:
                [(run,)] = await rows(client, "SELECT id FROM runs WHERE workflow = 'memory'")
                stopped.append(run)
                self._request_cancel(self.registry.runs[run], "shutdown")  # as the app's shutdown does
                raise asyncio.CancelledError()
            return await write(self, fn)
        monkeypatch.setattr(runs.Harness, "_call", edited_meanwhile)
        monkeypatch.setattr(runs.Harness, "_write", shut_down_before_the_receipt)
        await send(client, await conversation_in(client, project), "We sample thirty nurses")
        await background_idle(client)
        assert stopped
        await harness.kick_background()
        await background_idle(client)
        assert provider.extractions == []
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE workflow = 'memory'") == [
            ("cancelled", "revoked")]


# M2 audit area 4, item 4 (Fable F2, probes F and G): personal memory is written only from a Normal, unlocked project,
# judged by the project the request is made from; a stricter project's card and views list no personal proposal.
@pytest.mark.parametrize("how", ["private", "local_only", "lock"])
async def test_personal_memory_is_never_edited_confirmed_or_kept_from_a_stricter_projects_views(tmp_path, how):
    async with started(tmp_path / "data") as client:
        normal = await project_of(client)
        strict = await project_of(client, "Strict")
        record = await personal(client, normal, "I prefer short answers")
        proposal = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=normal, scope="personal", kind="preference", content="I prefer tables", status="proposed",
            sources=[("project", normal)]))
        await tighten(client, strict, how)
        refused = [
            await client.patch(f"/api/memory/{record}", json={"project_id": strict, "version": 1,
                                                               "content": "I prefer tables of participant Alice's data"}),
            await client.post("/api/memory/review", json={"project_id": strict, "id": proposal, "action": "edit",
                                                           "version": 1, "content": "Reviewing manuscript 123"}),
            await client.post("/api/memory/review", json={"project_id": strict, "id": proposal, "action": "keep",
                                                           "version": 1})]
        assert [(r.status_code, r.json()["code"]) for r in refused] == [(400, "personal_from_strict")] * 3
        assert sorted(await rows(client, "SELECT content, status FROM memory_records")) == [
            ("I prefer short answers", "confirmed"), ("I prefer tables", "proposed")]
        assert (await client.get(f"/api/projects/{strict}/left-off")).json()["to_confirm"] == []
        assert (await client.get(f"/api/memory/review?project_id={strict}")).json()["proposals"] == []
        assert [r["id"] for r in (await client.get(f"/api/memory?project_id={strict}")).json()["personal"]] == [record]
        # from the Normal project they are listed and may be changed
        assert [p["id"] for p in (await client.get(f"/api/memory/review?project_id={normal}")).json()["proposals"]] == [
            proposal]
        kept = await client.post("/api/memory/review", json={"project_id": normal, "id": proposal, "action": "keep",
                                                              "version": 1})
        assert kept.status_code == 200, kept.text
        edited = await client.patch(f"/api/memory/{record}", json={"project_id": normal, "version": 1,
                                                                    "content": "I prefer brief answers"})
        assert edited.status_code == 200 and edited.json()["scope"] == "personal"


@pytest.mark.parametrize("by", ["extraction", "researcher"])
async def test_an_extractions_own_keep_of_a_shown_proposal_is_no_change_at_dispatch(tmp_path, by):
    # design review K's rider R3 (PR 62 batch 2), restated for design review N's Option 1 (batch 4): a sibling
    # extraction that held a proposal is refused at dispatch only for a change of the researcher's (here the views'
    # Keep, memory.edit), never for another extraction's confirmation (apply_extraction, its next version)
    from test_memory_replacement import _says_as, _turn_and_extraction
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        conversation = await conversation_in(client, project)

        def steps(conn):
            proposal = memory.write(conn, project_id=project, scope="project", kind="decision",
                                    content="We use interviews", status="proposed", sources=[("project", project)],
                                    structured={"extracted": True})
            held = {proposal: 1}  # the version the sibling's request held
            if by == "researcher":
                memory.edit(conn, proposal, 1)
            else:
                _, run = _turn_and_extraction(conn, project, conversation, "We use interviews")
                memory.apply_extraction(conn, run, [{**_says_as("We use interviews", "confirmed",
                                                                "we use interviews")[0], "type": "decision"}])
                # the confirmation happened, as the proposal's next version (the internal review of batch 4)
                assert conn.execute("SELECT status, version FROM memory_records WHERE id = ?",
                                    (proposal,)).fetchone() == ("superseded", 1)
            return memory.allowed(conn, project, [proposal], held)
        assert await asyncio.to_thread(client.state["db"].write, steps) is (by == "extraction")


async def test_any_change_in_place_of_a_held_version_refuses_whoever_wrote_it(tmp_path):
    # design review N, Option 1: allowed reads no "who" for a held version (R3's exception is gone); a version changed
    # in place, even of a record marked an extraction's and unstamped, is refused (pins the exception's removal)
    async with started(tmp_path / "data") as client:
        project = await project_of(client)

        def steps(conn):
            record = memory.write(conn, project_id=project, scope="project", kind="decision",
                                  content="We use interviews", status="proposed", sources=[("project", project)],
                                  structured={"extracted": True})
            conn.execute("UPDATE memory_records SET status = 'confirmed', version = 2 WHERE id = ?", (record,))
            return memory.allowed(conn, project, [record], {record: 1})
        assert await asyncio.to_thread(client.state["db"].write, steps) is False


# PR 62 batch 4 (round 4, astra pass 2; design review N, Option 1): an extraction never changes a record in place, so
# its confirmation of a proposal the researcher once edited is no change at dispatch for a sibling extraction that held
# it; any change in place of a held version is the researcher's, and refused.
def _round_4(conn, project, conversation):
    """Round 4's history up to B's Forget: a proposal naming A, A edited into B, the proposal edited (out of date,
    stamped). Returns (the proposal's id, B's id)."""
    from test_memory_replacement import _turn_and_extraction
    first = memory.write(conn, project_id=project, scope="project", kind="project_state",
                         content="The sample is 30 interviews", status="confirmed", sources=[("project", project)])
    _, run = _turn_and_extraction(conn, project, conversation, "Maybe the sample could be 40 interviews")
    memory.apply_extraction(conn, run, [{"type": "project_state", "content": "The sample may be 40 interviews",
                                         "status": "proposed", "span": "", "replaces": first}])
    [(proposal,)] = conn.execute("SELECT id FROM memory_records WHERE status = 'proposed'").fetchall()
    second = memory.edit(conn, first, 1, content="The sample is 35 interviews")
    assert memory.edit(conn, proposal, 1, content="The sample is 40 interviews") is None  # out of date: stays proposed
    return proposal, second


async def _history(client, project, conversation):
    db, store = client.state["db"], client.state["content"]
    proposal, second = await asyncio.to_thread(db.write, lambda conn: _round_4(conn, project, conversation))
    from backend.db import deletion
    await asyncio.to_thread(deletion.delete, db, store, "memory", second)  # B, and A with it
    assert await rows(client, "SELECT status, version, supersedes_id FROM memory_records WHERE id = ?", proposal) == [
        ("proposed", 2, None)]
    return proposal


def _hold(conn, run):
    """An extraction's request assembled now: its records and their versions registered as _extraction_call does."""
    found = memory.extraction_input(conn, run)
    related = found[3]
    conn.execute("UPDATE runs SET inputs = json_set(coalesce(inputs, '{}'), '$.memory_ids', json(?),"
                 " '$.memory_versions', json(?)) WHERE id = ?",
                 (json.dumps([r[0] for r in related]), json.dumps({r[0]: r[4] for r in related}), run))
    return {r[0]: r[4] for r in related}


async def test_an_extractions_confirmation_of_a_proposal_once_edited_leaves_a_sibling_holding_it_allowed(tmp_path):
    from test_memory_replacement import _turn_and_extraction
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        conversation = await conversation_in(client, project)
        proposal = await _history(client, project, conversation)

        def steps(conn):
            _, early = _turn_and_extraction(conn, project, conversation, "The sample is 40 interviews")
            _, late = _turn_and_extraction(conn, project, conversation, "Let us plan the coding")
            held = _hold(conn, late)
            assert held[proposal] == 2
            memory.apply_extraction(conn, early, [{"type": "project_state", "content": "The sample is 40 interviews",
                                                   "status": "confirmed", "span": "the sample is 40 interviews",
                                                   "replaces": ""}])
            told = []
            return late, runs.may_dispatch(conn, late, revoke=lambda: told.append(1)), told
        late, dispatched, told = await asyncio.to_thread(client.state["db"].write, steps)
        assert (dispatched, told) == (True, [])
        assert await rows(client, "SELECT cancel_reason FROM runs WHERE id = ?", late) == [(None,)]
        assert sorted(await rows(client, "SELECT status, version, content FROM memory_records"
                                         " WHERE id = ? OR supersedes_id = ?", proposal, proposal)) == [
            ("confirmed", 3, "The sample is 40 interviews"), ("superseded", 2, "The sample is 40 interviews")]


async def test_a_real_extraction_holding_a_proposal_another_extraction_confirms_is_sent_and_extracted(
        tmp_path, monkeypatch):
    # the same ordering through a real extraction: the earlier extraction's confirmation lands between the later one's
    # assembly and its dispatch; the later turn then reads "Extracted"
    from test_memory_replacement import _turn_and_extraction
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        project = await project_of(client)
        conversation = await conversation_in(client, project)
        proposal = await _history(client, project, conversation)
        early = await asyncio.to_thread(client.state["db"].write, lambda conn: _turn_and_extraction(
            conn, project, conversation, "The sample is 40 interviews")[1])
        dispatch = runs.Harness._call

        async def confirmed_meanwhile(self, *args, **kwargs):  # after the later request was built
            if sys._getframe(1).f_code.co_name == "_extraction_call":
                await asyncio.to_thread(client.state["db"].write, lambda conn: (memory.apply_extraction(
                    conn, early, [{"type": "project_state", "content": "The sample is 40 interviews",
                                   "status": "confirmed", "span": "the sample is 40 interviews", "replaces": ""}]),
                    conn.execute("UPDATE runs SET status = 'succeeded' WHERE id = ?", (early,))))
            return await dispatch(self, *args, **kwargs)
        monkeypatch.setattr(runs.Harness, "_call", confirmed_meanwhile)
        extracted(provider)
        stream = await send(client, conversation, "Let us plan the coding")
        await background_idle(client)
        assert len(provider.extractions) == 1
        assert await rows(client, "SELECT status, cancel_reason FROM runs WHERE workflow = 'memory'"
                                  " AND source_turn_id = ?", stream[0]["run_id"]) == [("succeeded", None)]
        [turn] = [t for t in (await client.get(f"/api/conversations/{conversation}")).json()["turns"]
                  if t["run_id"] == stream[0]["run_id"]]
        assert turn["memory_status"] == "indexed"
        catalog = json.loads((Path(__file__).resolve().parents[1] / "frontend/src/i18n/en.json").read_text())
        assert catalog["trace.memoryStatus.indexed"] == "Extracted"
        assert await rows(client, "SELECT status FROM memory_records WHERE id = ?", proposal) == [("superseded",)]


@pytest.mark.parametrize("change", ["edit", "views keep", "save", "held before the researcher's edit"])
async def test_a_researchers_change_after_an_extraction_held_a_proposal_still_refuses_it(tmp_path, change):
    # design review N's controls: every change of the researcher's after the hold refuses the holder, the last
    # one also when an extraction's confirmation follows it (it fails the tempting repair "the extraction's Keep
    # clears the stamp")
    from backend.db import deletion
    from test_memory_replacement import _turn_and_extraction
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        conversation = await conversation_in(client, project)
        db, store = client.state["db"], client.state["content"]
        if change != "held before the researcher's edit":
            def steps(conn):
                proposal = memory.write(conn, project_id=project, scope="project", kind="decision",
                                        content="We use interviews", status="proposed", sources=[("project", project)],
                                        structured={"extracted": True})
                held = {proposal: 1}
                if change == "edit":
                    memory.edit(conn, proposal, 1, content="We use interviews and a survey")
                elif change == "views keep":
                    memory.edit(conn, proposal, 1)
                else:
                    assert memory.save_command(conn, project_id=project, run_id=None, action="save",
                                               text="We use interviews")[0] == "saved"
                return memory.allowed(conn, project, [proposal], held)
            assert await asyncio.to_thread(db.write, steps) is False
            return

        def before(conn):
            first = memory.write(conn, project_id=project, scope="project", kind="project_state",
                                 content="The sample is 30 interviews", status="confirmed",
                                 sources=[("project", project)])
            _, run = _turn_and_extraction(conn, project, conversation, "Maybe the sample could be 40 interviews")
            memory.apply_extraction(conn, run, [{"type": "project_state", "content": "The sample may be 40 interviews",
                                                 "status": "proposed", "span": "", "replaces": first}])
            [(proposal,)] = conn.execute("SELECT id FROM memory_records WHERE status = 'proposed'").fetchall()
            held = {proposal: 1}  # held before the researcher's edit
            second = memory.edit(conn, first, 1, content="The sample is 35 interviews")
            assert memory.edit(conn, proposal, 1, content="The sample is 40 interviews") is None
            return proposal, second, held
        proposal, second, held = await asyncio.to_thread(db.write, before)
        await asyncio.to_thread(deletion.delete, db, store, "memory", second)

        def confirmed(conn):
            _, early = _turn_and_extraction(conn, project, conversation, "The sample is 40 interviews")
            memory.apply_extraction(conn, early, [{"type": "project_state", "content": "The sample is 40 interviews",
                                                   "status": "confirmed", "span": "the sample is 40 interviews",
                                                   "replaces": ""}])
            return memory.allowed(conn, project, [proposal], held)
        assert await asyncio.to_thread(db.write, confirmed) is False

