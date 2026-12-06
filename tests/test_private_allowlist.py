"""The Private allowlist and what Private projects may send (slice-1 spec sections 6.4, 10 and 14).

Every Private request to OpenRouter carries provider.zdr = true and no plugins or server
tools; a model is offered only when OpenRouter lists a zero-retention endpoint for it and an
allowlist entry covers it; a non-OpenRouter cloud route is refused; a declared local server
is used without OpenRouter's flags or key confirmation. A step that cannot carry the
controls is refused before any request is sent, and before anything is written.
"""

import asyncio
import json

import pytest

from backend import governance, openrouter_client
from scholia_app import (KEY, MockProvider, answer_runs_wait_for_the_close, background_idle, confirm_key, declare, send,
                         started)

pytestmark = pytest.mark.asyncio

ZDR_MODEL = "example/zdr-model"
PLAIN_MODEL = "example/kept-model"  # OpenRouter lists it, with no zero-retention endpoint
SMALL_MODEL = "example/small-model"  # its only zero-retention endpoint has an 8,192-token window
LOCAL = "http://127.0.0.1:11434/v1"


@pytest.fixture(autouse=True)
def fresh_catalog():
    openrouter_client.clear_cache()
    yield
    openrouter_client.clear_cache()


def provider_for_private():
    return MockProvider(catalog=[ZDR_MODEL, PLAIN_MODEL], zero_retention=[ZDR_MODEL])


async def rows(client, sql, *args):
    return await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(sql, args).fetchall())


async def save(client, updates):
    current = (await client.get("/api/settings")).json()
    response = await client.put("/api/settings", json={"hash": current["hash"], "updates": updates})
    assert response.status_code == 200, response.text


async def private_conversation(client, *, confirm=True, offer="all"):
    await save(client, {"providers.openrouter.models": offer})
    project = (await client.post("/api/projects", json={"name": "Interviews", "sensitivity": "private"})).json()["id"]
    if confirm:
        response = await confirm_key(client)
        assert response.status_code == 200, response.text
    conversation = (await client.post("/api/conversations", json={"project_id": project})).json()["id"]
    return project, conversation


async def test_every_private_request_to_openrouter_carries_zdr_and_no_plugins_or_server_tools(tmp_path):
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        _, conversation = await private_conversation(client)
        stream = await send(client, conversation, model=ZDR_MODEL, effort="high")
        assert stream[-1]["status"] == "succeeded"
        await background_idle(client)  # the title run and the memory extraction go the same way (S1-21a)
        assert len(provider.chats) == 3 and len(provider.extractions) == 1
        for body, headers in zip(provider.chats, provider.chat_headers):
            assert body["provider"] == {"zdr": True, "only": ["example"], "require_parameters": True}
            assert headers.get_list("x-openrouter-cache") == ["false"]  # response caching off
            assert not {"plugins", "reasoning", "web_search_options"} & body.keys()
            # client function tools only (section 6.4; S1-19c's agent loop), never a server-side tool
            assert all(tool["type"] == "function" for tool in body.get("tools", ()))
        decisions = await rows(client, "SELECT data ->> 'decision', data ->> 'sensitivity' FROM audit_log"
                                       " WHERE event = 'outbound' AND data ->> 'kind' = 'model_provider'"
                                       " AND project_id IS NOT (SELECT id FROM projects WHERE kind = 'general')")
        assert decisions == [("allow", "private")] * 3


