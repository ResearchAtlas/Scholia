"""A Stop and the provider's model list: a run stopped while its read of a cold catalog waits sends no catalog
request after the Stop is answered (backend/openrouter_client.py, models; the run reads it through
Harness.catalog)."""

import asyncio
import threading

import pytest

from backend import openrouter_client
from backend.outbound_gate import OutboundGate
from scholia_app import MockProvider, background_idle, send, started
from test_detached_tail import seed_title_run

pytestmark = pytest.mark.asyncio


@pytest.mark.xfail(strict=True, reason="the catalog refresh a stopped title run started is sent after the Stop")
async def test_a_title_run_stopped_while_its_cold_catalog_request_awaits_the_gate_never_sends_it(tmp_path, monkeypatch):
    provider = MockProvider()
    async with started(tmp_path / "data", provider) as client:
        named = {"title": "Named first, so no title run is queued"}
        conversation_id = (await client.post("/api/conversations", json=named)).json()["id"]
        await send(client, conversation_id)
        await background_idle(client)
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE conversations SET title = NULL, title_source = NULL"))
        run_id = await seed_title_run(client, conversation_id, attempts=0)  # left for a launch to start
        openrouter_client.clear_cache()  # as at a launch: the catalog is held in memory only

        real = OutboundGate._check
        deciding, decide, decided = threading.Event(), threading.Event(), threading.Event()

        def held(gate, request, scope, hop=None):  # the catalog's first request waits for its decision
            if not request.url.path.endswith("/models") or decide.is_set():
                return real(gate, request, scope, hop)
            deciding.set()
            assert decide.wait(10)
            try:
                return real(gate, request, scope, hop)
            finally:
                decided.set()

        monkeypatch.setattr(OutboundGate, "_check", held)
        await client.state["harness"].kick_background()  # the title run starts and reads the cold catalog
        assert await asyncio.to_thread(deciding.wait, 10)
        before = len(provider.requests)
        assert (await client.post(f"/api/runs/{run_id}/cancel")).json()["status"] == "cancelled"
        decide.set()
        assert await asyncio.to_thread(decided.wait, 10)
        # The refresh has ended: no run's task holds it, so background_idle does not wait for it.
        await asyncio.wait({state["task"] for state in openrouter_client._caches.values()}, timeout=10)

        sent = [(method, path, headers.get("authorization"))
                for (method, path, _), headers in zip(provider.requests[before:], provider.headers[before:])]
        assert sent == []
        assert await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT status, cancel_reason FROM runs WHERE id = ?", (run_id,)).fetchall()) == [
            ("cancelled", "researcher")]
        # The model list read next lists the provider's models.
        assert (await client.get("/api/providers/openrouter/models")).json()["models"]
