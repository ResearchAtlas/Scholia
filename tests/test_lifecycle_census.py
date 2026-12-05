"""Every kind of run has one lifecycle contract entry, and the hand-kept lists agree with them (M3 G1a).

The kinds are read where the backend says them: the local workflows from a started app's own registration
(Harness.workflows), the model workflows from the dispatch in backend/runs.py (Harness._background_call), and every
run written under backend/, nested packages included, with a literal kind and workflow in its `INSERT INTO runs`. Each
must have exactly one entry in tests/lifecycle_contract.py, and each entry must be found, but the child run's, which
says no backend module writes one yet. The lists checked against the entries: governance.UNSENT_WORKFLOWS (the
entries that send nothing), deletion.SCOPE_LINKS (the input keys that name records), Harness.endings,
materials._WORKFLOWS and materials._other (the background-run list's details), and the background-run list's labels
(Settings.jsx WORKFLOWS) with both catalogs. A gap found today is a strict expected failure naming the PR that fixes
it. Planted cases show the census, the dispatch's reading and the unsent and scope-link checks fail on what they
are there to find.

asks.SHOWN is not one of these lists: it is keyed by ask kind ("choice", the memory commands' asks, "merge"), not by
run kind; the merge run's ask kind only shares its workflow's name.
"""

import ast
import asyncio
import json
import re

import pytest

from backend import governance, materials
from backend.db import deletion
from lifecycle_contract import CONTRACT
from scholia_app import started
from test_dispatch_path import MODULES, ROOT, _sources

INSERT = re.compile(r"INSERT INTO runs \(([^)]*)\)\s*VALUES \(([^)]*)\)")
REFERENCE = re.compile(r"\b((?:backend|frontend|tests)/[\w/.-]+\.\w+):(\d+)")
BEHAVIOURS = {f"L{n}" for n in range(1, 10)} | {"writer"}
# Gaps found today, by entry: each a strict expected failure until the PR named fixes it.
LABEL_GAPS = {"citation_check": "G1e: the background-run list has no label for citation_check and shows its raw name"}


@pytest.fixture(scope="module")
def registered(tmp_path_factory):
    """(Harness.workflows' names, Harness.endings' names), as a started app registered them: the one start here."""
    async def read():
        async with started(tmp_path_factory.mktemp("census") / "data") as client:
            harness = client.state["harness"]
            return set(harness.workflows), set(harness.endings)
    return asyncio.run(read())


def runs_written(sources):
    """(name, kind, "file:line") for every `INSERT INTO runs` in sources ({module file name: source}): its name is its
    literal workflow (or "child" for a child run), None when its workflow is a placeholder. Fails on one it cannot read."""
    found = []
    for module, source in sources.items():
        for node in ast.walk(ast.parse(source)):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str) and "INSERT INTO runs" in node.value):
                continue
            where = f"{module}:{node.lineno}"
            match = INSERT.search(node.value)
            assert match, f"{where}: cannot read the run it writes"
            row = dict(zip([c.strip() for c in match[1].split(",")], [v.strip() for v in match[2].split(",")]))
            kind, workflow = row.get("kind", "?"), row.get("workflow", "?")
            assert kind != "?", f"{where}: writes a run whose kind is not a literal"
            literal = workflow.strip("'") if workflow.startswith("'") else None
            found.append(("child" if kind == "'child'" else literal, kind.strip("'"), where))
    return found


