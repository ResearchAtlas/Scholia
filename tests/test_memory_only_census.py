"""What the process keeps about a run only in memory, each fact declared with what becomes of it at a crash (M3 G1g).

The app's record is one SQLite database; the process also keeps facts about its runs that no record holds, and such a
fact is lost with whatever holds it. This census reads backend/runs.py: every field of ActiveRun, every attribute
Registry and Harness store on themselves, and every attribute any module under backend/ stores through a name other
code reaches them by (THROUGH: `harness.readings = ...`, `self.registry.closed = ...`, `active.progress = ...` in a
workflow's handler). Each must be declared exactly once here, in FACTS (MEMORY, with the researcher's requested Cancel
kept apart in REQUESTED_CANCEL) or in LEFT_OUT. A fact the source has and this file does not fails the census, naming
it; so does a declaration the source no longer has.

A fact is about a run when it holds something about a run, a turn, a conversation or a project's work in progress for
longer than one call. LEFT_OUT holds the rest, each with why: the app's wiring, set once at its start; the handlers
registered at each start; locks and wake-ups; and the harness's own lifecycle flags.

Each fact says what it holds, who writes it, and what becomes of it when the process ends without warning, one of
CRASH. One rebuilt or not needed names the code that makes it so ("path:Qualified.name"), each checked to exist; where
one line of that code shows the claim, that text (its anchor) is checked to be in the first code named. One lost where
a researcher can tell names the decision or the planned change that covers it; one nothing covers yet is in UNCOVERED,
so a new one fails until it is decided.

ELSEWHERE is a hand list of the state about a run that modules other than runs.py keep in memory: each entry is checked
to name something its module still binds, and its claims as above, but a new one there is not found by reading. Judged
not to be about a run: the database's and the content store's own state; the search index file's own state, but for
the two entries here; the outbound gate's revocation counts, which order requests against a revocation the record
holds; the provider listings, negotiated fields and salts the process caches; the lookups' pacing; the restore,
maintenance and limited state; and the local helpers' processes.

What it cannot see: an attribute stored through any other name (`held.task`) or with setattr; a run's working state in
its task's frames (locals, closures, agent.Turn), which every run loses with its task as tests/lifecycle_contract.py's
`restart` declares; and whether an anchor still means what its declaration says, only that its text is there.
"""

import ast
import dataclasses
import functools
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = {str(path.relative_to(ROOT / "backend")): path.read_text()
           for path in sorted((ROOT / "backend").rglob("*.py"))}

REBUILT = "rebuilt from the record at the next launch"
NOT_NEEDED = "not needed after a restart"
LOST_UNSEEN = "lost, and nothing a researcher was told depends on it"
LOST_SEEN = "lost, and a researcher can tell"
CRASH = (REBUILT, NOT_NEEDED, LOST_UNSEEN, LOST_SEEN)


@dataclasses.dataclass(frozen=True)
class Fact:
    holds: str
    writers: str
    crash: str  # what becomes of it when the process ends without warning: one of CRASH
    why: str  # how the code named makes that so, why nothing a researcher was told depends on it, or what they see
    code: tuple = ()  # "path:Qualified.name" of the code that makes it so: needed when rebuilt or not needed
    anchor: str = ""  # text the first code named holds, which shows the claim
    covered: str = ""  # lost and seen: the decision ("decided: ...") or planned change ("planned: ...") that covers it


_KICK = "backend/runs.py:Harness.kick_background"
_HELD_AGAIN = "kind = 'background' AND status = 'running'"  # the kick holds every background run recorded running
_RECOVER = "backend/runs.py:Harness.recover"
_TURNS_END = "kind IN ('turn', 'child')"  # recovery ends every turn left running, never to be held again
_INDEX_RUNS = "backend/search.py:open_index"
_MADE = "Registry.claim_turn, Registry.add_background, Registry.hand_over"

