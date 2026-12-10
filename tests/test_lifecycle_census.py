"""Every kind of run has one lifecycle contract entry, and the hand-kept lists agree with them (M3 G1a).

The kinds are read where the backend says them: the local workflows from a started app's own registration
(Harness.workflows), the model workflows from the dispatch in backend/runs.py (Harness._background_call), and every
run written under backend/, nested packages included, with a literal kind and workflow in its `INSERT INTO runs`. Each
must have exactly one entry in tests/lifecycle_contract.py, and each entry must be found, but the child run's, which
says no backend module writes one yet. The lists checked against the entries: governance.UNSENT_WORKFLOWS (the
entries that send nothing), deletion.SCOPE_LINKS (the input keys that name records), Harness.endings,
materials._WORKFLOWS and materials._other (the background-run list's details), the background-run list's labels
(Settings.jsx WORKFLOWS) with both catalogs, and runs.STOP_NOT_RECORDED (the background kinds no launch starts again,
whose restart is fresh or interrupted: a Stop on any other is recorded). The turn and every run that calls a model must name a driver of the
shared lifecycle scenarios (tests/lifecycle_drivers.py, G1b); an entry whose effect is published outside has a driver
that can hold its run once it is published, and a driver that counts no request is of an entry that sends nothing
(G1c). Planted cases show the census, the dispatch's reading and the unsent, scope-link, details, label, driver and
declared-hold checks fail on what they are there to find.

What it cannot see: a handler registered only under a condition the started test app does not meet; a workflow name
that reaches a run only through a `?` placeholder (Harness.start_local, Harness.record_in, the `recorded` callbacks of
materials.py and zotero.py) and is neither registered nor dispatched; and a model workflow dispatched from
Harness._background outside Harness._background_call. A difference's code reference is checked only to name a line that
exists, not that the line still says what the reason says: an edit that moves the cited code leaves it stale silently.
The SQL is read, not parsed: a `--` comment inside a writer's column list can fuse with the next column and hide it, and
a writer to a schema-qualified or quoted table name (`main.runs`, `"runs"`) is not read but counted, so it fails as
unread. The count check counts the words "into runs" anywhere in a module's text, so a comment or docstring saying them
fails it too: reword the prose. `workflow` is read only where it is compared on the left: `"x" == workflow`, an alias of
it or a method call such as `workflow.startswith(...)` is not seen, and a comparison of it to anything but a string or a
tuple of strings (`workflow is None`) fails as unreadable, by design. A scope link is read through
`json_each(r.inputs, '$.key')` only: a link that reads one key that way and another some other way passes with the
second unseen.

asks.SHOWN is not one of these lists: it is keyed by ask kind ("choice", the memory commands' asks, "merge"), not by
run kind; the merge run's ask kind only shares its workflow's name.
"""

import ast
import asyncio
import concurrent.futures
import json
import re

import pytest

from backend import governance, materials
from backend.db import deletion
from lifecycle_contract import CONTRACT
from scholia_app import started
from test_dispatch_path import MODULES, ROOT, _sources

WRITER = re.compile(r"\binsert\s+(?:or\s+\w+\s+)?into\s+runs\b", re.I)  # a writer of runs, as the scan reads one
WRITES = re.compile(r"\binto\s+(?:\S+\.)?[\\\"`\[]*runs\b", re.I)  # looser, for the count check: one the scan misses fails it
VALUES = re.compile(r"\s*values\s*", re.I)
REFERENCE = re.compile(r"\b((?:backend|frontend|tests)/[\w/.-]+\.\w+):(\d+)")
BEHAVIOURS = {f"L{n}" for n in range(1, 10)} | {"writer"}


@pytest.fixture(scope="module")
def registered(tmp_path_factory):
    """(Harness.workflows' names, Harness.endings' names), as a started app registered them: the one start here."""
    async def read():
        async with started(tmp_path_factory.mktemp("census") / "data") as client:
            harness = client.state["harness"]
            return set(harness.workflows), set(harness.endings)
    # On a thread of its own: asyncio.run here would unset the event loop pytest-asyncio leaves set after an async test,
    # which is then collected unclosed and fails whichever test is running under -W error
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, read()).result()