async def test_a_private_turn_records_no_effort_and_the_picker_offers_no_effort_steps(tmp_path, monkeypatch):
    # M2 audit area 3, item 5 (section 6.2): a step records the effort it was sent with, and a Private request is sent
    # with none, so its route and steps record none and the picker offers no effort step there.
    from backend import reasoning_capability
    monkeypatch.setattr(reasoning_capability, "get_capability",
                        lambda records, model, row=None: {"control_surface": "levels", "levels": ["low", "high"]})
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        project, conversation = await private_conversation(client)
        stream = await send(client, conversation, model=ZDR_MODEL, effort="high")
        assert stream[-1]["status"] == "succeeded" and "reasoning" not in provider.answers[0]
        recorded = await rows(client, "SELECT type, data ->> 'effort' FROM run_events WHERE run_id = ?"
                                      " AND type IN ('route', 'step_started') AND data ->> 'route' IS NOT NULL",
                              stream[0]["run_id"])
        assert recorded and all(effort is None for _, effort in recorded), recorded
        normal = (await client.post("/api/projects", json={"name": "Open"})).json()["id"]
        for where, steps in ((project, []), (normal, ["low", "high"])):
            listed = (await client.get(f"/api/providers/openrouter/models?project_id={where}")).json()["models"]
            assert {m["id"]: m["effort"]["steps"] for m in listed}[ZDR_MODEL] == steps
        await background_idle(client)


async def test_a_private_agent_turns_tool_calling_steps_carry_the_private_controls(tmp_path):
    # S1-19c (I10): every step of a Private agent turn, its tool chain included, is a Private request (a
    # server-side tool is refused by the gate: test_outbound_gate.py's unsupported_feature cases).
    provider = provider_for_private()
    tool_call = {"id": "c1", "type": "function", "function": {"name": "list_materials", "arguments": "{}"}}
    provider.replies.append((200, {"choices": [{"message": {"role": "assistant", "content": None,
                                                            "tool_calls": [tool_call]}}], "usage": {"cost": 0.001}}))
    async with started(tmp_path / "data", provider) as client:
        _, conversation = await private_conversation(client)
        stream = await send(client, conversation, model=ZDR_MODEL)
        assert stream[-1]["status"] == "succeeded"
        first, second = provider.answers[:2]
        assert second["messages"][-1]["role"] == "tool" and second["messages"][-2]["tool_calls"] == [tool_call]
        for body, headers in zip(provider.chats, provider.chat_headers):
            assert body["provider"]["zdr"] is True and headers.get_list("x-openrouter-cache") == ["false"]
            assert all(tool["type"] == "function" for tool in body.get("tools", ()))


async def test_a_private_request_reaches_no_endpoint_where_openrouter_compresses_by_default(tmp_path):
    # OpenRouter compresses by default on endpoints whose window is 8,192 tokens or less.
    small = {"model_id": SMALL_MODEL, "tag": "small", "context_length": 8192}
    provider = MockProvider(catalog=[ZDR_MODEL, SMALL_MODEL], zero_retention=[
        small, {"model_id": ZDR_MODEL, "tag": "large", "context_length": 32768},
        {**small, "model_id": ZDR_MODEL}])
    async with started(tmp_path / "data", provider) as client:
        project, conversation = await private_conversation(client)
        listing = (await client.get("/api/providers/openrouter/models", params={"project_id": project})).json()
        assert {m["id"]: (m["allowed"], m["refusal"]) for m in listing["models"]} == {
            ZDR_MODEL: (True, None), SMALL_MODEL: (False, "private_route_not_allowed")}
        assert (await send(client, conversation, model=ZDR_MODEL))[-1]["status"] == "succeeded"
        assert provider.answers[0]["provider"] == {"zdr": True, "only": ["large"], "ignore": ["small"], "require_parameters": True}
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "SECRET-INTERVIEW", "model": SMALL_MODEL})
        assert (refused.status_code, refused.json()["code"]) == (403, "private_route_not_allowed")
        assert all("SECRET-INTERVIEW" not in json.dumps(body) for body in provider.chats)