# Keyword arguments: a second entry under one name does not compile.
MEMORY = dict(
    ActiveRun=dict(
        run_id=Fact("the run it holds (runs.id)", _MADE, REBUILT,
                    "a background run recorded running is held again; a turn left running is ended",
                    (_KICK, _RECOVER), _HELD_AGAIN),
        kind=Fact('"turn" or "background", as runs.kind says', _MADE, REBUILT,
                  "a background run recorded running is held again; a turn left running is ended", (_KICK, _RECOVER),
                  _HELD_AGAIN),
        conversation_id=Fact("a turn's conversation, which it claims (Registry.turns)", "Registry.claim_turn",
                             NOT_NEEDED, "every turn left running ends interrupted, so none claims its conversation",
                             (_RECOVER,), _TURNS_END),
        admitted=Fact("when a turn's admission finished, so a claim whose response never started is released",
                      "Harness._admit", NOT_NEEDED, "every turn left running ends interrupted", (_RECOVER,),
                      _TURNS_END),
        task=Fact("the task that runs it", "Harness.events, kick_background, start_again, start_local,"
                  " record_background, start_follows, _background", NOT_NEEDED,
                  "a background run gets a new task as it is held again; a turn left running is ended",
                  (_KICK, _RECOVER), "asyncio.create_task(self._background(active))"),
        started=Fact("whether its task has begun", "Harness._turn, Harness._background", NOT_NEEDED,
                     "a background run gets a new task as it is held again; a turn left running is ended",
                     (_KICK, _RECOVER), "asyncio.create_task(self._background(active))"),
        events=Fact("a turn's stream events not yet read", "Harness._turn, _ended, steer, _say; backend/app.py's"
                    " queue route", NOT_NEEDED,
                    "the stream ends with the process; what it said is in the record (each step's events, the answer"
                    " once committed), which the conversation is read from, and the turn ends interrupted",
                    (_RECOVER,), _TURNS_END),
        wanted=Fact("that a turn's stream asked for its next event", "Harness.events, Harness._turn", NOT_NEEDED,
                    "the stream ends with the process, and the turn ends interrupted", (_RECOVER,), _TURNS_END),
        context=Fact("what an admitted turn needs to run (its route, key, request, history), or what local work holds"
                     " in memory only (a full backup's or an export's passphrase)",
                     "Harness._admit, continue_turn and a turn's steps; Harness.start_local", NOT_NEEDED,
                     "a full backup or an export ends interrupted at its next start without it; a turn left running"
                     " ends interrupted, and Continue admits a new one from the conversation as it is then",
                     ("backend/backups.py:register", _RECOVER), "if active.context is None:"),
        call=Fact("the model call admitted last (its reservation and attempts), until it is settled",
                  "Harness._reserve, _background_call, _extraction_call; cleared by Harness._call", REBUILT,
                  "recovery records each attempt a crash cut off from its dispatch event, its charge unknown, and"
                  " settles every reservation left open", (_RECOVER,), "spending.settle_left_open(conn)"),
        provider=Fact("the provider its calls go to: that provider's settings and key may not change meanwhile"
                      " (Harness.provider_busy)", "Harness._admit, _background_call, _extraction_call", NOT_NEEDED,
                      "no call is in flight after a restart, and a background run names it again before its next call",
                      ("backend/runs.py:Harness._background_call",), 'active.provider = inputs.get("provider")'),
        closing=Fact("the write that records a turn stopped before its response started", "Harness._request_cancel",
                     NOT_NEEDED, "the turn ends interrupted; the Stop it would have recorded is REQUESTED_CANCEL's",
                     (_RECOVER,), _TURNS_END),
        progress=Fact('local work\'s progress, {"done", "total"}, which the background-run list shows while it runs',
                      "the local workflows' handlers (materials.py, zotero.py, search.py, backups.py)", LOST_UNSEEN,
                      "a live count, never recorded: a run started again counts again from what it finds, and its"
                      " status and summary are in the record"),
        follows=Fact("the runs its terminal transaction records (Harness.record_in), held until that commits",
                     "Harness.record_in; emptied by start_follows, _local, _background", REBUILT,
                     "once that transaction commits they are recorded running, and held and started at the next"
                     " launch; until it does they are recorded nowhere", (_KICK,), _HELD_AGAIN),
        answered=Fact("that one of its asks was answered, to wake it", "backend/asks.py answer_ask; the run waiting",
                      NOT_NEEDED, "the answer is in the record: a merge started again reads it there, and a turn left"
                      " running ends interrupted, its ask closed", ("backend/references.py:_merge_run", _RECOVER),
                      'answer.get("by") == "researcher"'),
        said=Fact("what of its record a turn's stream has said", "_say", NOT_NEEDED,
                  "the stream ends with the process; the conversation is read from the record", (_RECOVER,),
                  _TURNS_END),
    ),
    Registry=dict(
        runs=Fact("the runs this process holds, by id: one it does not hold reads interrupted while its record says"
                  " running (derived_status)", "Registry.claim_turn, add_background, hand_over, release", REBUILT,
                  "every background run recorded running is held again; every turn left running is ended",
                  (_KICK, _RECOVER), _HELD_AGAIN),
        turns=Fact("the turn holding each conversation", "Registry.claim_turn, release, free_conversation", NOT_NEEDED,
                   "every turn left running ends interrupted, so none holds its conversation", (_RECOVER,),
                   _TURNS_END),
        dropped=Fact("released stale claims, whose turns are still to be recorded interrupted",
                     "Registry.claim_turn; emptied by Harness._record_dropped", NOT_NEEDED,
                     "recovery records them interrupted, as _record_dropped would", (_RECOVER,), _TURNS_END),
        finished=Fact("the runs whose terminal record this process wrote, so one still held after that commit never"
                      " reads interrupted", "Harness._ended (as the write commits), Harness._background", NOT_NEEDED,
                      "only a record still running is read through it, and a finished run's record is not",
                      ("backend/runs.py:derived_status",), 'if status == "running"'),
        retired=Fact("background runs a Retry took over, never to be held again",
                     "Registry.retire, unretire (backend/materials.py retry_run)", REBUILT,
                     "the Retry's transaction records the run interrupted and names its retry (retried_by), which the"
                     " kick passes over", (_KICK, "backend/materials.py:retry_run"), "retried_by"),
    ),
    Harness=dict(
        asks_after_kick=Fact("asks for index runs that wait for this launch's kick of background runs",
                             "backend/search.py _embed_all, embed_memory_soon; emptied by Harness.kick_background",
                             REBUILT, "each launch asks an index run for every project whose index has passages"
                             " without embeddings or memory records without vectors", (_INDEX_RUNS,),
                             "index.unembedded"),
        _tasks=Fact("detached work under way: recording a turn stopped before it started, the kick after a turn, a"
                    " request's start after its commit, the asks after a kick", "Harness._detach", NOT_NEEDED,
                    "each is a write that committed or never happened; a run it was for is still running in the"
                    " record, which recovery and the kick take", (_RECOVER, _KICK)),
        _started_again=Fact("index runs started again in this launch, once each, after a terminal write that failed",
                            "Harness._background", NOT_NEEDED, "each launch ends every index run left running and"
                            " records a fresh one for its project", (_INDEX_RUNS,),
                            "workflow = 'index' AND status = 'running'"),
        _flying=Fact("how many model requests are in flight, for the app-wide cap on them", "Harness._in_flight",
                     NOT_NEEDED, "none is in flight after a restart; recovery records each attempt a crash cut off",
                     (_RECOVER,), "s.type = 'dispatch'"),
    ),
)