def _listed(text, at):
    """(the items of the parenthesized list at text[at:], after any whitespace, split at its top-level commas, quoted
    text kept whole; the index after it), or (None, at) when there is none there."""
    at += len(text[at:]) - len(text[at:].lstrip())
    if text[at:at + 1] != "(":
        return None, at
    depth, quoted, items, start = 0, False, [], at + 1
    for i in range(at, len(text)):
        if text[i] == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif text[i] == "(":
            depth += 1
        elif text[i] == "," and depth == 1:
            items, start = [*items, text[start:i].strip()], i + 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return [*items, text[start:i].strip()], i + 1
    return None, at


def _literal(value):
    """A value quoted in either quote, as its text; None for anything else (a placeholder, an expression)."""
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"" else None


def runs_written(sources):
    """(name, kind, "file:line") for every `INSERT [OR ...] INTO runs` in sources ({module file name: source}), in any
    case and spacing: its name is its literal workflow (or "child" for a child run), None when its workflow is a
    placeholder. Fails on one whose columns and values it cannot read, or whose kind is not a literal."""
    found = []
    for module, source in sources.items():
        for node in ast.walk(ast.parse(source)):
            for head in WRITER.finditer(node.value) if isinstance(node, ast.Constant) and isinstance(node.value, str) else ():
                where = f"{module}:{node.lineno}"
                columns, end = _listed(node.value, head.end())
                after = VALUES.match(node.value, end)
                values, _ = _listed(node.value, after.end()) if after else (None, end)
                assert columns and values and len(columns) == len(values), f"{where}: cannot read the run it writes"
                row = dict(zip((c.lower() for c in columns), values))
                kind, workflow = _literal(row.get("kind", "?")), _literal(row.get("workflow", "?"))
                assert kind is not None, f"{where}: writes a run whose kind is not a literal"
                found.append(("child" if kind == "child" else workflow, kind, where))
    return found


def unread_writers(sources):
    """{module: (writers of runs its text holds, those runs_written read)} where the two differ."""
    read = [where.rsplit(":", 1)[0] for _, _, where in runs_written(sources)]
    return {module: (len(WRITES.findall(source)), read.count(module)) for module, source in sources.items()
            if len(WRITES.findall(source)) != read.count(module)}


def compared(function):
    """The names function compares `workflow` to, one by one or in a tuple; None when it compares it to anything else or
    matches it against patterns, which this does not read."""
    tests = [n for n in ast.walk(function) if isinstance(n, ast.Compare) and ast.unparse(n.left) == "workflow"]
    sides = [e for n in tests for c in n.comparators for e in (c.elts if isinstance(c, ast.Tuple) else [c])]
    if any(isinstance(n, ast.Match) and ast.unparse(n.subject) == "workflow" for n in ast.walk(function)) \
            or not all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in sides):
        return None
    return {e.value for e in sides}


def dispatch_workflows(runs_source):
    """The model workflows Harness._background_call dispatches: those it compares `workflow` to, among them the tuple
    whose other workflows it refuses."""
    call = next((n for n in ast.walk(ast.parse(runs_source))
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == "_background_call"), None)
    names = compared(call) if call else None
    guard = [c for n in ast.walk(call) if isinstance(n, ast.Compare) and ast.unparse(n.left) == "workflow"
             for op, c in zip(n.ops, n.comparators) if isinstance(op, ast.NotIn)] if call else []
    assert names and len(guard) == 1 and isinstance(guard[0], ast.Tuple), (
        "backend/runs.py: cannot read the model workflows from Harness._background_call (a `workflow not in (...)` tuple"
        " of names, the others refused); read its new dispatch here")
    return names


def found_kinds(sources, workflows):
    """(name, kind, where) for each kind the backend writes or runs: workflows, as an app registered them; the
    dispatch's model workflows; and the runs written with a literal name."""
    return [*((name, "background", "Harness.workflows") for name in sorted(workflows)),
            *((name, "background", "Harness._background_call") for name in sorted(dispatch_workflows(sources["runs.py"]))),
            *((name, kind, where) for name, kind, where in runs_written(sources) if name is not None)]