async def test_a_model_without_a_zero_retention_endpoint_is_neither_offered_nor_sent(tmp_path):
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        project, conversation = await private_conversation(client)
        listing = (await client.get("/api/providers/openrouter/models", params={"project_id": project})).json()
        assert {m["id"]: (m["allowed"], m["refusal"]) for m in listing["models"]} == {
            ZDR_MODEL: (True, None), PLAIN_MODEL: (False, "private_route_not_allowed")}
        assert "allowed" not in (await client.get("/api/providers/openrouter/models")).json()["models"][0]
        before = await rows(client, "SELECT count(*) FROM runs")
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "SECRET-INTERVIEW", "model": PLAIN_MODEL})
        assert (refused.status_code, refused.json()["code"]) == (403, "private_route_not_allowed")
        assert provider.chats == [] and await rows(client, "SELECT count(*) FROM runs") == before  # nothing written
        assert await rows(client, "SELECT count(*) FROM turns") == [(0,)]


async def test_auto_in_a_private_project_picks_only_a_model_it_allows(tmp_path):
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        _, conversation = await private_conversation(client, offer=[PLAIN_MODEL, ZDR_MODEL])
        assert (await send(client, conversation, model="auto"))[-1]["status"] == "succeeded"
        assert provider.answers[-1]["model"] == ZDR_MODEL
        await background_idle(client)  # the answer's detached runs call the provider until they end
        await save(client, {"providers.openrouter.models": [PLAIN_MODEL]})
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "hi", "model": "auto"})
        assert (refused.status_code, refused.json()["code"]) == (403, "private_route_not_allowed")
        await background_idle(client)


async def test_a_private_step_reads_the_catalog_it_needs_before_it_is_admitted(tmp_path):
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        _, conversation = await private_conversation(client)
        openrouter_client.clear_cache()  # as at a launch, before the picker read anything
        assert (await send(client, conversation, model=ZDR_MODEL))[-1]["status"] == "succeeded"
        await background_idle(client)


async def test_a_non_openrouter_cloud_route_is_refused_for_private(tmp_path):
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        await save(client, {"providers.cloud.kind": "openai-compatible",
                            "providers.cloud.base_url": "https://api.other-provider.example/v1",
                            "providers.cloud.models": "all"})
        assert (await client.put("/api/keys/cloud", json={"key": "sk-cloud"})).status_code == 200
        _, conversation = await private_conversation(client)
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "hi", "model": "some-model", "provider": "cloud"})
        assert (refused.status_code, refused.json()["code"]) == (403, "route_not_allowed")
        assert provider.chats == []


async def test_a_declared_local_server_takes_private_requests_without_openrouters_flags_or_key(tmp_path):
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        await save(client, {"providers.local.kind": "openai-compatible", "providers.local.base_url": LOCAL,
                            "providers.local.models": "all"})
        assert (await client.put("/api/keys/local", json={"key": "local"})).status_code == 200
        _, conversation = await private_conversation(client, confirm=False)  # no OpenRouter confirmation
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "hi", "model": "llama", "provider": "local"})
        assert (refused.status_code, refused.json()["code"]) == (403, "not_declared")  # loopback is only transport
        assert (await declare(client, "local")).status_code == 200
        stream = await send(client, conversation, model="llama", provider="local")
        assert stream[-1]["status"] == "succeeded"
        assert "provider" not in provider.answers[-1]
        await background_idle(client)


async def test_a_local_only_project_with_a_declared_server_uses_it_by_default(tmp_path):
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        await save(client, {"providers.local.kind": "openai-compatible", "providers.local.base_url": LOCAL,
                            "providers.local.models": ["llama"]})
        assert (await client.put("/api/keys/local", json={"key": "local"})).status_code == 200
        await declare(client, "local")
        project = (await client.post("/api/projects", json={"name": "Offline", "sensitivity": "local_only"})).json()["id"]
        conversation = (await client.post("/api/conversations", json={"project_id": project})).json()["id"]
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "hi", "model": "x", "provider": "openrouter"})
        assert (refused.status_code, refused.json()["code"]) == (403, "route_not_allowed")
        assert (await send(client, conversation, model="auto"))[-1]["status"] == "succeeded"  # OpenRouter is passed over
        assert provider.answers[-1]["model"] == "llama"
        await background_idle(client)


