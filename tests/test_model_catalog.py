# Carried over from AI Advisory Board, tests/test_model_catalog.py at commit
# b5d687820e88c10de25a9a2343d3cc478e497524, with backend/openrouter_client.py, adapted
# to its per-provider catalog: the provider, key and client are passed in, and the
# current app's curated registry and model-selection routes are left out.
"""Offline catalog checks: discovery, refresh, isolation, and money/selection boundaries."""

import asyncio
import gc

import httpx
import pytest

from backend import budget_router
from backend import openrouter_client as catalog
from backend.providers import Provider, Route
from scholia_app import streaming

OPENROUTER = Provider("openrouter", "openrouter", "https://openrouter.ai/api/v1")
GENERIC = Provider("lab", "openai-compatible", "https://llm.example.org/v1")
KEY = "catalog-test-key"


@pytest.fixture(autouse=True)
def isolated_catalog():
    catalog.clear_cache()
    yield
    catalog.clear_cache()


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(streaming(handler)))


def state(provider=OPENROUTER, key=KEY):
    return catalog._cache_state(provider, key)


@pytest.mark.asyncio
async def test_discovery_updates_prices_and_feeds_the_estimate():
    rows = [{"id": "new/reasoner", "supported_parameters": ["reasoning", "tools"],
             "pricing": {"prompt": "0", "completion": "0"}, "context_length": 32000}]

    def serve(request):
        assert request.headers["authorization"] == f"Bearer {KEY}"
        return httpx.Response(200, json={"data": [] if request.url.path.endswith("/zdr") else rows})

    client = client_for(serve)
    models = await catalog.models(client, OPENROUTER, KEY)
    model = models["new/reasoner"]
    assert (model["supports_reasoning"], model["reasoning_extraction"], model["supports_tools"]) == (True, "field", True)
    assert (model["context_length"], model["supports_zdr"]) == (32000, False)
    route = Route(OPENROUTER, "new/reasoner")
    assert catalog.get_model_metadata(route)["pricing"] == {"input": 0, "output": 0}
    rows[0]["pricing"] = {"prompt": "0.000003", "completion": "0.000008"}
    state()["last_attempt"] = 0
    await catalog.models(client, OPENROUTER, KEY, force=True)
    assert catalog.get_model_metadata(route)["pricing"] == pytest.approx({"input": 3, "output": 8})  # per million


@pytest.mark.asyncio
async def test_failure_preserves_catalog_and_empty_success_is_authoritative():
    response = {"data": [{"id": "a"}]}

    def serve(request):
        return httpx.Response(200, json={"data": []} if request.url.path.endswith("/zdr") else response)

    client = client_for(serve)
    assert "a" in await catalog.models(client, OPENROUTER, KEY)
    response = {"error": "not a models catalog"}
    state()["last_attempt"] = 0
    assert "a" in await catalog.models(client, OPENROUTER, KEY, force=True)
    status = catalog.catalog_status(OPENROUTER, KEY)
    assert status["stale"] and status["error"] == "refresh_failed"
    response = {"data": []}
    state()["last_attempt"] = 0
    assert await catalog.models(client, OPENROUTER, KEY, force=True) == {}
    assert not catalog.catalog_status(OPENROUTER, KEY)["stale"]