def dispatch_workflows(runs_source):
    """The model workflows Harness._background_call dispatches: those it compares `workflow` to, among them the tuple
    whose other workflows it refuses."""
    call = next((n for n in ast.walk(ast.parse(runs_source))
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == "_background_call"), None)
    compared = [n for n in ast.walk(call) if isinstance(n, ast.Compare) and ast.unparse(n.left) == "workflow"] \
        if call else []
    guard = [c for n in compared for op, c in zip(n.ops, n.comparators) if isinstance(op, ast.NotIn)]
    assert len(guard) == 1 and isinstance(guard[0], ast.Tuple) and guard[0].elts, (
        "backend/runs.py: cannot read the model workflows from Harness._background_call (a `workflow not in (...)` tuple"
        " of names, the others refused); read its new dispatch here")
    return {e.value for n in compared for c in n.comparators for e in (c.elts if isinstance(c, ast.Tuple) else [c])
            if isinstance(e, ast.Constant)}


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
    linked = {key for link in links for key in re.findall(r"json_each\(r\.inputs, '\$\.(\w+)'\)", link)}
    declared = {key for entry in contract.values() for key in entry.records}
    return [f"{name}: its record key {key} is read by no scope link" for name, entry in contract.items()
            for key in entry.records if key not in linked] + \
        [f"a scope link reads {key}, which no entry names as a record key" for key in sorted(linked - declared)]


def details_problems(materials_source, contract):
    other = next(n for n in ast.parse(materials_source).body if isinstance(n, ast.FunctionDef) and n.name == "_other")
    named = {c.value for n in ast.walk(other) if isinstance(n, ast.Compare) and ast.unparse(n.left) == "workflow"
             for c in n.comparators if isinstance(c, ast.Constant)}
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
    assert len(runs_written(sources)) == sum(source.count("INSERT INTO runs") for source in sources.values())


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


@pytest.mark.parametrize("name", [pytest.param(name, marks=pytest.mark.xfail(strict=True, reason=LABEL_GAPS[name]))
                                  if name in LABEL_GAPS else name for name in LABELLED])
def test_every_background_run_has_a_label_in_the_list_and_both_catalogs(name):
    assert label_problems(name, CONTRACT, labels(SETTINGS), CATALOGS) == []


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


def test_planted_a_child_writer_a_new_literal_kind_and_a_stale_or_missing_entry_fail_the_census(registered):
    sources = _sources()
    planted = {**sources, "roles/council.py": (  # in a nested package
        "def spawn(conn, ids, project, conversation, parent):\n"
        "    conn.execute(\"INSERT INTO runs (id, project_id, conversation_id, parent_run_id, kind)\"\n"
        "                 \" VALUES (?, ?, ?, ?, 'child')\", (ids[0], project, conversation, parent))\n"
        "    conn.execute(\"INSERT INTO runs (id, project_id, kind, workflow, inputs)\"\n"
        "                 \" VALUES (?, ?, 'background', 'digest', ?)\", (ids[1], project, '{}'))\n")}
    assert census_problems(CONTRACT, found_kinds(planted, registered[0])) == [
        "child: its entry says no backend module writes one, but roles/council.py:2 does",
        "digest: found at roles/council.py:4, but it has no entry in tests/lifecycle_contract.py"]
    found = found_kinds(sources, registered[0])
    assert census_problems({**CONTRACT, "ghost": CONTRACT["title"]}, found) == [
        "ghost: stale, its entry names a run no backend module writes or runs"]
    assert census_problems({name: e for name, e in CONTRACT.items() if name != "merge"}, found) == [
        "merge: found at Harness.workflows, but it has no entry in tests/lifecycle_contract.py",
        "merge: found at references.py:170, but it has no entry in tests/lifecycle_contract.py"]


def test_planted_a_new_name_in_the_unsent_list_or_a_scope_link_removed_fails():
    assert unsent_problems((*governance.UNSENT_WORKFLOWS, "lookup"), CONTRACT) == [
        "lookup: in UNSENT_WORKFLOWS, but its entry sends"]
    assert unsent_problems((*governance.UNSENT_WORKFLOWS, "digest"), CONTRACT) == [
        "digest: in UNSENT_WORKFLOWS, but it has no entry"]
    kept = [link for link in deletion.SCOPE_LINKS if "'$.memory_ids'" not in link]
    assert len(kept) == len(deletion.SCOPE_LINKS) - 1
    assert scope_problems(kept, CONTRACT) == ["agent: its record key memory_ids is read by no scope link",
                                              "memory: its record key memory_ids is read by no scope link"]