async def test_the_shipped_list_is_dated_and_openrouter_only():
    shipped = governance.shipped()
    assert shipped["checked_on"] and shipped["entries"]
    for entry in shipped["entries"]:
        assert entry["route_key"].startswith("openrouter:")
        assert entry["required_flags"]["provider"]["zdr"] is True
        assert entry["allowed_features"] == [] and entry["terms_url"].startswith("https://openrouter.ai/")
        assert entry["checked_on"].startswith(shipped["checked_on"])


async def test_allowlist_edits_take_effect_at_once_and_are_audited(tmp_path):
    provider = MockProvider(catalog=[ZDR_MODEL, "example/other"], zero_retention=[ZDR_MODEL, "example/other"])
    async with started(tmp_path / "data", provider) as client:
        project, conversation = await private_conversation(client)
        listed = (await client.get("/api/private-routes")).json()
        assert [(r["route_key"], r["source"], r["enabled"], r["stale"]) for r in listed["routes"]] == [
            ("openrouter:*", "shipped", True, False)]

        # A researcher's exact entry, turned off, excludes its model; the rest stay allowed.
        changed = await client.put(f"/api/private-routes/openrouter:{ZDR_MODEL}", json={"enabled": False})
        assert [(r["route_key"], r["source"], r["enabled"]) for r in changed.json()["routes"]] == [
            ("openrouter:*", "shipped", True), (f"openrouter:{ZDR_MODEL}", "researcher", False)]
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "hi", "model": ZDR_MODEL})
        assert refused.json()["code"] == "private_route_not_allowed"
        assert (await send(client, conversation, model="example/other"))[-1]["status"] == "succeeded"

        # The shipped entry turned off: nothing is allowed but an enabled exact entry.
        await client.put("/api/private-routes/openrouter:*", json={"enabled": False})
        await client.put(f"/api/private-routes/openrouter:{ZDR_MODEL}", json={"enabled": True})
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "hi", "model": "example/other"})
        assert refused.json()["code"] == "private_route_not_allowed"
        assert (await send(client, conversation, model=ZDR_MODEL))[-1]["status"] == "succeeded"
        # A row for a shipped entry keeps the file's flags, whatever it holds.
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE private_routes SET required_flags = '{}' WHERE route_key = 'openrouter:*'"))
        entry = next(r for r in (await client.get("/api/private-routes")).json()["routes"] if r["route_key"] == "openrouter:*")
        assert entry["required_flags"] == {"provider": {"zdr": True}}

        audit = await rows(client, "SELECT data FROM audit_log WHERE event = 'private_route_changed' ORDER BY seq")
        assert [json.loads(d)["route"] for (d,) in audit] == [
            f"openrouter:{ZDR_MODEL}", "openrouter:*", f"openrouter:{ZDR_MODEL}"]
        await background_idle(client)


async def test_only_openrouter_routes_can_be_added_and_an_unknown_one_is_not_rechecked(tmp_path):
    async with started(tmp_path / "data") as client:
        for key in ("cloud:model", "openrouter:", "openrouter: padded", "model", "openrouter:SECRET note",
                    "openrouter:模型", "openrouter:" + "x" * 201):
            response = await client.put(f"/api/private-routes/{key}", json={"enabled": True})
            assert (response.status_code, response.json()["code"]) == (400, "not_openrouter_route"), key
        response = await client.put("/api/private-routes/openrouter:x/unknown", json={"rechecked": True})
        assert response.status_code == 404
        assert await rows(client, "SELECT count(*) FROM private_routes") == [(0,)]


async def test_an_entry_checked_over_six_months_ago_is_flagged_until_it_is_checked_again(tmp_path):
    async with started(tmp_path / "data") as client:
        db = client.state["db"]
        shipped_on = governance.shipped()["entries"][0]["checked_on"]
        later = governance.months_later(shipped_on, 7)

        def entry(conn):
            [found] = governance.allowlist(conn, now=later)
            return found["stale"], found["checked_on"]

        assert await asyncio.to_thread(db.read, entry) == (True, shipped_on)
        response = await client.put("/api/private-routes/openrouter:*", json={"rechecked": True})
        assert response.status_code == 200
        [(checked,)] = await rows(client, "SELECT checked_on FROM list_checks WHERE list = 'private_routes'"
                                          " AND entry_id = 'openrouter:*'")
        assert checked >= shipped_on and response.json()["routes"][0]["checked_on"] == checked
        rechecked = governance.months_later(shipped_on, 3)  # as if the re-check had been then
        await asyncio.to_thread(db.write, lambda conn: conn.execute("UPDATE list_checks SET checked_on = ?", (rechecked,)))
        assert await asyncio.to_thread(db.read, entry) == (False, rechecked)