def census_problems(contract, found):
    """What breaks one entry per kind found: a kind with none, an entry of another kind, a stale entry, or a writer of a
    kind whose entry says it has none."""
    problems = []
    for name, kind, where in found:
        entry = contract.get(name)
        if entry is None:
            problems.append(f"{name}: found at {where}, but it has no entry in tests/lifecycle_contract.py")
        elif "writer" in entry.differs:
            problems.append(f"{name}: its entry says no backend module writes one, but {where} does")
        elif entry.kind != kind:
            problems.append(f"{name}: a {kind} run at {where}, but its entry says {entry.kind}")
    seen = {name for name, _, _ in found}
    return problems + [f"{name}: stale, its entry names a run no backend module writes or runs"
                       for name, entry in contract.items() if name not in seen and "writer" not in entry.differs]


def unsent_problems(unsent, contract):
    sending = sorted(set(unsent) & {name for name, entry in contract.items() if entry.sends})
    missing = sorted({name for name, entry in contract.items() if entry.sends is False} - set(unsent))
    return [f"{name}: in UNSENT_WORKFLOWS, but its entry sends" for name in sending] + \
        [f"{name}: its entry sends nothing, but it is not in UNSENT_WORKFLOWS" for name in missing] + \
        [f"{name}: in UNSENT_WORKFLOWS, but it has no entry" for name in sorted(set(unsent) - set(contract))]


def scope_problems(links, contract):
    """Each record key an entry declares, read by a scope link; each key a scope link reads, declared by an entry."""
    keys = [re.findall(r"json_each\(\s*r\.inputs\s*,\s*'\$\.(\w+)'\s*\)", link) for link in links]
    linked = {key for found in keys for key in found}
    declared = {key for entry in contract.values() for key in entry.records}
    return [f"cannot read the input key a scope link reads: {' '.join(link.split())}"
            for link, found in zip(links, keys) if not found] + \
        [f"{name}: its record key {key} is read by no scope link" for name, entry in contract.items()
            for key in entry.records if key not in linked] + \
        [f"a scope link reads {key}, which no entry names as a record key" for key in sorted(linked - declared)]


def details_problems(materials_source, contract):
    other = next(n for n in ast.parse(materials_source).body if isinstance(n, ast.FunctionDef) and n.name == "_other")
    named = compared(other)
    assert named, "backend/materials.py: cannot read the workflows _other names"
    problems = []
    for details, listed in (("materials", set(materials._WORKFLOWS)), ("other", named)):
        declared = {name for name, entry in contract.items() if entry.details == details}
        problems += [f"{name}: its entry's details are {details!r}, but materials.py lists it elsewhere"
                     for name in sorted(declared - listed)]
        problems += [f"{name}: materials.py lists it as {details!r}, but its entry does not"
                     for name in sorted(listed - declared)]
    return problems


def labels(settings_source):
    """The background-run list's labels, {workflow: catalog key}, from Settings.jsx's WORKFLOWS and what is added to it."""
    block = re.search(r"^const WORKFLOWS = \{(.*?)\};", settings_source, re.S | re.M)
    assert block, "frontend/src/components/Settings.jsx: cannot read WORKFLOWS"
    return {**dict(re.findall(r"(\w+): '([\w.]+)'", block[1])),
            **dict(re.findall(r"^WORKFLOWS\.(\w+) = '([\w.]+)';", settings_source, re.M))}


def label_problems(name, contract, listed, catalogs):
    entry = contract.get(name)
    if entry is None or entry.kind != "background":
        return [f"{name}: labelled in the background-run list, but it has no background entry"]
    if name not in listed:
        return [f"{name}: no label in the background-run list (Settings.jsx WORKFLOWS), so it shows its raw name"]
    if listed[name] != entry.label:
        return [f"{name}: labelled {listed[name]} in the background-run list, {entry.label} in its entry"]
    return [f"{name}: its label {entry.label} is not in {language}.json" for language, catalog in catalogs.items()
            if entry.label not in catalog]


SETTINGS = (ROOT / "frontend/src/components/Settings.jsx").read_text()
CATALOGS = {language: json.loads((ROOT / f"frontend/src/i18n/{language}.json").read_text()) for language in ("en", "zh-CN")}
LABELLED = sorted({name for name, entry in CONTRACT.items() if entry.kind == "background"} | set(labels(SETTINGS)))