@pytest.mark.asyncio
async def test_zdr_failure_is_visible_and_retries_after_the_cooldown(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(catalog.time, "time", lambda: now[0])
    zdr_ok = True
    requests = []

    def serve(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/zdr"):
            return httpx.Response(200, json={"data": [{"model_id": "model/a", "tag": "example", "context_length": 32768}]}) \
                if zdr_ok else httpx.Response(503)
        return httpx.Response(200, json={"data": [{"id": "model/a"}]})

    client = client_for(serve)
    assert (await catalog.models(client, OPENROUTER, KEY))["model/a"]["supports_zdr"] is True
    zdr_ok = False
    now[0] += 30
    rows = await catalog.models(client, OPENROUTER, KEY, force=True)
    assert rows["model/a"]["supports_zdr"] is None  # unverified, never assumed
    assert catalog.catalog_status(OPENROUTER, KEY)["error"] == "zdr_unverified"
    zdr_ok = True
    now[0] += 29
    await catalog.models(client, OPENROUTER, KEY, force=True)
    assert len(requests) == 4  # even a forced refresh waits for the cooldown
    now[0] += 1
    await catalog.models(client, OPENROUTER, KEY)  # recovers before the hour is up
    assert len(requests) == 6 and catalog.catalog_status(OPENROUTER, KEY)["error"] is None


@pytest.mark.asyncio
async def test_single_flight_and_a_key_change_invalidates_the_generation(monkeypatch):
    calls = 0
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(client, url, id_field, key, current=None):
        nonlocal calls
        calls += 1
        if id_field == "id":
            entered.set()
            await release.wait()
            return [{"id": "old-account"}]
        return []

    monkeypatch.setattr(catalog, "_fetch_catalog_rows", fetch)
    client = client_for(lambda request: httpx.Response(500))
    a = asyncio.create_task(catalog.models(client, OPENROUTER, KEY))
    await entered.wait()
    b = asyncio.create_task(catalog.models(client, OPENROUTER, KEY, force=True))
    await asyncio.sleep(0)
    release.set()
    assert await a == await b
    await catalog.models(client, OPENROUTER, KEY, force=True)
    assert calls == 2  # one /models and one zero-retention list, once
    assert catalog.get_model_metadata(Route(OPENROUTER, "old-account")) is not None
    # Another key is another account's catalog: the old one is dropped.
    entered.clear()
    release.clear()
    a = asyncio.create_task(catalog.models(client, OPENROUTER, "second-key"))
    await entered.wait()
    assert catalog.get_model_metadata(Route(OPENROUTER, "old-account")) is None
    catalog.clear_cache()  # a change during the fetch discards its result
    release.set()
    assert await a is None


class Undecided(httpx.AsyncBaseTransport):
    """As the outbound gate: a request waits for its decision (decide) before it reaches the provider (serve), with
    deciding set while one waits. A request that never gets past it was never sent."""

    def __init__(self, serve):
        self.provider = httpx.MockTransport(streaming(serve))
        self.deciding, self.decide = asyncio.Event(), asyncio.Event()

    async def handle_async_request(self, request):
        self.deciding.set()
        await self.decide.wait()
        return await self.provider.handle_async_request(request)


def one_model(request):
    return httpx.Response(200, json={"data": [] if request.url.path.endswith("/zdr") else [{"id": "a"}]})


async def stop(task):
    """Cancel a caller, which must then leave at once: one that stays fails here, not at the test's time limit (whose
    cancellation a pytest.raises(CancelledError) would take for the caller's)."""
    task.cancel()
    await ended_cancelled(task)


async def ended_cancelled(task):
    await asyncio.wait({task}, timeout=1)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_a_refresh_whose_one_caller_is_stopped_before_its_request_is_sent_sends_nothing():
    sent = []

    def serve(request):
        sent.append((request.url.path, request.headers.get("authorization")))
        return one_model(request)

    gate = Undecided(serve)
    async with httpx.AsyncClient(transport=gate) as client, asyncio.timeout(5):  # a failure, never a hang
        caller = asyncio.create_task(catalog.models(client, OPENROUTER, KEY))  # a cold catalog: it starts a refresh
        await gate.deciding.wait()
        refresh = state()["task"]
        await stop(caller)  # stopped while the refresh's first request waits for its decision
        gate.decide.set()
        await asyncio.wait({refresh})
        assert sent == []
        # Given up, not failed: no error, and the next caller refreshes at once, without waiting for the cooldown.
        assert catalog.catalog_status(OPENROUTER, KEY)["error"] is None
        assert set(await catalog.models(client, OPENROUTER, KEY)) == {"a"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [0, 1], ids=["the caller that started it", "a caller that joined it"])
async def test_a_refresh_another_caller_still_waits_for_reaches_it_when_one_caller_is_stopped(stopped):
    gate = Undecided(one_model)
    async with httpx.AsyncClient(transport=gate) as client, asyncio.timeout(5):
        callers = [asyncio.create_task(catalog.models(client, OPENROUTER, KEY))]
        await gate.deciding.wait()
        callers.append(asyncio.create_task(catalog.models(client, OPENROUTER, KEY)))
        await asyncio.sleep(0)  # the second caller waits for the refresh under way
        await stop(callers[stopped])
        gate.decide.set()
        assert set(await callers[1 - stopped]) == {"a"}  # the other caller is neither cancelled nor left without it


@pytest.mark.asyncio
async def test_a_caller_that_comes_as_the_only_waiting_caller_is_stopped_gets_the_catalog():
    gate = Undecided(one_model)
    async with httpx.AsyncClient(transport=gate) as client, asyncio.timeout(5):
        first = asyncio.create_task(catalog.models(client, OPENROUTER, KEY))
        await gate.deciding.wait()
        first.cancel()
        late = asyncio.create_task(catalog.models(client, OPENROUTER, KEY))  # in the same turn of the event loop
        await ended_cancelled(first)
        gate.decide.set()
        assert set(await late) == {"a"}  # it was never stopped


# A refresh and the callers of models(), each with its own client closed as it leaves, as Harness.catalog's. What had
# entered the provider when a caller left models(), and whether its refresh had ended by then, are noted at that
# moment, not after the test has awaited the caller.


def listed(request):
    zdr = request.url.path.endswith("/zdr")
    return httpx.Response(200, json={"data": [{"model_id": "a", "tag": "t", "context_length": 32768}] if zdr
                                     else [{"id": "a"}]})


def paged(request):
    """Three pages of models (a, b, c) and three of zero-retention endpoints (a, b, c)."""
    zdr, after = request.url.path.endswith("/zdr"), request.url.params.get("after")
    ids = ["a", "b", "c"]
    index = 0 if after is None else ids.index(after) + 1
    row = {"model_id": ids[index], "tag": "t", "context_length": 32768} if zdr else {"id": ids[index]}
    more = index + 1 < len(ids)
    return httpx.Response(200, json={"data": [row], "has_more": more, **({"last_id": ids[index]} if more else {})})


class World:
    """One provider behind every caller's client. A request named `path` (`models`, `zdr`, or `models:a` for the page
    after a) waits at gate[path] before it enters the provider, as for the outbound gate's decision, and at hold[path]
    once it has entered, as in the transport. consume[path] makes that wait take one cancellation and go on (as a
    library's own cancellation scope can); timeout[path] makes it answer a cancellation with a read timeout.
    ending[path] lets the whole answer through, then waits at its end, taking one cancellation and going on."""

    def __init__(self, provider=OPENROUTER, serve=listed):
        self.provider, self.serve = provider, serve
        self.entered, self.at_gate, self.gate, self.hold, self.consume, self.timeout = [], [], {}, {}, set(), set()
        self.ending, self.takes = {}, 1
        self.arrived, self.calling, self.left, self.order = asyncio.Event(), {}, {}, []
        self.inflight = self.peak = 0

    def transport(self, name):
        world = self

        class Transport(httpx.AsyncBaseTransport):
            closed = False

            async def handle_async_request(self, request):
                path = request.url.path.rsplit("/", 1)[-1]
                path += ":" + request.url.params["after"] if "after" in request.url.params else ""
                if path in world.gate:
                    world.at_gate.append(name)
                    world.arrived.set()
                    await world.gate[path].wait()
                world.entered.append((name, path, "closed" if self.closed else "open"))
                world.inflight += 1
                world.peak = max(world.peak, world.inflight)
                try:
                    if path in world.hold:
                        world.arrived.set()
                        try:
                            await world.hold[path].wait()
                        except asyncio.CancelledError:
                            if path in world.timeout:
                                raise httpx.ReadTimeout("the read deadline, as the Stop arrived") from None
                            if path not in world.consume:
                                raise
                            await world.hold[path].wait()
                    response = await httpx.MockTransport(streaming(world.serve)).handle_async_request(request)
                    if path in world.ending:
                        response.stream = Ending(response.stream, world.ending[path], world.arrived, world.takes)
                    return response
                finally:
                    world.inflight -= 1

            async def aclose(self):
                self.closed = True
        return Transport()

    def caller(self, name, key=KEY, **kwargs):
        self.calling[name] = asyncio.Event()

        async def call():
            async with httpx.AsyncClient(transport=self.transport(name)) as client:
                self.calling[name].set()  # no await follows before models() first waits
                try:
                    return await catalog.models(client, self.provider, key, **kwargs)
                finally:
                    self.left[name] = len(self.entered)
                    self.order.append(f"{name} left")
        return asyncio.create_task(call(), name=name)

    async def waiting(self, name):
        """The caller has called models() and waits inside it."""
        await self.calling[name].wait()

    def held(self, position):
        path, _, where = position.partition("@")
        {"gate": self.gate, "transport": self.hold, "end": self.ending}[where][path] = asyncio.Event()
        return path

    async def release(self):
        for event in [*self.gate.values(), *self.hold.values(), *self.ending.values()]:
            event.set()
        self.gate.clear(), self.hold.clear(), self.ending.clear()
        tasks = {s["task"] for s in catalog._caches.values() if s["task"] is not None}
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=3)
            assert not pending
        for _ in range(5):
            await asyncio.sleep(0)

    def refresh(self, key=KEY):
        """The refresh under way; its ending is noted in the order of events."""
        task = self.state(key)["task"]
        task.add_done_callback(lambda ended: self.order.append("refresh ended"))
        return task

    def after(self, name):
        """What entered the provider on the caller's own client after it left models()."""
        return [entry for entry in self.entered[self.left[name]:] if entry[0] == name]

    def own(self, name):
        """What entered the provider on the caller's own client."""
        return [entry for entry in self.entered if entry[0] == name]

    def state(self, key=KEY):
        return catalog._caches.get(catalog._scope(self.provider, key))


class Ending(httpx.AsyncByteStream):
    """An answer's body, then a wait at its end, until `ended` is set, that takes `takes` cancellations and goes on;
    `arrived` is set as the wait begins."""

    def __init__(self, stream, ended, arrived, takes=1):
        self.stream, self.ended, self.arrived, self.takes = stream, ended, arrived, takes

    async def __aiter__(self):
        async for chunk in self.stream:
            yield chunk
        self.arrived.set()
        for left in range(self.takes, -1, -1):
            try:
                await self.ended.wait()
                break
            except asyncio.CancelledError:
                if not left:
                    raise

    async def aclose(self):
        await self.stream.aclose()


async def turns(n=5):
    for _ in range(n):
        await asyncio.sleep(0)


def left_after_its_refresh_ended(world, name):
    """Whether the refresh noted by world.refresh() had ended when the caller left models()."""
    order = world.order
    return "refresh ended" in order and order.index("refresh ended") < order.index(f"{name} left")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, position", [
    (OPENROUTER, "models@gate"), (OPENROUTER, "models@transport"), (OPENROUTER, "zdr@gate"),
    (OPENROUTER, "zdr@transport"), (GENERIC, "models@gate"), (GENERIC, "models@transport")],
    ids=lambda value: value.name if isinstance(value, Provider) else value)