# The researcher's requested Cancel, kept only on the ActiveRun that holds a run, and in Harness.stopped: lost when the
# process ends, and when nothing holds the run. The PR that records a Stop in the run's record changes this entry.
STOP_RECORDED = "planned: a Stop recorded in the run's record"
REQUESTED_CANCEL = dict(
    ActiveRun=dict(
        cancel_requested=Fact(
            "that the run was asked to stop: by Stop, a revocation, the app's shutdown, or a refusal that revokes it",
            "Harness._request_cancel (from cancel, revoke, stream_closed, shutdown); Harness._call", LOST_SEEN,
            "a background run the researcher stopped whose cancelled record was not written runs again at the next"
            " launch: its work, its model call, or the effect of a call already recorded; a turn so stopped reads"
            " interrupted, with Continue. A revocation is not lost: it is written to the record at once",
            covered=STOP_RECORDED),
        cancel_reason=Fact(
            'why: "researcher", "revoked" or "shutdown"', "Harness._request_cancel, Harness._call", LOST_SEEN,
            '"researcher" is lost, as cancel_requested; "revoked" is in the record too, and a run stopped for'
            ' "shutdown" starts again at the next launch, as it would have', covered=STOP_RECORDED),
    ),
    Harness=dict(
        stopped=Fact(
            "the runs Stop was pressed for in this launch, ended ones included, and the turns whose stream closed"
            " before their end was recorded", "Harness._request_cancel, Harness.cancel", LOST_SEEN,
            "read only for a turn, by _take_queued: after a restart a message waiting after a turn that succeeded"
            " and was then stopped from another window may start on its own, from a window that outlived the"
            " process and sent that turn (a browser in development: the app's own window ends with it)",
            covered=STOP_RECORDED),
    ),
)