async def test_the_gate_reads_the_allowlist_and_the_catalog_itself(tmp_path):
    # The same rules hold where every request passes: a route the selector would not show is
    # refused at the gate, before it is sent, even if admission were wrong.
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        project, _ = await private_conversation(client)
        await client.get("/api/providers/openrouter/models")  # the catalog, as read
        inputs = client.state["gate"]._inputs()
        db = client.state["db"]
        found = await asyncio.to_thread(db.read, lambda conn: [inputs.private_route(conn, "openrouter", KEY, model)
                                                                for model in (ZDR_MODEL, PLAIN_MODEL)])
        assert (found[0]["route_key"], found[0]["required_flags"], found[1]) == (
            "openrouter:*", {"provider": {"zdr": True}}, None)
        assert project


async def attempt_terms(client):
    rows_ = await rows(client, "SELECT r.workflow, e.data FROM run_events e JOIN runs r ON r.id = e.run_id"
                               " WHERE e.type = 'model_attempt' AND r.workflow != 'memory'"  # its own test: above
                               " ORDER BY r.started_at, e.seq")
    return [(workflow, json.loads(data).get("retention")) for workflow, data in rows_]


def applied(entry):
    return {"route_key": entry["route_key"], "terms_url": entry["terms_url"], "checked_on": entry["checked_on"]}


async def test_each_attempt_records_the_retention_terms_the_gate_applied(tmp_path):
    # Ticket 18's provenance: each call's route and its retention terms, as the gate decided them.
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        await save(client, {"providers.local.kind": "openai-compatible", "providers.local.base_url": LOCAL,
                            "providers.local.models": "all"})
        await client.put("/api/keys/local", json={"key": "local"})
        await declare(client, "local")
        _, conversation = await private_conversation(client)
        await send(client, conversation, model=ZDR_MODEL)
        await send(client, conversation, model="llama", provider="local")
        normal = (await client.post("/api/conversations", json={"title": "Plain"})).json()["id"]
        await send(client, normal, model=ZDR_MODEL)
        await background_idle(client)
        shipped = applied(governance.shipped()["entries"][0])
        [(declared_at,)] = await rows(client, "SELECT declared_at FROM local_declarations")
        [(until,)] = await rows(client, "SELECT expires_at FROM key_attestations")
        private = {"level": "private", "zero_retention": True, "allowlist": [shipped], "key_confirmed_until": until}
        assert await attempt_terms(client) == [
            ("agent", private),
            ("title", private),
            ("agent", {"level": "private", "declared_origin": "http://127.0.0.1:11434", "declared_at": declared_at}),
            ("agent", {"level": "normal"}),
        ]