async def test_one_caller_stopped_at_each_position_sends_nothing_after_and_holds_no_cooldown(provider, position):
    world = World(provider)
    world.held(position)
    async with asyncio.timeout(5):
        one = world.caller("one")
        await world.arrived.wait()
        world.refresh()
        await stop(one)
        assert left_after_its_refresh_ended(world, "one")
        await world.release()
        assert world.after("one") == []  # nothing on its client enters the provider once it has left
        state = world.state()
        assert (state["error"], state["models"], state["last_attempt"]) == (None, None, 0)
        mark = len(world.entered)
        found = await world.caller("next")  # at once: a refresh given up holds no cooldown
        assert found["a"]["supports_zdr"] is (True if provider.is_openrouter else False)
        assert world.entered[mark:] == [("next", "models", "open")] + [("next", "zdr", "open")] * provider.is_openrouter


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["models:a@gate", "models:b@transport", "zdr:a@gate", "zdr:a@transport"])
async def test_one_caller_stopped_on_a_later_page_sends_no_further_page(position):
    world = World(serve=paged)
    world.held(position)
    async with asyncio.timeout(5):
        one = world.caller("one")
        await world.arrived.wait()
        world.refresh()
        await stop(one)
        assert left_after_its_refresh_ended(world, "one")
        await world.release()
        assert world.after("one") == []
        state = world.state()
        assert (state["error"], state["models"], state["last_attempt"]) == (None, None, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["models@gate", "models@transport", "zdr@gate", "zdr@transport"])
async def test_the_starter_is_stopped_and_the_caller_that_joined_reads_a_verified_catalog_on_its_own_client(position):
    world = World()
    world.held(position)
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        joiner = world.caller("joiner")
        await world.waiting("joiner")
        world.refresh()
        await stop(starter)
        assert left_after_its_refresh_ended(world, "starter")
        await world.release()
        assert (await joiner)["a"]["supports_zdr"] is True
        assert world.state()["error"] is None
        assert world.after("starter") == []  # its own client sent nothing after; the joiner's requests may come first
        assert world.own("joiner") == [("joiner", "models", "open"), ("joiner", "zdr", "open")]
        assert world.peak == 1


@pytest.mark.asyncio
async def test_three_callers_the_starter_then_the_one_that_started_again_are_stopped():
    world = World()
    world.held("models@gate")
    async with asyncio.timeout(5):
        callers = {"a": world.caller("a")}
        await world.arrived.wait()
        callers.update(b=world.caller("b"), c=world.caller("c"))
        await world.waiting("b")
        await world.waiting("c")
        world.arrived.clear()
        await stop(callers.pop("a"))
        await world.arrived.wait()  # one of the two has started again, and its request waits
        again = world.at_gate[-1]
        assert world.at_gate == ["a", again] and again in callers
        world.arrived.clear()
        await stop(callers.pop(again))
        await world.arrived.wait()  # the last one has started a third
        (last, task), = callers.items()
        assert world.at_gate == ["a", again, last]
        await world.release()
        assert (await task)["a"]["supports_zdr"] is True
        assert world.entered == [(last, "models", "open"), (last, "zdr", "open")] and world.peak == 1


