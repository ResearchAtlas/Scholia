"""Drivers for the run-lifecycle contract's shared scenarios (M3 G1b, tests/test_lifecycle_contract.py): one for each
kind of run they cover, named by its entry's `driver` in tests/lifecycle_contract.py. Each holds its run at the model
reply with the existing test doubles only: a reply MockProvider (scholia_app.py) awaits, and, where the run needs a
paper read, indexed and cited, cited.py's app with S1-16's stand-in helper.

A driver gives:
- app(path, again=False): the app on path's data folder, an async context manager yielding its client. The first
  launch stores the key; a launch again (a graceful restart) keeps the driver's keyring, so a run started at launch
  could call, and answers with a fresh provider, so it counts only the requests made since;
- setup(client, owner=None): the project, conversation and records the run works on; owner names the owner a
  scenario will delete, for a driver that sets one up only when it is needed (the agent's memory record);
- start(client) -> run id: starts the run and returns once its model request has reached the provider, held there;
- release(): lets the held reply go, reporting COST;
- effect(client, run_id): what the run applied, and what it recorded applying, [] when nothing; `applied` is what
  a success applies, once;
- owners(client) -> {name: Owner}: its declared owners and the records in its scope; `await owner()` deletes one;
- calls(client): the model requests of this kind made so far;
- changed: None, or changed(client), which changes the run's currency mark (L5).
L9's holds(client) is a slot for S1-25 and is not built. No pytest API is used here, so a crash child can drive these
(G1d); but the test modules it imports for their doubles (network_guard.py, test_search.py and others) import pytest,
so the child must run where pytest is installed: the project's virtualenv, as the tests do.
"""

import asyncio
import contextlib
import json

from backend import memory
from backend.db import deletion
from backend.local_helper import EMBEDDING, Config
from cited import ANSWER, Provider, conversation_in, rows, with_papers
from network_guard import allow_subprocess
from scholia_app import FakeKeyring, MockProvider, events, send, started
from test_local_helper import PIN, WEIGHTS, Fake
from test_materials import project_of
from test_memory import set_project
from test_search import WAGES, Remote

COST = 0.0007  # what a held reply reports
QUESTION = "What do minimum wages do to earnings?"
UNCITED = "Minimum wages raise the earnings of low-paid workers."  # an answer that cites nothing
CANDIDATE = {"type": "decision", "content": "We study minimum wages.", "status": "proposed", "span": "", "replaces": ""}
DELETE = {"project": "/api/projects/{}", "conversation": "/api/conversations/{}", "material": "/api/materials/{}",
          "memory": "/api/memory/{}?version=1"}


class Owner:
    """A record a run belongs to or works on: `await owner()` deletes it through the API, as the researcher does;
    `await owner(revoke=False)` in the record alone (backend/db/deletion.py), as a deletion whose stop has not yet
    reached the run, returning the ids of the runs it revoked."""

    def __init__(self, client, kind, object_id):
        self.client, self.kind, self.object_id = client, kind, object_id

    async def __call__(self, revoke=True):
        if not revoke:
            return await asyncio.to_thread(deletion.delete, self.client.state["db"], self.client.state["content"],
                                           self.kind, self.object_id)
        response = await self.client.delete(DELETE[self.kind].format(self.object_id))
        assert response.status_code == 200, response.text