def test_every_kind_the_backend_writes_or_runs_has_exactly_one_entry(registered):
    assert census_problems(CONTRACT, found_kinds(_sources(), registered[0])) == []


def test_every_backend_module_and_every_run_written_is_read():
    sources = _sources()
    assert "db/database.py" in sources and len(sources) == len(MODULES)
    assert unread_writers(sources) == {}


# What an `UPDATE runs` sets, its table schema-qualified or quoted too, and the status it sets, its column quoted too
SETS = re.compile(r"\bupdate\s+(?:\w+\.)?[\"`\[]?runs\b[\"`\]]?\s+set\b(.*?)(?:\bwhere\b|$)", re.I | re.S)
STATUS = re.compile(r"[\"`\[]?\bstatus\b[\"`\]]?\s*=\s*('[^']*'|\?)", re.I)
# Every write of a run's status but its insert, by "module:function": a final status, a literal or a parameter (recovery's
# cancelled or interrupted, the terminal writers' status). Harness.cancel's read of whether a Stop is to be written, and
# its write, rest on no writer setting a run running again (_STOPPABLE): one that writes 'running', or a new writer,
# fails here; what a parameter passes is read by hand, as is a status set after a subquery's WHERE.
STATUS_WRITES = {"backups.py:_ended_in_copy": ["'succeeded'"], "materials.py:again": ["'interrupted'"],
                 "runs.py:_commit_answer": ["'succeeded'"], "search.py:requested": ["'interrupted'"],
                 "runs.py:record": ["?"], "runs.py:_finish_turn": ["?"], "runs.py:_finish_background": ["?"],
                 "runs.py:_finish_local": ["?"]}


def status_writes(sources):
    """{"module:function": what each `UPDATE runs SET` in its own code (not a function's inside it) sets status to}."""
    found = {}
    for module, source in sources.items():
        tree = ast.parse(source)
        for scope in [tree, *(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))]:
            nodes, values = list(scope.body), []
            while nodes:
                node = nodes.pop()
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    values += [value for sets in SETS.findall(node.value) for value in STATUS.findall(sets)]
                elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    nodes.extend(ast.iter_child_nodes(node))
            if values:
                found[f"{module}:{getattr(scope, 'name', '')}"] = sorted(values)
    return found


def test_no_writer_sets_a_run_running_again():
    assert status_writes(_sources()) == STATUS_WRITES


def test_planted_writers_that_set_a_run_running_are_found_however_the_table_or_column_is_written():
    planted = {"planted.py": "def reopen(conn):\n"
                             "    conn.execute(\"UPDATE runs SET status = 'running' WHERE id = ?\")\n"
                             "    conn.execute('UPDATE runs SET \"status\" = \\'running\\' WHERE id = ?')\n"
                             "    conn.execute(\"UPDATE main.runs SET status = 'running' WHERE id = ?\")\n"}
    assert status_writes(planted) == {"planted.py:reopen": ["'running'"] * 3}


def test_every_entry_has_its_fields_and_each_difference_a_reason_and_a_code_reference():
    for name, entry in CONTRACT.items():
        assert entry.kind in ("turn", "child", "background"), name
        assert entry.restart in ("interrupted", "rules", "inputs", "fresh"), name
        assert entry.details in ("materials", "other", None), name
        assert entry.label is None or entry.kind == "background", name  # only background runs are in that list
        assert set(entry.differs) <= BEHAVIOURS, name
        for behaviour, reason in entry.differs.items():
            references = REFERENCE.findall(reason)
            assert references and REFERENCE.sub("", reason).strip(" (),"), (name, behaviour)
            for path, line in references:  # each to a line that exists
                assert int(line) <= len((ROOT / path).read_text().splitlines()), (name, path, line)
    assert [name for name, entry in CONTRACT.items() if "writer" in entry.differs] == ["child"]


def test_the_unsent_list_is_the_entries_that_send_nothing():
    assert unsent_problems(governance.UNSENT_WORKFLOWS, CONTRACT) == []


def test_every_record_key_is_read_by_a_scope_link():
    assert scope_problems(deletion.SCOPE_LINKS, CONTRACT) == []


def test_the_harness_endings_are_the_entries_that_declare_one(registered):
    assert registered[1] == {name for name, entry in CONTRACT.items() if entry.ending}