@pytest.mark.asyncio
async def test_a_stale_catalog_whose_refresh_is_given_up_stays_as_it_was(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(catalog.time, "time", lambda: now[0])
    world = World()
    async with asyncio.timeout(5):
        assert sorted(await world.caller("first")) == ["a"]
        now[0] += 3600
        world.held("models@gate")
        one = world.caller("one")
        await world.arrived.wait()
        await stop(one)
        await world.release()
        assert world.after("one") == []
        state = world.state()
        assert (state["error"], sorted(state["models"]), state["last_fetched"], state["last_attempt"]) == (
            None, ["a"], 1000.0, 1000.0)


@pytest.mark.asyncio
async def test_a_refresh_given_up_after_a_failed_one_keeps_the_failure_and_adds_no_cooldown(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(catalog.time, "time", lambda: now[0])
    failing = [True]
    world = World(serve=lambda request: httpx.Response(503) if failing[0] else listed(request))
    async with asyncio.timeout(5):
        assert await world.caller("first") is None
        assert (world.state()["error"], world.state()["last_attempt"]) == ("refresh_failed", 1000.0)
        failing[0] = False
        now[0] += 30
        world.held("models@transport")
        one = world.caller("one")
        await world.arrived.wait()
        await stop(one)
        await world.release()
        assert (world.state()["error"], world.state()["last_attempt"]) == ("refresh_failed", 1000.0)
        now[0] += 1
        assert sorted(await world.caller("next")) == ["a"] and world.state()["error"] is None


@pytest.mark.asyncio
async def test_a_caller_whose_settings_changed_meanwhile_starts_nothing_when_the_starter_is_stopped():
    world = World()
    world.held("models@gate")
    async with asyncio.timeout(5):
        generation = catalog.generation()
        starter = world.caller("starter")
        await world.arrived.wait()
        listing = world.caller("list", generation=generation)
        await world.waiting("list")
        catalog.clear_cache()
        await stop(starter)
        await world.release()
        assert await listing is None
        assert world.entered == [] and catalog._caches == {}


@pytest.mark.asyncio
async def test_a_caller_whose_key_was_replaced_meanwhile_starts_nothing_and_keeps_the_new_keys_catalog():
    world = World()
    world.held("models@gate")
    async with asyncio.timeout(5):
        starter = world.caller("starter", key="old-key")
        await world.arrived.wait()
        run = world.caller("run", key="old-key")
        await world.waiting("run")
        new = catalog._cache_state(OPENROUTER, "new-key")  # the provider's key changed: the old key's state is dropped
        await stop(starter)
        await world.release()
        assert await run is None
        assert world.entered == [] and world.state("new-key") is new


@pytest.mark.asyncio
async def test_a_caller_whose_settings_changed_during_its_refresh_gets_nothing_of_the_old_catalog(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(catalog.time, "time", lambda: now[0])
    world = World()
    async with asyncio.timeout(5):
        assert sorted(await world.caller("first")) == ["a"]
        now[0] += 3600  # past its hour: the next caller refreshes it
        world.held("models@gate")
        one = world.caller("one")
        await world.arrived.wait()
        catalog.clear_cache()  # the provider's settings changed during the refresh
        await world.release()
        assert await one is None


@pytest.mark.asyncio
async def test_an_error_of_the_refresh_reaches_the_starter_and_the_caller_that_joined(monkeypatch):
    def broken(rows):
        raise KeyError("boom")
    monkeypatch.setattr(catalog, "zdr_endpoints", broken)
    world = World()
    world.held("models@gate")
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        joiner = world.caller("joiner")
        await world.waiting("joiner")
        await world.release()
        got = await asyncio.gather(starter, joiner, return_exceptions=True)
        assert [type(g) for g in got] == [KeyError, KeyError]


@pytest.mark.asyncio
async def test_a_caller_that_joined_and_is_stopped_leaves_the_refresh_to_the_starter():
    world = World()
    world.held("models@gate")
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        joiner = world.caller("joiner")
        await world.waiting("joiner")
        refresh = world.state()["task"]
        await stop(joiner)
        assert not refresh.done() and not starter.done()  # the joiner's Stop reached neither
        await world.release()
        assert (await starter)["a"]["supports_zdr"] is True
        assert world.entered == [("starter", "models", "open"), ("starter", "zdr", "open")]


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["models@transport", "zdr@transport"])
async def test_a_refresh_that_fails_as_the_stop_arrives_is_a_failed_attempt_for_every_caller(position):
    """The transport answers the cancellation with its own read timeout, as a library's can when its deadline expires
    as the Stop arrives: the refresh ends as a failed fetch. The starter is still stopped; the failure keeps its
    cooldown; the caller that joined gets what a failed refresh gives and starts nothing."""
    world = World()
    path = world.held(position)
    world.timeout.add(path)
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        joiner = world.caller("joiner")
        await world.waiting("joiner")
        refresh = world.refresh()
        before = len(world.entered)
        await stop(starter)
        assert left_after_its_refresh_ended(world, "starter") and not refresh.cancelled()
        got = await joiner
        state = world.state()
        assert state["last_attempt"] != 0  # a failed attempt holds its cooldown
        if path == "models":
            assert got is None and (state["error"], state["models"]) == ("refresh_failed", None)
        else:
            assert got["a"]["supports_zdr"] is None and state["error"] == "zdr_unverified"
        assert world.entered[before:] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [OPENROUTER, GENERIC], ids=lambda provider: provider.name)
async def test_a_refresh_that_goes_on_past_its_cancellation_has_ended_before_the_starter_leaves(provider):
    """The cancellation is taken as the answer ends and the request is done, as a library's own cancellation scope
    can. The starter stays until its refresh has ended; the refresh starts no further request; what it leaves is
    whole."""
    world = World(provider)
    world.held("models@end")
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        joiner = world.caller("joiner")
        await world.waiting("joiner")
        refresh = world.refresh()
        starter.cancel()
        await turns()
        assert not starter.done() and not refresh.done()  # it does not leave under a refresh that still runs
        world.ending["models"].set()
        await ended_cancelled(starter)
        assert left_after_its_refresh_ended(world, "starter")
        assert world.own("starter") == [("starter", "models", "open")]  # no second request of its own
        got = await joiner
        state = world.state()
        assert state["error"] is None and sorted(got) == ["a"]
        if provider.is_openrouter:  # given up before its second request: the joiner read its own
            assert refresh.cancelled() and got["a"]["supports_zdr"] is True
            assert world.after("starter") == []
            assert world.own("joiner") == [("joiner", "models", "open"), ("joiner", "zdr", "open")]
        else:  # its one request had gone on to its end: the catalog it read stands, with its attempt's time
            assert not refresh.cancelled() and world.after("starter") == [] and state["last_attempt"] != 0


@pytest.mark.asyncio
async def test_a_refresh_that_goes_on_past_its_cancellation_on_a_first_page_requests_no_further_page():
    world = World(serve=paged)
    world.held("models@end")
    async with asyncio.timeout(5):
        one = world.caller("one")
        await world.arrived.wait()
        refresh = world.refresh()
        one.cancel()
        await turns()
        world.ending["models"].set()
        await ended_cancelled(one)
        assert left_after_its_refresh_ended(world, "one") and refresh.cancelled()
        assert world.entered == [("one", "models", "open")]  # neither the page after a nor the zero-retention list
        state = world.state()
        assert (state["error"], state["models"], state["last_attempt"]) == (None, None, 0)


@pytest.mark.asyncio
async def test_a_starter_cancelled_again_while_it_waits_for_its_refresh_leaves_at_once(monkeypatch):
    monkeypatch.setattr(catalog, "GIVE_UP_AGAIN_SECONDS", 60)  # so it is not the pause that ends its wait
    world = World()
    world.held("models@transport")
    world.consume.add("models")
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        refresh = world.refresh()
        starter.cancel()
        await turns()
        assert not starter.done()  # it stays while the refresh goes on past its cancellation
        await stop(starter)  # the second cancellation: it leaves at once, and cancels the refresh once more as it goes
        await asyncio.wait({refresh}, timeout=1)  # nothing is released: only that cancellation can have ended it
        assert refresh.cancelled() and world.after("starter") == []
        assert (world.state()["error"], world.state()["last_attempt"]) == (None, 0)


@pytest.mark.asyncio
async def test_a_starter_cancelled_again_leaves_at_once_even_if_its_refresh_takes_that_cancellation_too(monkeypatch):
    monkeypatch.setattr(catalog, "GIVE_UP_AGAIN_SECONDS", 60)
    world = World()
    world.held("models@end")
    world.takes = 2
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        refresh = world.refresh()
        starter.cancel()
        await turns()
        await stop(starter)  # the second cancellation
        await turns()
        assert not refresh.done()  # the stated limit: here it outlives the starter
        await world.release()
        assert refresh.cancelled() and world.after("starter") == []  # and still starts nothing more


@pytest.mark.asyncio
async def test_a_caller_that_comes_as_a_given_up_refresh_ends_starts_its_own():
    world = World()
    world.held("models@gate")
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        starter.cancel()
        late = []

        async def comes():
            late.append(world.caller("late"))

        # comes runs just after the starter, which cancels the refresh then; so the late caller's first step follows
        # the refresh's last, in the turn of the event loop in which the refresh ends.
        await asyncio.wait({starter, asyncio.create_task(comes())})
        await world.release()
        assert sorted(await late[0]) == ["a"]
        assert world.entered == [("late", "models", "open"), ("late", "zdr", "open")]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellations", [1, 2], ids=["stopped once", "stopped twice"])
async def test_an_error_of_a_refresh_whose_starter_was_stopped_is_read(monkeypatch, cancellations):
    raised = []

    def broken(rows):
        raised.append(rows)
        raise KeyError("boom")
    monkeypatch.setattr(catalog, "zdr_endpoints", broken)
    monkeypatch.setattr(catalog, "GIVE_UP_AGAIN_SECONDS", 60)
    loop = asyncio.get_running_loop()
    reported, before = [], loop.get_exception_handler()
    loop.set_exception_handler(lambda loop, context: reported.append(context["message"]))
    try:
        world = World()
        world.held("zdr@end")  # its last answer is whole and takes each cancellation at its end; the refresh then fails
        world.takes = cancellations
        async with asyncio.timeout(5):
            starter = world.caller("starter")
            await world.arrived.wait()
            refresh = world.state()["task"]
            starter.cancel()
            await turns()
            if cancellations == 2:
                await stop(starter)  # it leaves before its refresh has ended
            world.ending["zdr"].set()
            await asyncio.wait({refresh})
            await ended_cancelled(starter)
        assert raised and refresh.done() and not refresh.cancelled()  # it failed; reading its error here would hide it
        catalog.clear_cache()  # nothing else holds the refresh now
        del starter, world, refresh
        gc.collect()
        assert reported == []  # no "Task exception was never retrieved"
    finally:
        loop.set_exception_handler(before)


@pytest.mark.asyncio
async def test_a_refresh_started_again_for_an_entry_dropped_before_its_first_step_sends_nothing(monkeypatch):
    real, started, replaced = catalog._refresh, [], []

    async def refresh(*args):
        started.append(args)
        if len(started) == 2:  # the joiner's own refresh, at its first step: the provider's key changed just before
            replaced.append(catalog._cache_state(OPENROUTER, "new-key"))
        return await real(*args)
    monkeypatch.setattr(catalog, "_refresh", refresh)
    world = World()
    world.held("zdr@transport")
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        joiner = world.caller("joiner")
        await world.waiting("joiner")
        await stop(starter)
        await world.release()
        assert await joiner is None
        assert len(started) == 2 and world.own("joiner") == []  # nothing with the old key
        assert list(catalog._caches.values()) == replaced  # the new key's entry, untouched


@pytest.mark.asyncio
@pytest.mark.parametrize("held, sent", [("models", ["models"]), ("models:b", ["models", "models:a", "models:b"])],
                         ids=["before a further page", "before the zero-retention list"])
async def test_a_refresh_whose_entry_is_dropped_while_it_reads_requests_nothing_more(held, sent):
    world = World(serve=paged)
    world.held(f"{held}@transport")
    async with asyncio.timeout(5):
        one = world.caller("one")
        await world.arrived.wait()
        catalog.clear_cache()  # the provider's key changed while that page was on its way
        world.hold[held].set()
        assert await one is None
        assert world.entered == [("one", path, "open") for path in sent]  # nothing more with the old key


@pytest.mark.asyncio
async def test_a_refresh_that_goes_on_past_its_cancellation_on_a_later_zero_retention_page_requests_no_further_page():
    world = World(serve=paged)
    world.held("zdr:a@end")
    async with asyncio.timeout(5):
        one = world.caller("one")
        await world.arrived.wait()
        refresh = world.refresh()
        one.cancel()
        await turns()
        world.ending["zdr:a"].set()
        await ended_cancelled(one)
        assert left_after_its_refresh_ended(world, "one") and refresh.cancelled()
        assert world.entered[-1] == ("one", "zdr:a", "open")  # not the page after b


class Pieces(httpx.AsyncByteStream):
    """A response body sent in pieces, each only once its event is set; `sent` counts the pieces sent."""

    def __init__(self, *pieces):
        self.pieces, self.sent = [(asyncio.Event(), piece) for piece in pieces], 0

    async def __aiter__(self):
        for ready, piece in self.pieces:
            await ready.wait()
            self.sent += 1
            yield piece


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["models", "zdr"])
async def test_a_refresh_that_goes_on_past_its_cancellation_reads_no_further_piece_of_an_answer(monkeypatch, path):
    """A library takes the cancellation and the answer then comes in slow pieces: the refresh reads no piece after
    the first, on either list."""
    monkeypatch.setattr(catalog, "GIVE_UP_AGAIN_SECONDS", 60)  # so only the check between pieces can end it in time
    zdr = b'{"data": [{"model_id": "a", "tag": "t", "context_length": 32768}]}'
    body = zdr if path == "zdr" else b'{"data": [{"id": "a"}]}'
    pieces = Pieces(body[:5], body[5:12], body[12:])
    world = World(serve=lambda request: httpx.Response(200, stream=pieces) if request.url.path.endswith(path)
                  else listed(request))
    world.held(f"{path}@transport")
    world.consume.add(path)
    try:
        async with asyncio.timeout(5):
            one = world.caller("one")
            await world.arrived.wait()
            refresh = world.refresh()
            one.cancel()
            await turns()
            world.hold[path].set()  # the answer begins
            pieces.pieces[0][0].set()
            await ended_cancelled(one)  # without waiting for the other two pieces
            assert left_after_its_refresh_ended(world, "one") and refresh.cancelled() and pieces.sent <= 1
            state = world.state()
            assert (state["error"], state["models"], state["last_attempt"]) == (None, None, 0)
    finally:  # released also when an assertion fails, so nothing is left waiting
        for ready, _ in pieces.pieces:
            ready.set()
        await world.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["models", "zdr"])
