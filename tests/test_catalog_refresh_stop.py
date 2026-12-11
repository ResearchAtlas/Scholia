"""A Stop and the provider's model list: a background run stopped while it reads a cold catalog has nothing of that
read left running when the Stop is answered, and nothing of it reaches the provider after
(backend/openrouter_client.py, models; the run reads it through Harness.catalog)."""

import asyncio
import threading

import pytest

from backend import openrouter_client
from backend.db import new_id
from backend.outbound_gate import OutboundGate
from scholia_app import MockProvider, background_idle, send, started
from test_detached_tail import seed_title_run

pytestmark = pytest.mark.asyncio


class HeldProvider(MockProvider):
    """A MockProvider that notes each request as it arrives, and, once `held` is set, keeps back the answer to the
    first whose path ends with it until `go` is set."""

    def __init__(self):
        super().__init__()
        self.held, self.arrivals, self.arrived, self.go = None, [], asyncio.Event(), asyncio.Event()

    async def __call__(self, request):
        self.arrivals.append((request.method, request.url.path, request.headers.get("authorization")))
        if self.held and request.url.path.endswith(self.held) and not self.arrived.is_set():
            self.arrived.set()
            await self.go.wait()
        return await super().__call__(request)


def hold_the_decision(monkeypatch, suffix):
    """Keep back the gate's decision of the first request whose path ends with suffix: (deciding, decide, decided)."""
    deciding, decide, decided = threading.Event(), threading.Event(), threading.Event()
    real = OutboundGate._check

    def held(gate, request, scope, hop=None):
        if not request.url.path.endswith(suffix) or deciding.is_set():
            return real(gate, request, scope, hop)
        deciding.set()
        assert decide.wait(10)
        try:
            return real(gate, request, scope, hop)
        finally:
            decided.set()

    monkeypatch.setattr(OutboundGate, "_check", held)
    return deciding, decide, decided


async def left_for_a_launch(client, kind):
    """A title run or a memory extraction recorded running with no attempt yet, for the conversation's one turn."""
    named = {"title": "Named first, so no title run is queued"}
    conversation_id = (await client.post("/api/conversations", json=named)).json()["id"]
    await send(client, conversation_id)
    await background_idle(client)
    if kind == "title":
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE conversations SET title = NULL, title_source = NULL"))
        return await seed_title_run(client, conversation_id, attempts=0)
    run_id = new_id()

    def queue(conn):  # as the turn's own extraction was queued
        project, turn, inputs = conn.execute(
            "SELECT project_id, source_turn_id, inputs FROM runs WHERE workflow = 'memory'").fetchone()
        conn.execute("INSERT INTO runs (id, project_id, kind, workflow, source_turn_id, inputs)"
                     " VALUES (?, ?, 'background', 'memory', ?, ?)", (run_id, project, turn, inputs))

    await asyncio.to_thread(client.state["db"].write, queue)
    return run_id


@pytest.mark.parametrize("kind", ["title", "memory"])
@pytest.mark.parametrize("position", ["gate", "decision:/models", "decision:/endpoints/zdr", "provider:/models",
                                      "provider:/endpoints/zdr"])
async def test_a_run_stopped_while_it_reads_a_cold_catalog_leaves_nothing_of_the_read_after_the_answer(
        tmp_path, monkeypatch, kind, position):
    where, _, path = position.partition(":")
    provider = HeldProvider()
    async with started(tmp_path / "data", provider) as client:
        run_id = await left_for_a_launch(client, kind)
        openrouter_client.clear_cache()  # as at a launch: the catalog is held in memory only
        gate, harness = client.state["gate"], client.state["harness"]
        if where == "provider":
            provider.held = path
        elif where == "gate":  # a revocation of every project under way: the first request waits before any decision
            revoked = asyncio.Event()
            revoking = asyncio.create_task(gate.ordered(None, revoked.wait()))
        elif where == "decision":
            deciding, decide, decided = hold_the_decision(monkeypatch, path)

        try:
            await harness.kick_background()  # the run starts, as at a launch, and reads the cold catalog
            async with asyncio.timeout(10):
                if where == "gate":
                    while not gate._waiters:
                        await asyncio.sleep(0.01)
                elif where == "decision":
                    assert await asyncio.to_thread(deciding.wait, 10)
                else:
                    await provider.arrived.wait()
            assert (await client.post(f"/api/runs/{run_id}/cancel")).json()["status"] == "cancelled"
            answered = len(provider.arrivals)
            pending = {state["task"] for state in openrouter_client._caches.values()
                       if state["task"] is not None and not state["task"].done()}
        finally:  # released also when an assertion above fails, so nothing is left waiting
            if where == "gate":
                revoked.set()
                await revoking
            elif where == "decision":
                decide.set()
            else:
                provider.go.set()
        if where == "decision":
            assert await asyncio.to_thread(decided.wait, 10)
        if pending:  # a refresh still running at the answer is given its chance to send, to be seen below
            await asyncio.wait(pending, timeout=10)
        await background_idle(client)
        assert provider.arrivals[answered:] == []
        assert not pending  # every refresh had ended when the Stop was answered
        assert await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT status, cancel_reason FROM runs WHERE id = ?", (run_id,)).fetchall()) == [
            ("cancelled", "researcher")]
        # The model list read next reads the catalog at once: a refresh given up holds no cooldown.
        listed = (await client.get("/api/providers/openrouter/models")).json()
        assert listed["models"] and listed["status"]["error"] is None