# Attributes of the three that hold nothing about a run, a turn or a conversation beyond one call.
LEFT_OUT = dict(
    Registry=dict(closed="whether this harness admits work (Harness.shutdown, resume): every launch admits",
                  lock="a lock"),
    Harness=dict(data_dir="the app's wiring, set once at its start", db="the app's wiring",
                 gate="the app's wiring", keyring_backend="the app's wiring",
                 content="the app's wiring (backend/app.py)", registry="the Registry, its attributes declared here",
                 workflows="the local workflows' handlers, registered at each start",
                 endings="the local workflows' endings, registered at each start",
                 kicked="whether this launch has kicked its background runs: every launch starts without",
                 settings_lock="a lock", _landed="a wake-up for requests waiting for a place under the cap",
                 readings="a semaphore on readings at once (backend/materials.py register)"),
)

_NOT_RESUMED = ("decided: a download or an import is never resumed: what it left is removed at the next launch at the"
                " latest, and never installed (backend/local_helper.py's docstring)")

# The rest of backend/: state about a run that another module keeps in memory, by "path:name", "path:Class.attribute"
# or "path:function.local".
ELSEWHERE = {
    "backend/reading.py:LIVE": Fact(
        "the pids of reading and page-render children not yet reaped", "backend/reading.py read, render", NOT_NEEDED,
        "a child ends with the app's process: its stopped sentinel leaves its process group orphaned and the kernel"
        " ends it; its run starts again from its inputs", ("backend/reading.py:_sentinel",),
        "os.kill(os.getpid(), signal.SIGSTOP)"),
    "backend/backups.py:Archives._writing": Fact(
        "the full backups and exports being written without a passphrase, each stopped by a change that makes a"
        " project it holds stricter", "Archives.watching", NOT_NEEDED,
        "such a run ends interrupted at its next start", ("backend/backups.py:register",),
        "if active.context is None:"),
    "backend/backups.py:_write_zip.tmp": Fact(
        "the temporary name a full backup or an export writes its file under, in the folder the researcher chose,"
        " until the file is complete", "_write_zip (the full_backup and project_export runs)", LOST_SEEN,
        "nothing removes the partial file after a crash: it stays in that folder under a hidden name with what was"
        " written of the data, not encrypted when written without a passphrase; no record names it (the audit names"
        " the final name), and the run ends interrupted; a researcher finds it with hidden files shown"),
    "backend/search_index.py:SearchIndex._owed": Fact(
        "that a failed pass owes the index runs its retry asks for", "SearchIndex's passes and retries", REBUILT,
        "each launch asks an index run for every project with queue rows left or passages without embeddings",
        (_INDEX_RUNS,), "index_queue WHERE project_id IS NOT NULL"),
    "backend/search_index.py:SearchIndex._asked": Fact(
        "a Rebuild or a Retry asked while the index is unusable, served as the rebuild under way ends",
        "SearchIndex.retry_rebuild", REBUILT, "a launch rebuilds a file that no whole rebuild finished",
        ("backend/search_index.py:SearchIndex._open",), 'meta.get("state") != "ready"'),
    "backend/local_helper.py:Local.download": Fact(
        "the search model's download under way (its bytes received, its state), which Settings shows",
        "Local.start_download, Local._download", LOST_SEEN,
        "after a restart no download is under way and the model is not installed",
        ("backend/local_helper.py:Local.prepare",), 'glob(f"*/*{PART}")', covered=_NOT_RESUMED),
    "backend/local_helper.py:Local.importing": Fact(
        "that a model file is being imported", "Local.import_file", LOST_SEEN,
        "after a restart no import is under way and the model is not installed",
        ("backend/local_helper.py:Local.prepare",), 'glob(f"*/*{PART}")', covered=_NOT_RESUMED),
}

