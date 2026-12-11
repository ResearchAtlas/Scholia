"""Drivers for the run-lifecycle contract's shared scenarios (M3 G1b, G1c; tests/test_lifecycle_contract.py): one for
each kind of run, named by its entry's `driver` in tests/lifecycle_contract.py. Each holds its run at a named point with
the existing test doubles only. A model kind at its model reply: a reply MockProvider (scholia_app.py) awaits, and,
where the run needs a paper read, indexed and cited, cited.py's app with S1-16's stand-in helper. Local work (G1c): a
reading in tests/reading_stub.py's child, a request to MockScholarly or MockZotero, the helper's embedding request
(test_search.Remote), its question to the researcher, or an archive's worker thread; each driver's docstring names it.

A driver gives:
- app(path, again=False): the app on path's data folder, an async context manager yielding its client. The first
  launch stores the key (but on test_search's app, which calls no model); a launch again (a graceful restart) keeps
  the driver's keyring, so a run started at launch could call, and answers with a fresh provider, so it counts only
  the requests made since;
- setup(client, owner=None): the project, conversation and records the run works on; owner names the owner a
  scenario will delete, for a driver that sets one up only when it is needed (the agent's memory record);
- start(client) -> run id: starts the run and returns once it is held at its hold point (a model kind: its model
  request has reached the provider);
- answers(provider), for a kind a launch calls again (its entry's restart is rules): gives provider the reply its call
  gets, held until released; start sets it on the app's, and G1d on the provider of the launch after a kill;
- release(): lets the held reply go (a model kind's reporting COST), or answers the held question;
- effect(client, run_id): what the run applied, and what it recorded applying, [] when nothing; `applied` is what
  a success applies, once, and `committed` what it has applied at its hold point (a kind that commits as it goes);
- owners(client) -> {name: Owner}: its declared owners, the records in its scope, and the owner an L3 difference of
  its entry names; `await owner()` deletes one;
- calls(client): the requests of this kind made so far in this launch (a model kind's to the provider; local work's to
  a scholarly source, Zotero, the helper or the model's download source; a reading's children, counted as each is
  started); None for a kind that makes none (merge, the archives), declared so, never counted as a zero;
- changed: None, or changed(client), which changes the run's currency mark (L5);
- holds: the other hold points it offers, which a scenario sets as `hold`: "last" (the run's last request, whose answer
  goes to its write, where its default hold point leaves another request to come) and "published" (an archive's file
  published);
- before_its_write(client, run_id) -> (reached, go), for a kind whose work's answer is applied by a later write: that
  write waits on the writer thread, before it reads anything, until go is set;
- what its entry's differences need: `tightened` (L4), `unrevoked` and `purged` (L3), `restarted` (L2).
L9's holds(client) is a slot for S1-25 and is not built. No pytest API is used here, so a crash child can drive these
(G1d); but the test modules it imports for their doubles (network_guard.py, test_search.py and others) import pytest,
so the child must run where pytest is installed: the project's virtualenv, as the tests do.
"""

import asyncio
import contextlib
import json
import sys
import threading
from pathlib import Path

import synthetic_materials as synthetic
from backend import asks, backups, lookup, materials, memory, reading, references, search, zotero
from backend.db import deletion
from backend.local_helper import EMBEDDING, Config
from cited import ANSWER, Provider, conversation_in, rows, with_papers
from network_guard import allow_command, allow_subprocess
from scholia_app import (FakeKeyring, MockProvider, MockScholarly, MockZotero, crossref_work, events, openalex_work,
                         send, started)
from test_local_helper import PIN, WEIGHTS, Fake
from test_materials import Held, added, project_of
from test_memory import set_project
from test_reference_import import DOI, imported, ris, with_duplicate
from test_search import WAGES, Remote, index_rows, setting, until_offer

COST = 0.0007  # what a held reply reports
QUESTION = "What do minimum wages do to earnings?"
UNCITED = "Minimum wages raise the earnings of low-paid workers."  # an answer that cites nothing
SECOND = "10.5555/scholia.import.002"  # made up, as DOI is: a work only OpenAlex has
NONE = "10.5555/scholia.import.003"  # made up: a work no service has
CANDIDATE = {"type": "decision", "content": "We study minimum wages.", "status": "proposed", "span": "", "replaces": ""}
DELETE = {"project": "/api/projects/{}", "conversation": "/api/conversations/{}", "material": "/api/materials/{}",
          "memory": "/api/memory/{}?version=1"}