class Driver:
    workflow = None  # its runs' workflow
    changed = None

    def __init__(self):
        self.keyring, self.entered, self.free = FakeKeyring(), asyncio.Event(), asyncio.Event()

    async def held(self, reply):
        """A held reply: its request has reached the provider; it answers once released."""
        self.entered.set()
        await self.free.wait()
        return reply

    def release(self):
        self.free.set()

    async def reached(self, client):
        """The run's id, once its request is held."""
        await asyncio.wait_for(self.entered.wait(), 10)
        [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE workflow = ?", self.workflow)
        return run_id


class Cited(Driver):
    """On cited.cited's app (the stand-in helper; a paper read, indexed and embedded), keeping the driver's keyring and
    stand-in across a restart."""

    @contextlib.asynccontextmanager
    async def app(self, path, again=False):
        self.provider = Provider()
        data = path / "data"
        weights = data / "models" / EMBEDDING / PIN["file"]
        if not weights.exists():
            weights.parent.mkdir(parents=True)
            weights.write_bytes(WEIGHTS)
        if not again:
            self.fake = Fake(path / "bundle")
            self.remote = Remote(self.fake)

        async def transport(request):
            return await (self.remote(request) if request.url.host == "127.0.0.1" else self.provider(request))

        with allow_subprocess(str(self.fake.binary)):
            async with started(data, transport, keyring=self.keyring, setup=not again,
                               helper=Config(binary=self.fake.binary, models={EMBEDDING: PIN})) as client:
                client.remote, client.provider = self.remote, self.provider
                yield client

    async def papered(self, client, memory_on):
        """A project holding one paper, and a titled conversation in it, so its turns queue no title run."""
        self.project, [self.paper] = await with_papers(client, WAGES)
        if not memory_on:  # its turns queue no extraction
            await set_project(client, self.project, {"memory.enabled": False})
        self.conversation = await conversation_in(client, self.project)

    async def remembered(self, client):
        """A memory record of the project, which a turn recalls and an extraction is shown."""
        self.record = await asyncio.to_thread(client.state["db"].write, lambda conn: memory.write(
            conn, project_id=self.project, scope="project", kind="decision", content="We use interviews.",
            status="confirmed", sources=[("researcher", "views")]))


class Agent(Cited):
    """A turn, held at its answer's call; its request carries the paper (its evidence). Memory is on in its project
    only for its memory owner, a record the turn recalls, so no other scenario's answer commits an extraction run.
    `answer` cites the paper, so a judge call follows it; a scenario may set UNCITED, which calls none."""
    workflow, answer, record = "agent", ANSWER, None

    @property
    def applied(self):
        return [(self.answer, self.answer.count("[S1.1]")), ("shown", self.answer)]

    async def setup(self, client, owner=None):
        await self.papered(client, memory_on=owner == "memory")
        if owner == "memory":
            await self.remembered(client)

    async def start(self, client):
        self.provider.answer_text = lambda body: self.held(self.provider.answer(self.answer, cost=COST))
        self.stream = asyncio.create_task(client.post(f"/api/conversations/{self.conversation}/message/stream",
                                                      json={"content": QUESTION}))
        return await self.reached(client)

    async def effect(self, client, run_id):
        """The answer the turn saved, its citations counted, and, once it has ended, each answer its stream showed."""
        saved = await rows(client, "SELECT json_extract(answer, '$.text'), (SELECT count(*) FROM citations"
                                   " WHERE owner_kind = 'answer' AND owner_id = run_id) FROM turns"
                                   " WHERE run_id = ? AND result_saved = 1", run_id)
        if client.state["harness"].registry.is_active(run_id):
            return saved
        return saved + [("shown", event["content"]) for event in events(await self.stream)
                        if event["type"] == "chat_response"]

    def owners(self, client):
        return {"project": Owner(client, "project", self.project),
                "conversation": Owner(client, "conversation", self.conversation),
                "paper": Owner(client, "material", self.paper),
                "memory": Owner(client, "memory", self.record)}

    def calls(self, client):
        return len(client.provider.chats) - len(client.provider.titles) - len(client.provider.extractions)


class Title(Driver):
    """A title run, held at its call; its conversation's turn queues no extraction."""
    workflow, applied = "title", [("A generated title", 1)]

    @contextlib.asynccontextmanager
    async def app(self, path, again=False):
        self.provider = MockProvider()
        async with started(path / "data", self.provider, keyring=self.keyring, setup=not again) as client:
            yield client

    async def setup(self, client, owner=None):
        self.project = await project_of(client)
        await set_project(client, self.project, {"memory.enabled": False})
        self.conversation = (await client.post("/api/conversations", json={"project_id": self.project})).json()["id"]

    async def start(self, client):
        self.provider.title_replies.append(lambda body: self.held(self.provider.answer("A generated title", cost=COST)))
        await send(client, self.conversation)
        return await self.reached(client)

    async def effect(self, client, run_id):
        return await rows(client, "SELECT title, title_rev FROM conversations WHERE id = ? AND title_source = 'generated'",
                          self.conversation)

    def owners(self, client):
        return {"project": Owner(client, "project", self.project),
                "source_turn": Owner(client, "conversation", self.conversation)}  # a turn goes with its conversation

    def calls(self, client):
        return len(client.provider.titles)

    async def changed(self, client):
        """The researcher renames the conversation (title_rev)."""
        response = await client.put(f"/api/conversations/{self.conversation}", json={"title": "Renamed by me"})
        assert response.status_code == 200, response.text


class Memory(Cited):
    """An extraction, held at its call; its request carries the answer's paper and the memory record, as related."""
    workflow = "memory"
    applied = [(CANDIDATE["content"], "proposed"),
               {"confirmed": 0, "inferred": 0, "proposed": 1, "replaced": 0, "duplicates": 0}]

    async def setup(self, client, owner=None):
        await self.papered(client, memory_on=True)
        await self.remembered(client)

    async def start(self, client):
        self.provider.memory_replies.append(lambda body: self.held(self.provider.answer(
            json.dumps({"records": [CANDIDATE]}), cost=COST)))
        await send(client, self.conversation, QUESTION)
        return await self.reached(client)

    async def effect(self, client, run_id):
        """The record written, and what each memory_proposed event of the run counts (a second application of the same
        reply writes no record, but counts it a duplicate)."""
        written = await rows(client, "SELECT content, status FROM memory_records WHERE content = ?", CANDIDATE["content"])
        return written + [json.loads(data)["counts"] for (data,) in await rows(
            client, "SELECT data FROM run_events WHERE run_id = ? AND type = 'memory_proposed'", run_id)]

    def owners(self, client):
        return {"project": Owner(client, "project", self.project),
                "source_turn": Owner(client, "conversation", self.conversation),
                "paper": Owner(client, "material", self.paper),
                "memory": Owner(client, "memory", self.record)}

    def calls(self, client):
        return len(client.provider.extractions)


class CitationCheck(Cited):
    """A support check of an answer's citation (POST /api/citations/check), held at its judge's call."""
    workflow = "citation_check"

    async def setup(self, client, owner=None):
        await self.papered(client, memory_on=False)
        self.turn = (await send(client, self.conversation, QUESTION))[0]["run_id"]
        [(self.citation,)] = await rows(client, "SELECT id FROM citations WHERE owner_id = ?", self.turn)
        self.applied = [(self.citation, "unsupported")]  # the answer's own check found it supported

    async def start(self, client):
        self.provider.verdicts = lambda body: self.held(self.provider.answer("1: unsupported", cost=COST))
        response = await client.post("/api/citations/check", json={"run_id": self.turn})
        assert response.status_code == 202, response.text
        return await self.reached(client)

    async def effect(self, client, run_id):
        return await rows(client, "SELECT id, support FROM citations WHERE id = ? AND support = 'unsupported'",
                          self.citation)

    def owners(self, client):
        return {"project": Owner(client, "project", self.project),
                "source_turn": Owner(client, "conversation", self.conversation),
                "paper": Owner(client, "material", self.paper)}

    def calls(self, client):
        return len(client.provider.judged)

    async def changed(self, client):
        """The citation's sentence is no longer the one the check was given (its hash is in the run's pairs)."""
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE citations SET context = json_set(context, '$.sentence', 'Another sentence [S1.1].') WHERE id = ?",
            (self.citation,)))