# Facts lost where a researcher can tell that no decision or planned change covers yet, found by this census.
UNCOVERED = {"backend/backups.py:_write_zip.tmp"}

FACTS = {f"{owner}.{name}": fact for table in (MEMORY, REQUESTED_CANCEL) for owner, facts in table.items()
         for name, fact in facts.items()}
LEFT = {f"{owner}.{name}": why for owner, reasons in LEFT_OUT.items() for name, why in reasons.items()}
CLASSES = ("ActiveRun", "Registry", "Harness")
# The names other code reaches each by: an attribute stored through one is that class's.
THROUGH = {"active": "ActiveRun", "claim": "ActiveRun", "again": "ActiveRun", "registry": "Registry",
           "harness": "Harness"}


@functools.cache
def _tree(source):
    return ast.parse(source)


@functools.cache
def _stores(tree):
    """(the name its object is reached by, attribute, line) for each attribute store in tree: `x` in x.a = ...,
    self.x.a = ... and state["x"].a = ...; None for any other object."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            value = node.value
            name = value.id if isinstance(value, ast.Name) else value.attr if isinstance(value, ast.Attribute) else \
                value.slice.value if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Constant) \
                else None
            found.append((name, node.attr, node.lineno))
    return tuple(sorted(found, key=lambda store: store[2]))  # each attribute's first store first


def kept(sources):
    """{"Class.attribute": "module:line"}: each field of ActiveRun and each attribute Registry and Harness store on
    self, in runs.py, and each attribute a module of sources ({path under backend/: source}) stores through THROUGH."""
    found = {}
    for cls in (n for n in _tree(sources["runs.py"]).body if isinstance(n, ast.ClassDef) and n.name in CLASSES):
        for node in cls.body:  # its fields
            for target in [node.target] if isinstance(node, ast.AnnAssign) else getattr(node, "targets", []):
                if isinstance(target, ast.Name):
                    found.setdefault(f"{cls.name}.{target.id}", f"runs.py:{node.lineno}")
        for name, attribute, line in _stores(cls):  # what its methods store on self
            if name == "self":
                found.setdefault(f"{cls.name}.{attribute}", f"runs.py:{line}")
    for module, source in sorted(sources.items()):
        for name, attribute, line in _stores(_tree(source)):
            if name in THROUGH:
                found.setdefault(f"{THROUGH[name]}.{attribute}", f"{module}:{line}")
    return found


def census_problems(found, facts, left):
    """A fact the source keeps that is neither declared nor left out; a declaration the source no longer has."""
    return [f"{name}: both declared and left out" for name in sorted(set(facts) & set(left))] + \
        [f"{name}: kept in memory ({where}), but neither declared nor left out here" for name, where in found.items()
         if name not in facts and name not in left] + \
        [f"{name}: declared here, but the source no longer keeps it" for name in [*facts, *left] if name not in found]


def _read(path):
    return (ROOT / path).read_text()


def _code(reference, read):
    """The source of what a "path:Qualified.name" reference names, or None."""
    path, dotted = reference.split(":")
    scope = _tree(read(path))
    for part in dotted.split("."):
        scope = next((n for n in getattr(scope, "body", ()) if getattr(n, "name", None) == part), None)
        if scope is None:
            return None
    return ast.get_source_segment(read(path), scope)


def claim_problems(facts, read=_read):
    """Each fact's answer is one of CRASH; one rebuilt or not needed names code, one lost and seen a cover if any; each
    code named exists, and the first holds the fact's anchor."""
    problems = []
    for name, fact in facts.items():
        if fact.crash not in CRASH or not (fact.holds and fact.writers and fact.why):
            problems.append(f"{name}: not a whole declaration")
        if fact.crash in (REBUILT, NOT_NEEDED) and not fact.code:
            problems.append(f"{name}: names no code that makes it {fact.crash}")
        if fact.covered and (fact.crash != LOST_SEEN or not fact.covered.startswith(("decided: ", "planned: "))):
            problems.append(f"{name}: covered by {fact.covered!r}, which is not a decision or a plan for a loss seen")
        found = [_code(reference, read) for reference in fact.code]
        problems += [f"{name}: {reference} is not in the source" for reference, code in zip(fact.code, found)
                     if code is None]
        if fact.anchor and found and found[0] is not None \
                and " ".join(fact.anchor.split()) not in " ".join(found[0].split()):
            problems.append(f"{name}: {fact.code[0]} no longer says {fact.anchor!r}")
    return problems