async def test_the_terms_recorded_are_those_applied_at_dispatch_not_at_admission(tmp_path, monkeypatch):
    # Admitted under the shipped entry; an entry for the model itself, and a new declaration of the
    # local server, land before the dispatch: each attempt records what was applied then.
    from backend import runs
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        await save(client, {"providers.local.kind": "openai-compatible", "providers.local.base_url": LOCAL,
                            "providers.local.models": "all"})
        await client.put("/api/keys/local", json={"key": "local"})
        await declare(client, "local")
        _, conversation = await private_conversation(client)
        real = runs.Harness._reserve
        changes = [lambda: client.put(f"/api/private-routes/openrouter:{ZDR_MODEL}", json={"enabled": True}),
                   lambda: declare(client, "local")]

        async def changed_then_reserve(self, *args, **kwargs):
            if changes:
                await changes.pop(0)()
            return await real(self, *args, **kwargs)

        monkeypatch.setattr(runs.Harness, "_reserve", changed_then_reserve)
        await send(client, conversation, model=ZDR_MODEL, content="no title for this one")
        await send(client, conversation, model="llama", provider="local")
        await background_idle(client)
        exact = next(e for e in (await client.get("/api/private-routes")).json()["routes"]
                     if e["route_key"] == f"openrouter:{ZDR_MODEL}")
        [(declared_at,)] = await rows(client, "SELECT declared_at FROM local_declarations")
        [(until,)] = await rows(client, "SELECT expires_at FROM key_attestations")
        terms = [t for workflow, t in await attempt_terms(client) if workflow == "agent"]
        assert terms == [
            {"level": "private", "zero_retention": True, "allowlist": [applied(exact)], "key_confirmed_until": until},
            {"level": "private", "declared_origin": "http://127.0.0.1:11434", "declared_at": declared_at},
        ]


async def test_the_gate_reads_the_catalog_of_the_provider_and_key_a_request_goes_through(tmp_path, monkeypatch):
    # Two OpenRouter entries with their own keys. Between admission and dispatch, the second one's
    # catalog, read again, no longer lists a zero-retention endpoint for the model: its request is
    # refused at the gate, whatever the first one's catalog says.
    from backend import runs
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        await save(client, {"providers.work.kind": "openrouter", "providers.work.base_url": "https://openrouter.ai/api/v1",
                            "providers.work.models": "all"})
        assert (await client.put("/api/keys/work", json={"key": "sk-or-work-test-key"})).status_code == 200
        _, conversation = await private_conversation(client)
        assert (await confirm_key(client, "work")).status_code == 200
        for name in ("openrouter", "work"):
            assert ZDR_MODEL in {m["id"] for m in (await client.get(f"/api/providers/{name}/models")).json()["models"]}
        real = runs.Harness._reserve

        async def refreshed_then_reserve(self, *args, **kwargs):
            [work] = [state for (name, *_), state in openrouter_client._caches.items() if name == "work"]
            work["models"] = {**work["models"], ZDR_MODEL: {**work["models"][ZDR_MODEL], "supports_zdr": False}}
            return await real(self, *args, **kwargs)

        monkeypatch.setattr(runs.Harness, "_reserve", refreshed_then_reserve)
        stream = await send(client, conversation, model=ZDR_MODEL, provider="work")
        await background_idle(client)
        assert provider.chats == [] and stream[-1]["status"] == "failed"
        assert {reason for (reason,) in await rows(
            client, "SELECT data ->> 'reason' FROM audit_log WHERE event = 'outbound'"
                    " AND data ->> 'decision' = 'deny'")} == {"route_not_allowed"}


async def test_an_expired_catalog_is_read_again_and_a_model_no_longer_zero_retention_is_refused(tmp_path):
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        _, conversation = await private_conversation(client)
        assert (await send(client, conversation, model=ZDR_MODEL))[-1]["status"] == "succeeded"
        await background_idle(client)
        sent = len(provider.chats)
        provider.zero_retention = []  # OpenRouter has since dropped the model's zero-retention endpoint
        for state in openrouter_client._caches.values():  # the catalog read an hour ago
            state["last_fetched"] -= openrouter_client.CACHE_TTL_SECONDS + 1
            state["last_attempt"] -= openrouter_client.REFRESH_COOLDOWN_SECONDS + 1
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "SECRET-INTERVIEW", "model": ZDR_MODEL})
        assert (refused.status_code, refused.json()["code"]) == (403, "private_route_not_allowed")
        assert len(provider.chats) == sent