async def test_a_refresh_nobody_stopped_whose_deadline_was_taken_by_a_library_reads_its_answer(monkeypatch, held):
    """The fetch's own deadline fires while the request waits, and the wait takes that cancellation and goes on.
    Nobody stopped the refresh: it reads the answer, as it did before this change."""
    monkeypatch.setattr(catalog, "CATALOG_SECONDS", 0.05)
    world = World()
    world.held(f"{held}@transport")
    world.consume.add(held)
    async with asyncio.timeout(5):
        one = world.caller("one")
        await world.arrived.wait()
        refresh = world.refresh()
        while not refresh.cancelling():  # the deadline has fired, and the wait took its cancellation
            await asyncio.sleep(0.01)
        await turns()
        assert not refresh.done()
        world.hold[held].set()
        got = await one
        assert got["a"]["supports_zdr"] is True and world.state()["error"] is None
        assert world.entered == [("one", "models", "open"), ("one", "zdr", "open")]


def a_body_cut_short(request):
    """The first piece of an answer, whose rest never comes."""
    return httpx.Response(200, content=listed(request).content[:5])


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, position, serve", [
    (OPENROUTER, "models@transport", listed), (OPENROUTER, "zdr@transport", listed),
    (OPENROUTER, "models@end", a_body_cut_short), (OPENROUTER, "models@end", listed),
    (GENERIC, "models@transport", listed)],
    ids=["the head of the first answer", "the head of the second", "the rest of a body",
         "the end of a whole answer", "the head of an answer from a compatible provider"])