def test_the_background_run_lists_details_agree_with_the_entries():
    assert details_problems((ROOT / "backend/materials.py").read_text(), CONTRACT) == []


@pytest.mark.parametrize("name", LABELLED)
def test_every_background_run_has_a_label_in_the_list_and_both_catalogs(name):
    assert label_problems(name, CONTRACT, labels(SETTINGS), CATALOGS) == []


def unrecorded_problems(unrecorded, contract):
    """The recorded Stop (backend/runs.py Harness.cancel): the background workflows whose Stop is not recorded are those
    no launch starts again, the entries whose restart is fresh or interrupted; every other workflow's is, a new one's
    too."""
    never = {name for name, entry in contract.items() if entry.kind == "background"
             and entry.restart in ("fresh", "interrupted")}
    return [f"{name}: its Stop is not recorded, but a launch starts it again" for name in sorted(set(unrecorded) - never)] \
        + [f"{name}: no launch starts it again, but its Stop would be recorded" for name in sorted(never - set(unrecorded))]


def test_the_stops_not_recorded_are_of_the_kinds_no_launch_starts_again():
    from backend.runs import STOP_NOT_RECORDED
    assert unrecorded_problems(STOP_NOT_RECORDED, CONTRACT) == []


def test_planted_a_kind_left_out_of_the_stops_not_recorded_or_one_a_launch_starts_again_in_them_fails():
    import dataclasses

    from backend.runs import STOP_NOT_RECORDED
    planted = {**CONTRACT, "digest": dataclasses.replace(CONTRACT["index"], driver=None)}  # a new kind no launch resumes
    assert unrecorded_problems(STOP_NOT_RECORDED, planted) == [
        "digest: no launch starts it again, but its Stop would be recorded"]
    assert unrecorded_problems((*STOP_NOT_RECORDED, "lookup"), CONTRACT) == [
        "lookup: its Stop is not recorded, but a launch starts it again"]


def driver_problems(contract, drivers):
    """G1b: the turn and every run that calls a model (an entry of kind turn, or ending through _finish_background
    alone) names a driver, and each driver an entry names is one of tests/lifecycle_drivers.py: a subclass of its
    Driver that starts a run (not Driver itself, nor Cited, a base with no start, nor another class there)."""
    def driver(name):
        found = getattr(drivers, name, None)
        return isinstance(found, type) and issubclass(found, drivers.Driver) and hasattr(found, "start")
    model = {name for name, entry in contract.items() if entry.kind == "turn" or entry.path == ("_finish_background",)}
    return [f"{name}: no driver for the lifecycle scenarios" for name, entry in contract.items() if name in model
            and not entry.driver] + \
        [f"{name}: its driver {entry.driver} is not a driver of tests/lifecycle_drivers.py"
         for name, entry in contract.items() if entry.driver and not driver(entry.driver)]


def test_the_turn_and_every_run_that_calls_a_model_has_a_driver():
    import lifecycle_drivers
    assert driver_problems(CONTRACT, lifecycle_drivers) == []


def declared_problems(contract, drivers):
    """G1c: an entry whose effect is published outside (effect_outside) is exactly one whose driver offers the
    `published` hold, so the scenarios stop it once its file is published too; and a driver that counts no request (its
    calls None) is of an entry that sends nothing."""
    driven = {name: getattr(drivers, entry.driver) for name, entry in contract.items() if entry.driver}
    return [f"{name}: its effect is outside, but its driver offers no published hold" for name, driver in driven.items()
            if contract[name].effect_outside and "published" not in driver.holds] + \
        [f"{name}: its driver offers a published hold, but its entry's effect is not outside"
         for name, driver in driven.items() if not contract[name].effect_outside and "published" in driver.holds] + \
        [f"{name}: its driver counts no request, but its entry sends" for name, driver in driven.items()
         if driver.calls is None and contract[name].sends]


def test_an_effect_outside_is_stopped_once_published_and_a_kind_counted_as_making_no_request_sends_nothing():
    import lifecycle_drivers
    assert declared_problems(CONTRACT, lifecycle_drivers) == []


# Planted cases: the checks the real census uses, given a planted source or list.