async def test_a_stale_catalog_never_vouches_for_zero_retention(monkeypatch):
    from backend.providers import OPENROUTER, OPENROUTER_BASE_URL, Provider
    provider = Provider(OPENROUTER, "openrouter", OPENROUTER_BASE_URL)
    monkeypatch.setattr(governance, "get_model_metadata", lambda route, key=None: {
        "supports_zdr": True, "zdr_endpoints": {"usable": ["example"], "small": []}})
    monkeypatch.setattr(governance, "catalog_status", lambda p, key: {"stale": False})
    assert governance.zero_retention(provider, ZDR_MODEL, KEY)
    monkeypatch.setattr(governance, "catalog_status", lambda p, key: {"stale": True})  # expired, or its refresh failed
    assert not governance.zero_retention(provider, ZDR_MODEL, KEY)


async def test_a_failed_refresh_during_its_cooldown_is_refused_at_the_listing_and_admission_alike(tmp_path):
    import time
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        project, conversation = await private_conversation(client)
        await client.get("/api/providers/openrouter/models", params={"project_id": project})  # a good read
        for state in openrouter_client._caches.values():  # then a refresh that failed, still cooling down
            state["error"], state["last_attempt"] = "refresh_failed", time.time()
        listing = (await client.get("/api/providers/openrouter/models", params={"project_id": project})).json()
        assert {m["id"]: m["allowed"] for m in listing["models"]}[ZDR_MODEL] is False
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "SECRET-INTERVIEW", "model": ZDR_MODEL})
        assert (refused.status_code, refused.json()["code"]) == (403, "private_route_not_allowed")
        assert provider.chats == [] and await rows(client, "SELECT count(*) FROM runs") == [(0,)]


async def test_a_private_request_that_requires_its_parameters_still_passes_the_gate(tmp_path, monkeypatch):
    # Model-route rule 2 on a Private route: provider.require_parameters goes with zdr, only and ignore,
    # and the gate lets it out (here with a reasoning object, as a model whose record allowed one would).
    from backend import openrouter
    monkeypatch.setattr(openrouter, "resolve_model_reasoning",
                        lambda route, effort, **kw: ({"effort": effort}, None) if effort else (None, None))
    provider = provider_for_private()
    async with started(tmp_path / "data", provider) as client:
        _, conversation = await private_conversation(client)
        stream = await send(client, conversation, model=ZDR_MODEL, effort="high")
        assert stream[-1]["status"] == "succeeded"
        [body] = provider.answers
        assert body["provider"] == {"zdr": True, "only": ["example"], "require_parameters": True}
        assert body["reasoning"] == {"effort": "high"}
        assert await rows(client, "SELECT data ->> 'effort' FROM run_events WHERE run_id = ? AND type = 'route'"
                                  " AND data ->> 'route' IS NOT NULL", stream[0]["run_id"]) == [("high",)]  # as sent
        await background_idle(client)


async def test_a_private_turn_is_refused_when_the_endpoint_listing_reports_a_compressing_window(tmp_path):
    # External review a2: the zero-retention listing reports 128K, the model's endpoint listing 8,192.
    provider = provider_for_private()
    provider.endpoints[ZDR_MODEL] = [{"tag": "example", "context_length": 8192}]
    async with started(tmp_path / "data", provider) as client:
        _, conversation = await private_conversation(client)
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "SECRET-INTERVIEW", "model": ZDR_MODEL})
        assert (refused.status_code, refused.json()["code"]) == (400, "route_unsupported")
        assert provider.chats == []