async def test_a_given_up_refresh_that_goes_on_is_cancelled_again_whatever_it_waits_for(
        monkeypatch, provider, position, serve):
    """The refresh takes its cancellation and then waits on something that never comes. The starter cancels it again
    after the pause and leaves once it has ended; it does not wait for what the refresh was waiting for."""
    monkeypatch.setattr(catalog, "GIVE_UP_AGAIN_SECONDS", 0.05)
    world = World(provider, serve=serve)
    path = world.held(position)
    world.consume.add(path)
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        refresh = world.refresh()
        sent = len(world.entered)
        starter.cancel()
        await turns()
        assert not starter.done() and not refresh.done()  # the first cancellation was taken
        await ended_cancelled(starter)  # nothing is released: only a later cancellation can end the wait
        assert refresh.cancelled() and left_after_its_refresh_ended(world, "starter")
        assert world.entered[sent:] == []
        state = world.state()
        assert (state["error"], state["models"], state["last_attempt"]) == (None, None, 0)


@pytest.mark.asyncio
async def test_a_given_up_refresh_that_takes_two_cancellations_is_cancelled_a_third_time(monkeypatch):
    monkeypatch.setattr(catalog, "GIVE_UP_AGAIN_SECONDS", 0.05)
    taken, arrived, never = [], asyncio.Event(), asyncio.Event()

    class Twice(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            arrived.set()
            while True:
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    taken.append(1)
                    if len(taken) > 2:
                        raise

    async def call():
        async with httpx.AsyncClient(transport=Twice()) as client:
            return await catalog.models(client, OPENROUTER, KEY)
    async with asyncio.timeout(5):
        starter = asyncio.create_task(call())
        await arrived.wait()
        refresh = state()["task"]
        starter.cancel()
        await ended_cancelled(starter)
        assert len(taken) == 3 and refresh.cancelled()


@pytest.mark.asyncio
async def test_a_given_up_refresh_is_not_cancelled_again_while_it_ends_in_time(monkeypatch):
    """The second cancellation comes only after the pause: a refresh that ends at once gets one."""
    monkeypatch.setattr(catalog, "GIVE_UP_AGAIN_SECONDS", 0.05)
    world = World(serve=paged)
    world.held("models:a@transport")
    async with asyncio.timeout(5):
        starter = world.caller("starter")
        await world.arrived.wait()
        refresh = world.refresh()
        starter.cancel()
        await ended_cancelled(starter)
        assert refresh.cancelled() and refresh.cancelling() == 1


@pytest.mark.asyncio
async def test_pagination_completeness_and_no_redirect_credentials():
    requests = []

    def serve(request):
        requests.append(request)
        if request.url.params.get("after") == "a":
            return httpx.Response(200, json={"data": [{"id": "b"}], "has_more": False, "total": 2})
        return httpx.Response(200, json={"data": [{"id": "a"}], "has_more": True, "last_id": "a"})

    url = f"{OPENROUTER.base_url}/models"
    assert [row["id"] for row in await catalog._fetch_catalog_rows(client_for(serve), url, "id", KEY)] == ["a", "b"]
    assert len(requests) == 2
    requests.clear()

    def redirect(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://untrusted.example/models"})

    assert await catalog._fetch_catalog_rows(client_for(redirect), url, "id", KEY) is None
    assert len(requests) == 1
    for body in ({"data": [], "total": 1}, {"data": [{"id": "a"}], "next_cursor": "x"},
                 {"data": [{"id": "a"}, {"id": "a"}]}, {"data": [None]}, {"data": [{"id": " a"}]},
                 {"data": [{"id": "a\n"}]}):
        assert await catalog._fetch_catalog_rows(client_for(lambda r, b=body: httpx.Response(200, json=b)),
                                                 url, "id", KEY) is None


@pytest.mark.asyncio
async def test_provider_count_and_links_cannot_publish_an_incomplete_catalog():
    response = {"data": [{"id": "kept"}], "total_count": 1, "links": {"next": None}}
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(200, json={"data": []} if request.url.path.endswith("/zdr") else response)

    client = client_for(serve)
    assert set(await catalog.models(client, OPENROUTER, KEY)) == {"kept"}
    for fields in ({"total_count": 1}, {"total_count": True}, {"total_count": "0"}, {"total_count": None},
                   {"total_count": -1}, {"total_count": 0, "total": 1},
                   {"links": {"next": "https://untrusted.example/models"}}, {"links": {"next": ""}},
                   {"links": []}, {"links": None}):
        response = {"data": [], **fields}
        requests.clear()
        state()["last_attempt"] = 0
        assert set(await catalog.models(client, OPENROUTER, KEY, force=True)) == {"kept"}
        assert catalog.catalog_status(OPENROUTER, KEY)["stale"]
        assert len(requests) == 1  # never follow a provider link or publish partial rows


def test_price_unknown_is_distinct_from_zero_and_does_not_cross_providers():
    for invalid in (None, "", " ", True, -1, "NaN", "Infinity", "1e308"):
        parsed = catalog.parse_model({"id": "m", "pricing": {"prompt": invalid, "completion": "0"}}, OPENROUTER)
        assert parsed["pricing_source"] == "unknown" and parsed["pricing"]["input"] is None
    parsed = catalog.parse_model({"id": "free", "pricing": {"prompt": "0", "completion": "0"}}, OPENROUTER)
    assert parsed["pricing_source"] == "provider" and parsed["pricing"] == {"input": 0, "output": 0}
    parsed = catalog.parse_model({"id": "generic", "pricing": {"prompt": "1", "completion": "2"}}, GENERIC)
    assert parsed["pricing_source"] == "unknown" and parsed["supports_zdr"] is False


@pytest.mark.asyncio
async def test_generic_discovery_skips_zero_retention_and_keeps_providers_apart():
    def serve(request):
        assert not request.url.path.endswith("/zdr")
        return httpx.Response(200, json={"data": [{"id": "local/new"},
                                                  {"id": "image/only", "architecture": {"output_modalities": ["image"]}}]})

    models = await catalog.models(client_for(serve), GENERIC, KEY)
    assert models["local/new"]["supports_zdr"] is False and models["image/only"]["text_output"] is False
    assert catalog.get_model_metadata(Route(OPENROUTER, "local/new")) is None  # another provider's catalog


@pytest.mark.asyncio
async def test_automatic_ttl_refresh_and_size_limit(monkeypatch):
    count = 0

    def serve(request):
        nonlocal count
        count += 1
        return httpx.Response(200, json={"data": []})

    client = client_for(serve)
    await catalog.models(client, OPENROUTER, KEY)
    assert count == 2
    state().update(last_fetched=0, last_attempt=0)
    await catalog.models(client, OPENROUTER, KEY)
    assert count == 4
    monkeypatch.setattr(catalog, "MAX_CATALOG_BYTES", 2)
    assert await catalog._fetch_catalog_rows(client, f"{OPENROUTER.base_url}/models", "id", KEY) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("responses, expected", [
    ((200, 200), {"reachable": True, "key_valid": True, "error_kind": None}),
    ((200, 401), {"reachable": True, "key_valid": False, "error_kind": "auth"}),
    ((200, 500), {"reachable": True, "key_valid": None, "error_kind": "other"}),
])
async def test_connectivity_check_never_makes_a_paid_call(responses, expected):
    seen = []

    def serve(request):
        seen.append(request.url.path)
        return httpx.Response(responses[len(seen) - 1], json={})

    assert await catalog.check_connectivity(client_for(serve), OPENROUTER, KEY) == expected
    assert seen == ["/api/v1/models", "/api/v1/key"]


@pytest.mark.asyncio
async def test_connectivity_reports_an_unreachable_provider():
    def serve(request):
        raise httpx.ConnectError("no route")

    assert await catalog.check_connectivity(client_for(serve), OPENROUTER, KEY) == {
        "reachable": False, "key_valid": None, "error_kind": "network"}


def test_a_snapshot_older_than_a_cache_clear_lists_and_caches_nothing():
    import asyncio

    from backend import openrouter_client
    from backend.providers import Provider
    provider = Provider("openrouter", "openrouter", "https://openrouter.ai/api/v1")
    calls = []

    async def answer(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"data": [{"id": "a/b"}]})

    async def go():
        snapshot = openrouter_client.generation()  # read with the provider and its old key
        openrouter_client.clear_cache()  # a key change lands meanwhile
        async with httpx.AsyncClient(transport=httpx.MockTransport(streaming(answer))) as client:
            return await openrouter_client.models(client, provider, "old", generation=snapshot)

    assert asyncio.run(go()) is None
    assert calls == [] and not openrouter_client._caches


def test_catalog_status_never_makes_or_drops_a_cache_entry():
    from backend import openrouter_client
    from backend.providers import Provider
    provider = Provider("openrouter", "openrouter", "https://openrouter.ai/api/v1")
    openrouter_client.clear_cache()
    openrouter_client._caches[("openrouter", provider.base_url, b"current")] = {
        "models": {"a/b": {}}, "last_fetched": 1, "last_attempt": 1, "task": None, "error": None}
    status = openrouter_client.catalog_status(provider, "an older key")
    assert status["last_fetched"] is None and status["stale"] is True
    assert list(openrouter_client._caches) == [("openrouter", provider.base_url, b"current")]
    openrouter_client.clear_cache()


def test_zero_retention_counts_only_endpoints_a_private_request_can_be_limited_to():
    # OpenRouter compresses by default at 8,192 tokens or less; a Private request is limited to
    # the larger endpoints and ignores the others (slice 1 section 6.4).
    def row(model, tag, window):
        return {"model_id": model, "tag": tag, "context_length": window}

    found = catalog.zdr_endpoints([
        row("a", "big", 131072), row("a", "small", 8192), row("a", "small-too", None),
        row("b", "only-small", 4096),
        row("c", "deepinfra/turbo", 32768), row("c", "deepinfra", 8192),  # the base slug covers the variant
        row("d", "deepinfra", 32768), row("d", "deepinfra/turbo", 8192),  # and the variant is the base's
        row("e", "big", 32768), row("e", None, 8192),  # an endpoint no request could name or ignore
        row("f", "big", 32768), row("f", "big", 8192),  # the same tag both ways
        row("g", "x", 32768), row("g", "y", 8193),
        row("h", "big", 32768), row("h", " big", 32768),  # a malformed tag, even on a large endpoint
        row("i", "big", 32768), row("i", None, 65536),
    ])
    assert found == {
        "a": {"usable": ["big"], "small": ["small", "small-too"]},
        "b": {"usable": [], "small": ["only-small"]},
        "c": {"usable": [], "small": ["deepinfra"]},
        "d": {"usable": [], "small": ["deepinfra/turbo"]},
        "e": {"usable": [], "small": []},
        "f": {"usable": [], "small": ["big"]},
        "g": {"usable": ["x", "y"], "small": []},
        "h": {"usable": [], "small": []},
        "i": {"usable": [], "small": []},
    }


@pytest.mark.asyncio
async def test_a_model_with_only_small_zero_retention_endpoints_has_no_zero_retention():
    catalog.clear_cache()
    def serve(request):
        if request.url.path.endswith("/zdr"):
            return httpx.Response(200, json={"data": [
                {"model_id": "model/a", "tag": "small", "context_length": 8192},
                {"model_id": "model/b", "tag": "big", "context_length": 8193},
                {"model_id": "model/b", "tag": "small", "context_length": 4096}]})
        return httpx.Response(200, json={"data": [{"id": "model/a"}, {"id": "model/b"}, {"id": "model/c"}]})

    rows = await catalog.models(client_for(serve), OPENROUTER, KEY)
    assert {model: (row["supports_zdr"], row["zdr_endpoints"]) for model, row in rows.items()} == {
        "model/a": (False, {"usable": [], "small": ["small"]}),
        "model/b": (True, {"usable": ["big"], "small": ["small"]}),
        "model/c": (False, {"usable": [], "small": []}),
    }


def gzipped(*members):
    import gzip
    return b"".join(gzip.compress(member) for member in members)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    gzipped(b'{"data": [' + b'{"id": "a"},' * 10 + b'{"id": "b"}' + b" " * (catalog.MAX_CATALOG_BYTES + 10) + b"]}"),
    gzipped(b'{"data": [{"id": "a"}]}', b'{"data": [{"id": "b"}]}'),  # a second member after the first's end
    gzipped(b'{"data": [{"id": "a"}]}')[:-4],  # cut before its trailer
])
async def test_a_catalog_that_expands_past_its_bound_or_carries_more_than_one_gzip_stream_is_refused(body):
    # status.md's follow-up for S1-19: the catalog's answer is decoded here and bounded as decoded
    # bytes, so a small compressed body cannot expand unbounded; the previous catalog is kept.
    answers = [b'{"data": [{"id": "kept"}]}', body]

    def serve(request):
        if request.url.path.endswith("/zdr"):
            return httpx.Response(200, json={"data": []})
        payload = answers.pop(0) if len(answers) > 1 else answers[0]
        gzip_body = payload is body
        return httpx.Response(200, content=payload, headers={"content-encoding": "gzip"} if gzip_body else {})

    client = client_for(serve)
    assert set(await catalog.models(client, OPENROUTER, KEY)) == {"kept"}
    state()["last_attempt"] = 0
    assert set(await catalog.models(client, OPENROUTER, KEY, force=True)) == {"kept"}
    assert catalog.catalog_status(OPENROUTER, KEY)["error"] == "refresh_failed"
    assert len(body) < catalog.MAX_CATALOG_BYTES  # small as sent