def test_planted_a_handler_registered_under_a_new_name_fails_the_census(registered):
    problems = census_problems(CONTRACT, found_kinds(_sources(), registered[0] | {"summarize"}))
    assert problems == ["summarize: found at Harness.workflows, but it has no entry in tests/lifecycle_contract.py"]


def test_planted_a_new_model_workflow_in_the_dispatch_fails_the_census(registered):
    sources = _sources()
    old = 'if workflow not in ("title", "citation_check"):'
    assert old in sources["runs.py"]
    planted = {**sources, "runs.py": sources["runs.py"].replace(old, 'if workflow not in ("title", "citation_check",'
                                                                     ' "summary"):')}
    assert census_problems(CONTRACT, found_kinds(planted, registered[0])) == [
        "summary: found at Harness._background_call, but it has no entry in tests/lifecycle_contract.py"]
    unreadable = {**sources, "runs.py": sources["runs.py"].replace(old, "if workflow not in KNOWN:")}
    with pytest.raises(AssertionError, match="cannot read the model workflows"):
        found_kinds(unreadable, registered[0])
    first = '        if workflow == "memory":\n'
    assert sources["runs.py"].count(first) == 1
    matched = {**sources, "runs.py": sources["runs.py"].replace(  # a branch the comparisons do not show
        first, '        match workflow:\n            case "summary":\n                return None\n' + first)}
    with pytest.raises(AssertionError, match="cannot read the model workflows"):
        found_kinds(matched, registered[0])


def test_planted_a_child_writer_a_new_literal_kind_and_a_stale_or_missing_entry_fail_the_census(registered):
    sources = _sources()
    planted = {**sources, "roles/council.py": (  # in a nested package, written in four spellings
        "def spawn(conn, ids):\n"
        "    conn.execute(\"insert into runs (id, project_id, conversation_id, parent_run_id, kind)\"\n"
        "                 \" values (?, ?, ?, ?, 'child')\", ids)\n"
        "    conn.execute(\"INSERT OR REPLACE INTO runs (id, project_id, kind, workflow) VALUES (?, ?, 'background',"
        " 'digest')\", ids)\n"
        "    conn.execute(\"INSERT  INTO runs (id, project_id, kind, workflow) VALUES (?, ?, 'background', 'brief')\", ids)\n"
        "    conn.execute(\"INSERT INTO runs (id, project_id, kind, inputs, workflow)\"\n"
        "                 \" VALUES (?, ?, 'background', json_object('a', 1), 'outline')\", ids)\n"
        "    conn.execute('INSERT INTO runs (id, project_id, kind) VALUES (?, ?, \"child\")', ids)\n")}
    assert census_problems(CONTRACT, found_kinds(planted, registered[0])) == [
        "child: its entry says no backend module writes one, but roles/council.py:2 does",
        "digest: found at roles/council.py:4, but it has no entry in tests/lifecycle_contract.py",
        "brief: found at roles/council.py:5, but it has no entry in tests/lifecycle_contract.py",
        "outline: found at roles/council.py:6, but it has no entry in tests/lifecycle_contract.py",
        "child: its entry says no backend module writes one, but roles/council.py:8 does"]
    assert unread_writers(planted) == {}
    # A writer the scan does not read is counted, and one it cannot read fails.
    for unread in ("REPLACE INTO runs", "INSERT INTO main.runs", 'INSERT INTO \\"runs\\"'):
        assert unread_writers({"roles/council.py": f"q = \"{unread} (id, kind) VALUES (?, 'child')\"\n"}) == {
            "roles/council.py": (1, 0)}, unread
    assert unread_writers({"roles/council.py": "q = 'INSERT INTO runs_archive (id) VALUES (?)'\n"
                                               "r = 'INSERT INTO runs_tmp (id) VALUES (?)'\n"}) == {}  # other tables
    with pytest.raises(AssertionError, match="roles/council.py:1: cannot read the run it writes"):
        runs_written({"roles/council.py": "q = \"INSERT INTO runs (id, kind, workflow) VALUES (?, 'background')\"\n"})
    found = found_kinds(sources, registered[0])
    assert census_problems({**CONTRACT, "ghost": CONTRACT["title"]}, found) == [
        "ghost: stale, its entry names a run no backend module writes or runs"]
    assert census_problems({name: e for name, e in CONTRACT.items() if name != "merge"}, found) == [
        "merge: found at Harness.workflows, but it has no entry in tests/lifecycle_contract.py",
        "merge: found at references.py:171, but it has no entry in tests/lifecycle_contract.py"]