def uncovered(facts):
    return {name for name, fact in facts.items() if fact.crash == LOST_SEEN and not fact.covered}


def binds(source, dotted):
    """Whether source still binds dotted: a module's name ("LIVE"), a class's attribute on self ("Archives._writing")
    or a function's local ("_write_zip.tmp")."""
    scope = _tree(source)
    *outer, name = dotted.split(".")
    for part in outer:
        scope = next((n for n in scope.body if getattr(n, "name", None) == part), None)
        if scope is None:
            return False
    nodes = [n for s in scope.body if isinstance(s, (ast.Assign, ast.AnnAssign)) for n in ast.walk(s)] \
        if isinstance(scope, ast.Module) else ast.walk(scope)
    return any(isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store)
               or isinstance(n, ast.Attribute) and n.attr == name and isinstance(n.ctx, ast.Store)
               and isinstance(n.value, ast.Name) and n.value.id == "self" for n in nodes)


def survey_problems(survey, read=_read):
    return [f"{key}: its module no longer keeps it" for key in survey if not binds(read(key.split(":")[0]),
                                                                                    key.split(":")[1])]


def test_every_fact_runs_py_keeps_in_memory_is_declared_once():
    assert len(FACTS) == sum(len(facts) for table in (MEMORY, REQUESTED_CANCEL) for facts in table.values())
    assert census_problems(kept(BACKEND), FACTS, LEFT) == []


def test_every_fact_says_what_becomes_of_it_and_the_code_or_decision_that_makes_it_so():
    assert claim_problems({**FACTS, **ELSEWHERE}) == []
    assert all(LEFT.values())


def test_every_survey_entry_names_what_its_module_still_keeps():
    assert survey_problems(ELSEWHERE) == []


def test_a_fact_lost_where_a_researcher_can_tell_is_covered_or_named_uncovered():
    assert uncovered({**FACTS, **ELSEWHERE}) == UNCOVERED


# Planted cases: the checks the real census uses, given a planted source or declaration.
WANTED = "    wanted: asyncio.Event = field(default_factory=asyncio.Event)  # the reader asked for the next event\n"
LOCK = "        self.lock = threading.Lock()\n"  # in Registry.__init__