async def test_a_private_turn_is_bounded_by_a_zero_retention_variant_its_routing_reaches(tmp_path):
    # External review a3 (A9), its reproduction: the catalog's usable tag is the base slug "example";
    # the model's endpoint listing also has "example/turbo" with a 16,384 window, a 1,024 completion limit
    # and higher prices. provider.only ["example"] reaches it, so the request is sized and priced for it.
    provider = provider_for_private()
    provider.endpoints[ZDR_MODEL] = [
        {"tag": "example", "context_length": 131072, "pricing": {"prompt": "0", "completion": "0"}},
        {"tag": "example/turbo", "context_length": 16384, "max_completion_tokens": 1024,
         "pricing": {"prompt": "0.00001", "completion": "0.00003"}}]
    async with started(tmp_path / "data", provider) as client:
        _, conversation = await private_conversation(client)
        refused = await client.post(f"/api/conversations/{conversation}/message/stream",
                                    json={"content": "x " * 20000, "model": ZDR_MODEL})
        assert (refused.status_code, refused.json()["code"]) == (400, "message_over_window")  # 16,384, not 131,072
        assert (await send(client, conversation, model=ZDR_MODEL))[-1]["status"] == "succeeded"
        body = provider.answers[-1]
        assert body["max_tokens"] == 1024 and body["provider"]["only"] == ["example"]
        [(estimate,)] = await rows(client, "SELECT b.estimate_usd FROM budget_reservations b JOIN runs r"
                                           " ON r.id = b.run_id WHERE r.kind = 'turn'")
        assert estimate >= 1024 * 0.00003 > 0  # the variant's price, never $0
        await background_idle(client)


async def test_a_private_turns_router_answer_and_judge_all_carry_the_private_controls(tmp_path):
    # I10 (S1-19b): every call of a cited turn, the small router and the support judge included.
    from cited import Provider, cited, conversation_in, is_judge, is_router, with_papers
    from test_search import WAGES
    provider = Provider(catalog=[ZDR_MODEL, PLAIN_MODEL], zero_retention=[ZDR_MODEL])
    with answer_runs_wait_for_the_close():  # the answer's detached runs send and reserve nothing while it reads
        async with cited(tmp_path, provider) as client:
            await save(client, {"providers.openrouter.models": "all", "models.router": ZDR_MODEL})
            project, _ = await with_papers(client, WAGES)
            response = await client.post(f"/api/projects/{project}/sensitivity", json={"level": "private"})
            assert response.status_code == 200, response.text
            assert (await confirm_key(client)).status_code == 200
            conversation = await conversation_in(client, project)
            stream = await send(client, conversation, "What does the panel show about earnings?", model=ZDR_MODEL)
            assert stream[-1]["status"] == "succeeded"
            roles = [("router" if is_router(b) else "judge" if is_judge(b) else "answer") for b in provider.chats
                     if not b["messages"][0]["content"].startswith("Write a title")]
            assert roles == ["router", "answer", "judge"]
            for body, headers in zip(provider.chats, provider.chat_headers):
                assert body["provider"]["zdr"] is True and body["provider"]["only"] == ["example"]
                assert headers.get_list("x-openrouter-cache") == ["false"]
                assert not {"plugins", "web_search_options"} & body.keys()
                assert all(tool["type"] == "function" for tool in body.get("tools", ()))  # client function tools only


async def test_a_private_turns_judge_set_to_a_model_the_project_does_not_allow_judges_nothing_and_says_so(tmp_path):
    # Ticket 71: only an unset judge inherits the turn's route; one that is set but that the project's level
    # does not allow judges nothing, no other model in its place, and the citations stay unchecked, said.
    from cited import Provider, cited, conversation_in, with_papers
    from test_search import WAGES
    provider = Provider(catalog=[ZDR_MODEL, PLAIN_MODEL], zero_retention=[ZDR_MODEL])
    async with cited(tmp_path, provider) as client:
        await save(client, {"providers.openrouter.models": "all", "models.judge": PLAIN_MODEL})
        project, _ = await with_papers(client, WAGES)
        assert (await client.post(f"/api/projects/{project}/sensitivity", json={"level": "private"})).status_code == 200
        assert (await confirm_key(client)).status_code == 200
        conversation = await conversation_in(client, project)
        await send(client, conversation, "What do minimum wages do to earnings?", model=ZDR_MODEL)
        assert provider.judged == [] and PLAIN_MODEL not in [b["model"] for b in provider.chats]
        [turn] = (await client.get(f"/api/conversations/{conversation}")).json()["turns"]
        assert "unchecked" in turn["answer"]["notices"] and all(c["support"] == "unchecked" for c in turn["citations"])