class HeldFor(MockScholarly):
    """MockScholarly whose hold, when it is set, keeps waiting only the requests that name `only` (an identifier)."""
    only = None

    async def __call__(self, request):
        if self.only is None or self.only in request.url.path:
            return await super().__call__(request)
        hold, self.hold = self.hold, None  # this one is answered at once: nothing is awaited before it is put back
        try:
            return await super().__call__(request)
        finally:
            self.hold = hold


async def until(condition, timeout=10):
    """Once condition() holds, failing after timeout seconds."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "not reached"
        await asyncio.sleep(0.01)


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
    committed = []  # what its effect holds at its hold point: what a run that commits as it goes has committed by then
    hold, holds = None, ()  # the hold point a scenario asks for, of those the driver offers; None: its default
    before_its_write = answer_read = None
    leaves_a_writer = False
    restarted = 0  # the requests a graceful restart makes once a Stop has ended its run
    tightened = None  # a kind that sends nothing and declares how a tightening changes it: (its record, its effect)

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

    def answers(self, provider):
        provider.title_replies.append(lambda body: self.held(provider.answer("A generated title", cost=COST)))

    async def start(self, client):
        self.answers(self.provider)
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

    def answers(self, provider):
        provider.memory_replies.append(lambda body: self.held(provider.answer(
            json.dumps({"records": [CANDIDATE]}), cost=COST)))

    async def start(self, client):
        self.answers(self.provider)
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

    def answers(self, provider):
        provider.verdicts = lambda body: self.held(provider.answer("1: unsupported", cost=COST))

    async def start(self, client):
        self.answers(self.provider)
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


# Local work (M3 G1c): each held at a named point with the existing doubles, its requests counted where it makes any.


class Asked:
    """A run held at its question to the researcher (with an `option` and, once started, `client` and `run_id`):
    released, the question it has open is answered `option` through the API, again once a tightening has had it asked
    anew, until the answer is taken or refused as closed, or the run is held no more; replied() says whether it was
    taken."""

    def release(self):
        client, run_id = self.client, self.run_id

        async def answering():
            while client.state["harness"].registry.is_active(run_id):
                ask, answer = await asyncio.to_thread(client.state["db"].read, lambda conn: asks.asked(conn, run_id))
                if ask is not None and answer is None:
                    response = await client.post(f"/api/runs/{run_id}/asks/{ask['ask_id']}",
                                                 json={"option": self.option})
                    if response.status_code == 200 or response.json().get("code") == "ask_closed":
                        return response.status_code == 200
                await asyncio.sleep(0.01)
            return False
        self.answering = asyncio.ensure_future(answering())

    async def replied(self):
        """Whether its answer was taken, once it is taken or refused (a run revoked only in its record then waits on its
        question for the stop to reach it)."""
        return await self.answering


class Local(Driver):
    """On scholia_app.started's app, its reading child tests/reading_stub.py's `hold` (test_materials.Held): each
    reading holds in its child, which checks for a stop as it waits, until released; the readings this launch starts
    are counted as each child is started (`started`). Lookups and Zotero's requests are paced and retried at once, as
    their tests have them, and lookups and merges look at their papers' readings, their answers and their projects'
    policy every 10 ms."""

    @contextlib.asynccontextmanager
    async def app(self, path, again=False):
        self.reads, self.started, self.restore = Held(path / "held"), 0, []
        self.reads.folder.mkdir(exist_ok=True)
        command = [sys.executable, str(Path(__file__).with_name("reading_stub.py")), "hold", str(self.reads.folder)]

        def starting():  # each reading's child is started with its command
            self.started += 1
            return command
        real = (reading.command, lookup.SPACING, lookup.RETRIES, zotero.RETRIES, materials.WAIT_SECONDS,
                references.POLICY_SECONDS)
        reading.command = starting
        lookup.SPACING, lookup.RETRIES = {source: 0.0 for source in lookup.SPACING}, (0.01, 0.02)
        zotero.RETRIES = (0.01, 0.02)
        materials.WAIT_SECONDS = references.POLICY_SECONDS = 0.01
        try:
            with allow_command(*command):
                async with started(path / "data", self.provider(), keyring=self.keyring, setup=not again) as client:
                    yield client
        finally:
            (reading.command, lookup.SPACING, lookup.RETRIES, zotero.RETRIES, materials.WAIT_SECONDS,
             references.POLICY_SECONDS) = real
            for owner, name, value in reversed(self.restore):
                setattr(owner, name, value)

    def paused(self, owner, name, when):
        """owner.name made to wait, on the thread that calls it, before it runs, when when(*its arguments) holds, until
        go is set: (reached, go). Put back as the app closes."""
        reached, go, real = threading.Event(), threading.Event(), getattr(owner, name)

        def waiting(*args, **kwargs):
            if when(*args):
                reached.set()
                assert go.wait(10), f"{name} was never let go"
            return real(*args, **kwargs)
        setattr(owner, name, waiting)
        self.restore.append((owner, name, real))
        return reached, go

    def finished_locally(self, client, run_id):
        """before_its_write for a kind whose effect its terminal write applies (Harness._finish_local)."""
        return self.paused(client.state["harness"], "_finish_local",
                           lambda conn, active, *rest: active.run_id == run_id)

    def provider(self):
        return MockProvider()

    async def setup(self, client, owner=None):
        self.project = await project_of(client)


class Reading(Local):
    """A paper's reading, from adding its file, held in its child (its hold point). The file is Markdown that names no
    identifier, so its lookup sends nothing. Its effect is the reading of the file and whether it has passages; a
    reading that commits also records the project's index run and the search model's offer (search.queued)."""
    workflow, applied = "extract", [("complete", 1)]
    NOTES = ("notes.md", synthetic.paper_markdown(arxiv=""))
    before_its_write = Local.finished_locally

    async def start(self, client):
        [paper] = (await added(client, self.project, self.NOTES))["materials"]
        self.paper = paper["id"]
        assert await asyncio.to_thread(self.reads.wait, 10, len(self.reads.held()) + 1), "the reading never held"
        [(self.file,)] = await rows(client, "SELECT file_sha256 FROM material_versions WHERE id = ?",
                                    paper["version_id"])
        return paper["run_id"]

    def release(self):
        self.reads.set()

    async def effect(self, client, run_id):
        return await rows(client, "SELECT status, (SELECT count(*) FROM passages WHERE extraction_id = e.id) > 0"
                                  " FROM extractions e WHERE file_sha256 = ?", self.file)

    def owners(self, client):
        return {"project": Owner(client, "project", self.project), "paper": Owner(client, "material", self.paper)}

    def calls(self, client):
        """The readings started in this launch: a reading sends nothing, and starts its one child, so this counts a
        child started again (by a kick, a restart or a retry), never a request after its own."""
        return self.started


class Lookup(Local):
    """The identifier lookup of a paper imported from a reference file (a RIS record naming a DOI, so no file is read
    first). OpenAlex, asked first, has no record of it, and Crossref has one: held at OpenAlex's request, Crossref's
    still to come (MockScholarly's hold), or, with the `last` hold, at Crossref's, whose answer goes to the lookup's
    write. With the `committed` hold (G1d: a lookup commits as it goes), the file names SECOND first, which OpenAlex
    has, then NONE, which no service has: the first paper resolves and commits, the second is not found (two
    requests) and commits, and the run is held at Crossref's request for the third paper, this driver's DOI, once
    OpenAlex has none of it. A paper not found has nothing on its row, so only the run's own record says it was
    answered. Its effect is where each of its papers resolved and the resolved steps recorded for it, then the run's
    resolved steps in all, and its not found steps where it has any."""
    workflow, holds = "lookup", ("last", "committed")
    FIRST = [("openalex:W0000000001", 1)]  # the committed hold's first paper, its key from openalex_work's id
    # Its DOI's requests (G1d: what a launch after a kill at the hold point asks again, by service and path)
    ASKED = [("api.openalex.org", f"/works/doi:{DOI}"), ("api.crossref.org", f"/works/{DOI}")]

    @property
    def committed(self):
        return [*self.FIRST, ("resolved", 1), ("not_found", 1)] if self.hold == "committed" else []

    @property
    def applied(self):
        first = self.FIRST if self.hold == "committed" else []
        return [(f"doi:{DOI}", 1), *first, ("resolved", 1 + len(first)), *([("not_found", 1)] if first else [])]

    def provider(self):
        return MockProvider(scholarly=HeldFor(openalex={SECOND: openalex_work(SECOND, "A First Resolved Title")},
                                              crossref={DOI: crossref_work(DOI, "A Resolved Title")}))

    async def start(self, client):
        self.scholarly = client.provider.scholarly
        host = "api.openalex.org" if self.hold is None else "api.crossref.org"
        self.scholarly.hold, self.scholarly.held = asyncio.Event(), {host}
        records = [("A First Paper", f"DO  - {SECOND}\n"), ("A Paper No Service Has", f"DO  - {NONE}\n")] \
            if self.hold == "committed" else []
        if records:  # the papers before this driver's are answered and committed: only its own requests hold
            self.scholarly.only = DOI
        result = await imported(client, self.project, ris(*records, ("An Imported Paper", f"DO  - {DOI}\n")))
        *_, self.paper = self.papers = result["imported"]
        await until(lambda: any(at == host and DOI in path for at, path, _ in self.scholarly.requests))
        return result["lookup_run_id"]

    def release(self):
        self.scholarly.hold.set()

    async def effect(self, client, run_id):
        papers = await rows(client, "SELECT source_key, (SELECT count(*) FROM run_events WHERE run_id = ? AND type ="
                                    " 'step_finished' AND json_extract(data, '$.outcome') = 'resolved'"
                                    " AND json_extract(data, '$.material_id') = m.id) FROM materials m"
                                    " WHERE id IN (SELECT value FROM json_each(?)) AND source_key IS NOT NULL"
                                    " ORDER BY source_key", run_id, json.dumps(self.papers))
        [(resolved, missing)] = await rows(
            client, "SELECT count(*) FILTER (WHERE json_extract(data, '$.outcome') = 'resolved'), count(*) FILTER ("
                    "WHERE json_extract(data, '$.outcome') = 'not_found') FROM run_events WHERE run_id = ?"
                    " AND type = 'step_finished'", run_id)
        return papers + ([("resolved", resolved)] if resolved else []) + ([("not_found", missing)] if missing else [])

    def owners(self, client):
        return {"project": Owner(client, "project", self.project), "paper": Owner(client, "material", self.paper)}

    def calls(self, client):
        return len(client.provider.scholarly.requests)

    def before_its_write(self, client, run_id):
        """Its write of an identifier's outcome (materials._apply)."""
        return self.paused(materials, "_apply", lambda conn, run, *rest: run == run_id)


class Merge(Asked, Local):
    """A reference file's record that duplicates a paper imported before it (test_reference_import.with_duplicate), held
    at the merge's question until released, when it is answered Merge. Its effect is what the merge filled in the
    paper, with how many times its question was asked; it sends nothing, so it makes no request."""
    workflow, option, applied = "merge", "merge", [('["abstract"]', 1)]
    tightened = ([("succeeded", None)], None, [('["abstract"]', 2)])  # its question asked again under the new policy
    calls, before_its_write = None, Local.finished_locally

    async def start(self, client):
        self.paper, ask = await with_duplicate(client, self.project)
        self.client, self.run_id = client, ask["run_id"]
        return self.run_id

    async def effect(self, client, run_id):
        return await rows(client, "SELECT merge_filled, (SELECT count(*) FROM run_events WHERE run_id = ? AND type ="
                                  " 'ask') FROM materials WHERE id = ? AND merge_filled IS NOT NULL",
                          run_id, self.paper)

    def owners(self, client):
        return {"project": Owner(client, "project", self.project), "paper": Owner(client, "material", self.paper)}


class ZoteroImport(Local):
    """An import of two of Zotero's items (MockZotero's, made up, with no file and no identifier, so it reads and looks
    up nothing), held once the first item's paper has committed (its hold point follows its first commit) at the second
    item's first request, its attachments' still to come (MockZotero's hold), or, with the `last` hold, at that last
    request, whose answer goes to the item's commit. Its effect is the project's papers from Zotero."""
    workflow, KEYS, holds = "zotero_import", ("AAAA2222", "BBBB3333"), ("last",)
    committed = [("users/0/items/AAAA2222",)]
    applied = [("users/0/items/AAAA2222",), ("users/0/items/BBBB3333",)]

    def provider(self):
        self.zotero = MockZotero()
        for key in self.KEYS:
            self.zotero.item(key, f"An Item {key}")
        return MockProvider(zotero=self.zotero)

    async def start(self, client):
        self.zotero.hold = asyncio.Event()
        self.zotero.held = f"items/{self.KEYS[1]}/children" if self.hold == "last" else f"items/{self.KEYS[1]}?"
        response = await client.post(f"/api/projects/{self.project}/materials/import-zotero",
                                     json={"library": "users/0", "items": list(self.KEYS)})
        assert response.status_code == 201, response.text
        await asyncio.wait_for(self.zotero.started.wait(), 10)
        [(self.paper,)] = await rows(client, "SELECT id FROM materials WHERE source = 'zotero'")
        return response.json()["run_id"]

    def release(self):
        self.zotero.hold.set()

    async def effect(self, client, run_id):
        return await rows(client, "SELECT source_key FROM materials WHERE project_id = ? AND source = 'zotero'"
                                  " ORDER BY source_key", self.project)

    def owners(self, client):
        """Its project, and the paper it made of its first item (a Zotero paper of one of its items)."""
        return {"project": Owner(client, "project", self.project), "paper": Owner(client, "material", self.paper)}

    def calls(self, client):
        return len(self.zotero.requests)

    def before_its_write(self, client, run_id):
        """The second item's commit (zotero._commit)."""
        return self.paused(zotero, "_commit", lambda conn, ids, harness, active, project, inputs, key, *rest:
                           key == self.KEYS[1])


class Helped(Driver):
    """On test_search's app: S1-16's stand-in helper, its HTTP side and the model's download source answered by a
    test_search.Remote of each launch's own (so its requests are counted from the launch), embedding one passage a
    request, with the search model in place when `installed`; offers look at their answer every 10 ms."""
    installed = True

    @contextlib.asynccontextmanager
    async def app(self, path, again=False):
        data = path / "data"
        weights = data / "models" / EMBEDDING / PIN["file"]
        if not again:
            if self.installed:
                weights.parent.mkdir(parents=True)
                weights.write_bytes(WEIGHTS)
            self.fake = Fake(path / "bundle")
        self.remote, real = Remote(self.fake), search.WAIT_SECONDS
        search.WAIT_SECONDS = 0.01
        try:
            with allow_subprocess(str(self.fake.binary)):
                async with started(data, self.remote, keyring=self.keyring, setup=False,
                                   helper=Config(binary=self.fake.binary, models={EMBEDDING: PIN})) as client:
                    if not again:
                        await setting(client, "retrieval.embedding_batch", 1)
                    yield client
        finally:
            search.WAIT_SECONDS = real

    async def setup(self, client, owner=None):
        self.project = await project_of(client)


class Index(Helped):
    """A project's index run, from a paper read for real (test_search.WAGES, four passages), held at its second
    embedding request (test_search.Remote's hold), once the first passage's embedding has committed (its hold point
    follows its first commit). Its effect is how many of its project's passages are embedded."""
    workflow, committed, applied = "index", [1], [4]
    restarted = 3  # after a Stop, the launch asks a fresh run of its project for the passages it left (open_index)
    unrevoked = (True, True, [("succeeded", None)], [], 0)  # its paper deleted: nothing of it kept, nothing more sent

    async def start(self, client):
        self.remote.hold, self.remote.free = asyncio.Event(), 1
        [paper] = (await added(client, self.project, WAGES))["materials"]
        self.paper = paper["id"]
        await asyncio.wait_for(self.remote.reached.wait(), 10)
        [(run_id,)] = await rows(client, "SELECT id FROM runs WHERE workflow = 'index' AND status = 'running'")
        return run_id

    def release(self):
        self.remote.hold.set()

    async def effect(self, client, run_id):
        embedded = sum(1 for row in await index_rows(client, self.project) if row[3])
        return [embedded] if embedded else []

    def owners(self, client):
        return {"project": Owner(client, "project", self.project), "paper": Owner(client, "material", self.paper)}

    def calls(self, client):
        return len(self.remote.indexing)


class Offer(Asked, Helped):
    """The search model's offer, raised at its project's first paper (test_search.WAGES, read for real) while the model
    is not in place, held at its question until released, when the researcher answers it Hugging Face. Its effect is
    the download it recorded starting, which then asks the model's source (Remote.sources, its requests)."""
    workflow, installed, option, applied = "model_offer", False, "huggingface", [("huggingface",)]

    async def start(self, client):
        [paper] = (await added(client, self.project, WAGES))["materials"]
        self.paper = paper["id"]
        [ask] = await until_offer(client, self.project)
        self.client, self.run_id = client, ask["run_id"]
        return self.run_id

    async def effect(self, client, run_id):
        return await rows(client, "SELECT json_extract(data, '$.download') FROM run_events WHERE run_id = ?"
                                  " AND type = 'step_started'", run_id)

    def answer_read(self, client, run_id):
        """The run's read of its question once that read finds the answer taken waits, on its worker thread, before it
        returns, until go is set: (reached, go), as the offer reads its answer (search._offer_run)."""
        db = client.state["db"]
        reached, go, real = threading.Event(), threading.Event(), db.read

        def read(fn):
            found = real(fn)
            if fn.__qualname__.startswith("_offer_run.") and "asked" in fn.__code__.co_names and found[1] is not None:
                reached.set()
                assert go.wait(10), "the offer's read was never let go"
            return found
        db.read = read
        return reached, go

    def owners(self, client):
        return {"project": Owner(client, "project", self.project)}

    def calls(self, client):
        return len(self.remote.sources)


class Archive(Local):
    """An archive written without a passphrase to a folder of its own, held on its worker thread inside its write, its
    file made under its temporary name and its first entry written (backups._write_zip's progress), or, with the
    `published` hold, once its file is published (backups._publish), until released or asked to stop (its own stop():
    a Cancel, a revocation or the app closing). Its effect is the files in its folder, by their suffix (effect); it
    makes no request."""
    applied, holds, calls = [".zip"], ("published",), None
    leaves_a_writer = True  # a tightening stops it as it opens its next entry (test_lifecycle_contract.collected_here)
    # written without a passphrase: stopped, its file removed, its reason said (Archives)
    tightened = ([("failed", None)], "passphrase_required", [])

    @contextlib.asynccontextmanager
    async def app(self, path, again=False):
        self.destination = path / "chosen"
        self.destination.mkdir(exist_ok=True)
        self.reached, self.go, self.stop = threading.Event(), threading.Event(), None
        real = backups._write_zip, backups._publish

        def writing(*args, stop, progress=None, **options):
            self.stop = stop

            def counting(done, total):  # before each entry: its file made, the first entry written
                if done == 1 and self.hold is None:
                    self.held()
                if progress is not None:
                    progress(done, total)
            return real[0](*args, stop=stop, progress=counting, **options)

        def publishing(tmp, final):
            real[1](tmp, final)
            if self.hold == "published":
                self.held()
        backups._write_zip, backups._publish = writing, publishing
        try:
            async with super().app(path, again) as client:
                yield client
        finally:
            backups._write_zip, backups._publish = real

    def held(self):
        self.reached.set()
        while not self.go.wait(0.01) and not self.stop():
            pass

    async def start(self, client):
        response = await client.post(self.path(), json={"destination": str(self.destination)})
        assert response.status_code == 202, response.text
        assert await asyncio.to_thread(self.reached.wait, 10), "the archive never held"
        return response.json()["run_id"]

    def release(self):
        self.go.set()

    async def effect(self, client, run_id):
        """The files in its folder, by suffix: while it is held, its temporary file is its write under way, not counted;
        once it has ended, any file left is."""
        under_way = client.state["harness"].registry.is_active(run_id)
        return sorted(path.suffix for path in self.destination.iterdir() if not (under_way and path.suffix == ".tmp"))


class FullBackup(Archive):
    """A full backup, a run of the General project, which deletion refuses; a tightening of any project stops it, here
    of a project of the driver's own."""
    workflow = "full_backup"
    unrevoked = (True, False, [("succeeded", None)], [".zip"], None)  # General is not deleted: it goes on

    async def setup(self, client, owner=None):
        await super().setup(client, owner)
        [(self.general,)] = await rows(client, "SELECT id FROM projects WHERE kind = 'general'")

    def path(self):
        return "/api/backups/full"

    def owners(self, client):
        return {"project": Owner(client, "project", self.general)}


class ProjectExport(Archive):
    """An export of the driver's project."""
    workflow = "project_export"
    unrevoked = (False, True, [], [".zip"], None)  # its project's deletion waits for it to end with its file, then goes
    purged = (True, True, [], [], None)  # Delete everywhere: revoked at once, its file removed, and it goes

    def path(self):
        return f"/api/projects/{self.project}/export"

    def owners(self, client):
        return {"project": Owner(client, "project", self.project)}