def test_planted_a_new_field_or_attribute_kept_in_memory_fails_the_census_naming_it():
    runs = BACKEND["runs.py"]
    assert runs.count(WANTED) == 1 and runs.count(LOCK) == 1
    planted = runs.replace(WANTED, WANTED + "    retries: int = 0\n").replace(
        LOCK, LOCK + "        self.paused = set()\n")
    lines = planted.splitlines()
    retries, paused = lines.index("    retries: int = 0") + 1, lines.index("        self.paused = set()") + 1
    sources = {**BACKEND, "runs.py": planted, "roles/council.py": (  # stores through each name another module uses
        "def spawn(harness, active, state):\n"
        "    harness.seen = {}\n"
        "    active.note = None\n"
        "    harness.registry.waiting = []\n"
        "    state['harness'].owed = set()\n")}
    assert census_problems(kept(sources), FACTS, LEFT) == [
        f"ActiveRun.retries: kept in memory (runs.py:{retries}), but neither declared nor left out here",
        f"Registry.paused: kept in memory (runs.py:{paused}), but neither declared nor left out here",
        "Harness.seen: kept in memory (roles/council.py:2), but neither declared nor left out here",
        "ActiveRun.note: kept in memory (roles/council.py:3), but neither declared nor left out here",
        "Registry.waiting: kept in memory (roles/council.py:4), but neither declared nor left out here",
        "Harness.owed: kept in memory (roles/council.py:5), but neither declared nor left out here"]
    assert census_problems(kept(BACKEND), {**FACTS, "Harness.readings": FACTS["Harness.stopped"]}, LEFT) == [
        "Harness.readings: both declared and left out"]


def test_planted_a_declaration_the_source_no_longer_has_fails_the_census():
    runs, settings_lock = BACKEND["runs.py"], "        self.settings_lock = asyncio.Lock()\n"
    assert runs.count(WANTED) == 1 and runs.count(settings_lock) == 1
    planted = {**BACKEND, "runs.py": runs.replace(WANTED, "").replace(settings_lock, "")}
    assert census_problems(kept(planted), FACTS, LEFT) == [
        "ActiveRun.wanted: declared here, but the source no longer keeps it",
        "Harness.settings_lock: declared here, but the source no longer keeps it"]
    reading = _read("backend/reading.py")
    assert reading.count("\nLIVE = set()") == 1
    assert survey_problems(ELSEWHERE, lambda path: reading.replace("\nLIVE = set()", "\nCHILDREN = set()")
                           if path == "backend/reading.py" else _read(path)) == [
        "backend/reading.py:LIVE: its module no longer keeps it"]


def test_planted_a_claim_the_code_no_longer_makes_fails():
    runs = _read("backend/runs.py")
    kick = "SELECT id FROM runs WHERE kind = 'background' AND status = 'running'"
    assert runs.count(kick) == 1
    moved = runs.replace(kick, "SELECT id FROM runs WHERE kind = 'background' AND status IN ('running', 'queued')")
    assert claim_problems(FACTS, lambda path: moved if path == "backend/runs.py" else _read(path)) == [
        f"{name}: {_KICK} no longer says {_HELD_AGAIN!r}"
        for name in ("ActiveRun.run_id", "ActiveRun.kind", "ActiveRun.follows", "Registry.runs")]
    reading = _read("backend/reading.py")
    renamed = reading.replace("def _sentinel():", "def _stopped_member():")
    assert claim_problems(ELSEWHERE, lambda path: renamed if path == "backend/reading.py" else _read(path)) == [
        "backend/reading.py:LIVE: backend/reading.py:_sentinel is not in the source"]
    fact = FACTS["Registry.turns"]
    assert claim_problems({"Registry.turns": dataclasses.replace(fact, code=())}) == [
        f"Registry.turns: names no code that makes it {NOT_NEEDED}"]
    assert claim_problems({"Harness.stopped": dataclasses.replace(FACTS["Harness.stopped"], covered="soon")}) == [
        "Harness.stopped: covered by 'soon', which is not a decision or a plan for a loss seen"]


def test_planted_a_fact_lost_where_a_researcher_can_tell_with_no_cover_fails():
    planted = {**FACTS, "Harness.stopped": dataclasses.replace(FACTS["Harness.stopped"], covered="")}
    assert uncovered({**planted, **ELSEWHERE}) == UNCOVERED | {"Harness.stopped"}