def test_planted_a_new_name_in_the_unsent_list_or_a_scope_link_removed_fails():
    assert unsent_problems((*governance.UNSENT_WORKFLOWS, "lookup"), CONTRACT) == [
        "lookup: in UNSENT_WORKFLOWS, but its entry sends"]
    assert unsent_problems((*governance.UNSENT_WORKFLOWS, "digest"), CONTRACT) == [
        "digest: in UNSENT_WORKFLOWS, but it has no entry"]
    assert unsent_problems(tuple(name for name in governance.UNSENT_WORKFLOWS if name != "merge"), CONTRACT) == [
        "merge: its entry sends nothing, but it is not in UNSENT_WORKFLOWS"]
    kept = [link for link in deletion.SCOPE_LINKS if "'$.memory_ids'" not in link]
    assert len(kept) == len(deletion.SCOPE_LINKS) - 1
    assert scope_problems(kept, CONTRACT) == ["agent: its record key memory_ids is read by no scope link",
                                              "memory: its record key memory_ids is read by no scope link"]
    unread = "SELECT r.id FROM runs r WHERE json_extract(r.inputs, '$.version_id') IN (SELECT id FROM material_versions)"
    assert scope_problems([*deletion.SCOPE_LINKS, unread], CONTRACT) == [
        f"cannot read the input key a scope link reads: {unread}"]


def test_planted_a_model_run_without_a_driver_or_a_driver_not_written_fails():
    import dataclasses

    import lifecycle_drivers
    planted = {**CONTRACT, "title": dataclasses.replace(CONTRACT["title"], driver=None),
               "summary": dataclasses.replace(CONTRACT["memory"], driver=None),
               "extract": dataclasses.replace(CONTRACT["extract"], driver="Extract"),
               "lookup": dataclasses.replace(CONTRACT["lookup"], driver="Owner"),
               "index": dataclasses.replace(CONTRACT["index"], driver="Driver"),
               "merge": dataclasses.replace(CONTRACT["merge"], driver="Cited")}
    assert driver_problems(planted, lifecycle_drivers) == [
        "title: no driver for the lifecycle scenarios", "summary: no driver for the lifecycle scenarios",
        *(f"{name}: its driver {named} is not a driver of tests/lifecycle_drivers.py"
          for name, named in (("extract", "Extract"), ("lookup", "Owner"), ("index", "Driver"), ("merge", "Cited")))]


def test_planted_an_effect_outside_dropped_or_a_sending_kind_counted_as_making_no_request_fails():
    import dataclasses

    import lifecycle_drivers
    planted = {**CONTRACT, "project_export": dataclasses.replace(CONTRACT["project_export"], effect_outside=False),
               "extract": dataclasses.replace(CONTRACT["extract"], effect_outside=True),
               "merge": dataclasses.replace(CONTRACT["merge"], sends=True)}
    assert declared_problems(planted, lifecycle_drivers) == [
        "extract: its effect is outside, but its driver offers no published hold",
        "project_export: its driver offers a published hold, but its entry's effect is not outside",
        "merge: its driver counts no request, but its entry sends"]


def test_planted_a_workflow_the_details_name_in_a_tuple_fails():
    source = (ROOT / "backend/materials.py").read_text()
    old = '    if workflow == "zotero_import":\n'
    assert source.count(old) == 1
    planted = source.replace(old, '    if workflow in ("title",):\n        return {"conversation": None}\n' + old)
    assert details_problems(planted, CONTRACT) == ["title: materials.py lists it as 'other', but its entry does not"]


def test_planted_a_label_taken_out_of_the_list_fails():
    line = re.search(r"^WORKFLOWS\.citation_check = .*\n", SETTINGS, re.M)
    assert line, "Settings.jsx: no citation_check line in WORKFLOWS"
    assert label_problems("citation_check", CONTRACT, labels(SETTINGS.replace(line[0], "")), CATALOGS) == [
        "citation_check: no label in the background-run list (Settings.jsx WORKFLOWS), so it shows its raw name"]