@pytest.mark.asyncio
async def test_a_models_endpoint_listing_is_read_bounded_and_cached():
    seen = []

    def serve(request):
        seen.append(request.url.path)
        assert "authorization" not in request.headers  # public metadata: no key goes with it
        return httpx.Response(200, json={"data": {"endpoints": [
            {"tag": "a", "context_length": 8192, "supported_parameters": ["tools"], "pricing": {"prompt": "1"}},
            {"tag": "b", "context_length": "big"}]}})

    client = client_for(serve)
    listing = await catalog.endpoints(client, OPENROUTER, "model/x")
    assert listing == [{"tag": "a", "context_length": 8192, "max_completion_tokens": None,
                        "supported_parameters": ["tools"], "pricing": {"prompt": "1"}},
                       {"tag": "b", "context_length": None, "max_completion_tokens": None,
                        "supported_parameters": None, "pricing": {}}]
    assert await catalog.endpoints(client, OPENROUTER, "model/x") == listing and len(seen) == 1  # cached
    assert seen == ["/api/v1/models/model/x/endpoints"]

    def untagged(request):
        return httpx.Response(200, json={"data": {"endpoints": [{"tag": "a"}, {"context_length": 9}]}})

    assert await catalog.endpoints(client_for(untagged), OPENROUTER, "model/y") is None  # one it cannot name


@pytest.mark.asyncio
async def test_half_a_surrogate_pair_in_the_catalog_or_an_endpoint_listing_is_the_replacement_character():
    # PR 63's Fable recheck (a note outside the PR): the catalog and the endpoint listing were decoded without
    # openrouter.whole_text, so a name holding half a pair (a JSON escape) would fail the models answer while cached
    catalog_body = (b'{"data": [{"id": "new/model", "name": "\\ud83d name", "pricing": {"prompt": "0",'
                    b' "completion": "0"}, "context_length": 32000}]}')
    listing_body = b'{"data": {"endpoints": [{"tag": "a\\ud83d", "pricing": {"prompt": "1"}}]}}'

    def serve(request):
        if request.url.path.endswith("/zdr"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, content=listing_body if request.url.path.endswith("/endpoints") else catalog_body)

    client = client_for(serve)
    models = await catalog.models(client, OPENROUTER, KEY)
    assert models["new/model"]["name"] == "� name"
    [endpoint] = await catalog.endpoints(client, OPENROUTER, "new/model")
    assert endpoint["tag"] == "a�"
