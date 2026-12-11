"""A restore journal that cannot be read, and the restores made over it (backend/backups.py _read_journal).

The chain: a first restore is killed once the backup's database and settings files are in place and before the live
projects folder goes aside (the "forward" kill point of test_restore_kill.py), so the folder holds half of it. Its
journal then cannot be read, or is not a whole journal, so the launch is limited and offers a restore. A second restore
fails after its own journal is written and answers that nothing was changed. That must be so: every launch after it
is as limited as the one before it, every file is as it was, and a restore that commits is still the way out, keeping
the half-applied folder as a damaged copy. Then each kind of thing at the journal's path, a kill at each step of a
restore over an unreadable journal, the audit rows that a put back leaves with the record of an unreadable journal, and
a put back that leaves an earlier unfinished journal in place while the app ran normally.
"""

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest

import backend.backups as backups_module
from scholia_app import started
from test_restore_kill import failing_recovery, prepare, restore_audits, run_child

pytestmark = pytest.mark.asyncio

UNREADABLE = {  # the first restore's journal as it is found, from its bytes as written
    "truncated": lambda journal: journal[:len(journal) // 2],
    "zeroed": lambda journal: b"\0" * len(journal),
    "not an object": lambda journal: b"[]",
    "an empty object": lambda journal: b"{}",
    "done and nothing else": lambda journal: b'{"direction": "done"}',
    "a list of backups and nothing else": lambda journal: b'{"direction": "forward", "listed": []}',
}


async def launched(client, data, names):
    """What a launch serves: its limited reason, or "normal"; the projects it serves, or why it refuses them; and
    beside them, the project folders in the data folder, by the name of the project each one is for."""
    health = (await client.get("/api/health")).json()
    projects = (await client.get("/api/projects")).json()
    return {"limited": health.get("database_damaged", "normal"),
            "projects served": sorted(p["name"] for p in projects["projects"]) if "projects" in projects
            else projects["code"],
            "project folders": sorted(names.get(p.name, p.name) for p in (data / "projects").iterdir())
            if (data / "projects").is_dir() else []}


def files(folder):
    """Every file under folder but the restore journal and the search index (which records the database file it was
    built from, and is built again for another: backend/search_index.py), by path, with its SHA-256."""
    journal = Path("backups") / backups_module.JOURNAL
    return {path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*") if path.is_file() and path.relative_to(folder) != journal
            and path.relative_to(folder).parts[0] != "index"}


def without_leftovers(before, now):
    """now, less the files a failed or killed try leaves that were not there before: its own staging folder (a known
    limit: it stays until a restore commits) and the temporary file of a journal write a kill cut short."""
    return {path: digest for path, digest in now.items() if path in before or not (
        path.startswith(f"backups/{backups_module.STAGING}/")
        or Path(path).name.startswith(f".{backups_module.JOURNAL}."))}


def set_aside(data):
    """Every file under staging, by path: what a restore set aside or staged and has not finished with."""
    staging = data / "backups" / backups_module.STAGING
    return {p.relative_to(staging).as_posix() for p in staging.rglob("*") if p.is_file()} if staging.exists() else set()


def half_applied(before):
    """What the first restore left in place, as files() read it: the database, settings files and project folders."""
    return {path: digest for path, digest in before.items() if not path.startswith("backups/")}


def cannot_open(*args, **kwargs):
    raise RuntimeError("the restored database cannot be opened")


async def chain(data, form):
    """The first restore killed at the "forward" point and its journal made unreadable in form. Returns the backup it
    restored, another automatic backup (the launch's, taken before project Kept: not the half-applied folder's
    database or settings) and the project folders' names."""
    backup, kept, later = await prepare(data)
    other = next(f"daily/{p.name}" for p in (data / "backups" / "daily").iterdir() if f"daily/{p.name}" != backup)
    await asyncio.to_thread(run_child, data, "forward", backup)
    journal = data / "backups" / backups_module.JOURNAL
    journal.write_bytes(UNREADABLE[form](journal.read_bytes()))
    return backup, other, {kept: "Kept", later: "Later"}


async def way_out(data, backup, names, before):
    """A restore with no fault commits; the half-applied folder is its damaged copy; the launch after it runs on the
    backup, with nothing left in staging and no journal. Returns the restore's audit rows."""
    async with started(data, setup=False) as client:
        third = await client.post("/api/backups/restore", json={"generation": backup})
        assert third.status_code == 200, third.text
    assert files(data / "backups" / third.json()["damaged_copy"]) == half_applied(before)  # kept whole, never deleted
    async with started(data, setup=False) as client:
        assert await launched(client, data, names) == {
            "limited": "normal", "projects served": ["General", "Kept"], "project folders": ["Kept"]}
        rows = await restore_audits(client)
    assert set_aside(data) == set() and not (data / "backups" / backups_module.JOURNAL).exists()
    return rows, third.json()["id"]


@pytest.mark.parametrize("form", list(UNREADABLE))
async def test_a_restore_that_fails_over_an_unreadable_journal_never_leaves_a_half_applied_restore_running(
        tmp_path, monkeypatch, form):
    data = tmp_path / "data"
    backup, other, names = await chain(data, form)
    journal, before = data / "backups" / backups_module.JOURNAL, files(data)  # read before any launch could touch it
    async with started(data, setup=False) as client:
        first = await launched(client, data, names)
        monkeypatch.setattr(backups_module, "Database", cannot_open)
        second = await client.post("/api/backups/restore", json={"generation": other})
        monkeypatch.undo()
        in_process = await launched(client, data, names)
    assert first["limited"] != "normal" and first["projects served"] == "restore_interrupted"
    assert first["project folders"] == ["Kept", "Later"]  # the backup's database beside the folders from before it
    assert (second.status_code, second.json()["code"]) == (500, "restore_failed")  # "nothing was changed"
    assert in_process == first  # nothing was started on the folder put back

    for _ in range(2):  # every launch after it is as limited as the one before it, until a restore commits
        async with started(data, setup=False) as client:
            assert await launched(client, data, names) == first
    assert journal.is_file() and backups_module._read_journal(data) == {}  # a record, not a whole journal
    assert without_leftovers(before, files(data)) == before  # every file as it was, staging and backups included

    rows, third = await way_out(data, backup, names, before)
    assert [row["id"] for row in rows] == [third]


WHOLE = {"id": "earlier", "audits": [{"id": "row"}], "direction": "forward", "staged": "backups/.staging/x/restore",
         "aside": "backups/.staging/x/replaced", "live_database": True, "live": [], "backup": []}
AT_THE_PATH = {  # what may be at the journal's path, made there
    "nothing": lambda path: None,
    "a whole journal": lambda path: path.write_text(json.dumps(WHOLE)),
    "bytes the parser gives up on": lambda path: path.write_bytes(b'{"direction": "forw'),
    "deep nesting": lambda path: path.write_bytes(b"[" * 200000),
    "JSON of another shape": lambda path: path.write_bytes(b"[]"),
    "a direction it does not know": lambda path: path.write_text(json.dumps({**WHOLE, "direction": "sideways"})),
    "a folder outside backups/": lambda path: path.write_text(json.dumps({**WHOLE, "staged": "../outside/restore"})),
    "a folder that climbs out of backups/": lambda path: path.write_text(json.dumps(
        {**WHOLE, "staged": "backups/../../elsewhere/restore"})),
    "a folder not under backups/": lambda path: path.write_text(json.dumps({**WHOLE, "aside": "elsewhere/restore"})),
    "a folder that is not a string": lambda path: path.write_text(json.dumps({**WHOLE, "staged": 5})),
    "the record a put back leaves": lambda path: path.write_text(json.dumps({"audits": [{"id": "row"}]})),
    "a record with rows of another shape": lambda path: path.write_text(json.dumps({"audits": [1, {}, {"id": "row"}]})),
    "a record whose rows are not a list": lambda path: path.write_text(json.dumps({"audits": 5})),
    "a directory": lambda path: path.mkdir(),
    "a link to nothing": lambda path: path.symlink_to(path.with_name("nowhere.json")),
    "a file that cannot be read": lambda path: (path.write_text(json.dumps(WHOLE)), path.chmod(0)),
}


def at(path):
    """What is at path, without following a link or reading a file: whether it is one, and its size and time."""
    try:
        found = path.lstat()
    except FileNotFoundError:
        return None
    return path.is_symlink(), path.is_dir(), found.st_size, found.st_mtime_ns


@pytest.mark.parametrize("kind", list(AT_THE_PATH))
async def test_the_one_reader_takes_only_a_whole_journal_as_one_and_only_an_empty_path_as_none(tmp_path, kind):
    if kind == "a file that cannot be read" and os.geteuid() == 0:
        pytest.skip("a file's mode keeps nothing from root")
    data = tmp_path / "data"
    path = data / "backups" / backups_module.JOURNAL
    (data / "backups" / backups_module.STAGING / "left").mkdir(parents=True)  # a copy a failed clean-up left
    (data / "backups" / backups_module.STAGING / "left" / "copy").write_bytes(b"x")
    AT_THE_PATH[kind](path)
    try:
        assert backups_module._read_journal(data) == (None if kind == "nothing" else WHOLE if kind == "a whole journal"
                                                      else {})
        assert backups_module._replay_pending(data) == (kind != "nothing")  # staging is kept, a restore is limited
        rows = kind in ("a whole journal", "a direction it does not know", "a folder outside backups/",
                        "a folder that climbs out of backups/", "a folder not under backups/",
                        "a folder that is not a string", "the record a put back leaves",
                        "a record with rows of another shape")
        assert backups_module._audits_to_write(data) == ([{"id": "row"}] if rows else [])  # carried by the next one
        assert backups_module._purge_staging(data) == ((1, 0) if kind in ("nothing", "a whole journal") else (0, 1))
        if kind != "a whole journal":
            found = at(path)
            if kind == "nothing":
                assert backups_module.finish_interrupted_restore(data) is None
            else:
                with pytest.raises(RuntimeError):  # the launch is limited, and leaves everything as it is
                    backups_module.finish_interrupted_restore(data)
            with pytest.raises(RuntimeError):  # nothing to put back from: refused before anything is written
                backups_module._back_from_journal(data, True)
            assert at(path) == found
    finally:
        if kind == "a file that cannot be read":
            path.chmod(0o600)


async def test_a_backups_entry_that_is_not_a_folder_holds_no_journal(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "backups").write_bytes(b"a file")  # nothing can be at backups/restore.json: as when nothing is there
    assert backups_module._read_journal(data) is None and not backups_module._replay_pending(data)
    assert backups_module._audits_to_write(data) == [] and backups_module.finish_interrupted_restore(data) is None


MADE = {  # in place of the first restore's journal
    "a directory": lambda path: (path.unlink(), path.mkdir()),
    "a link to nothing": lambda path: (path.unlink(), path.symlink_to(path.with_name("nowhere.json"))),
    "a file that cannot be read": lambda path: path.chmod(0),
    "deep nesting": lambda path: path.write_bytes(b"[" * 200000),
}


@pytest.mark.parametrize("kind", list(MADE))
async def test_a_launch_over_anything_at_the_journals_path_but_a_whole_journal_is_limited_and_moves_nothing(
        tmp_path, kind):
    if kind == "a file that cannot be read" and os.geteuid() == 0:
        pytest.skip("a file's mode keeps nothing from root")
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    names = {kept: "Kept", later: "Later"}
    await asyncio.to_thread(run_child, data, "forward", backup)
    path = data / "backups" / backups_module.JOURNAL
    MADE[kind](path)
    before = files(data)
    try:
        for _ in range(2):
            async with started(data, setup=False) as client:
                assert await launched(client, data, names) == {
                    "limited": "A restore interrupted by a crash could not be finished; restore a backup",
                    "projects served": "restore_interrupted", "project folders": ["Kept", "Later"]}
        assert files(data) == before  # never opened, staging kept
        async with started(data, setup=False) as client:
            answer = await client.post("/api/backups/restore", json={"generation": backup})
            if kind == "a directory":  # a known limit: nothing replaces a directory there, so no restore can commit
                assert (answer.status_code, answer.json()["code"]) == (500, "restore_interrupted")
                assert path.is_dir() and without_leftovers(before, files(data)) == before
            else:
                assert answer.status_code == 200, answer.text
                assert (await launched(client, data, names))["projects served"] == ["General", "Kept"]
    finally:
        if kind == "a file that cannot be read" and path.exists():
            path.chmod(0o600)


@pytest.mark.parametrize("step", ["second journal", "second put back", "second swap"])
async def test_a_restore_over_an_unreadable_journal_killed_at_each_step_is_finished_or_stays_limited(
        tmp_path, step):
    data = tmp_path / "data"
    backup, other, names = await chain(data, "truncated")
    journal, before = data / "backups" / backups_module.JOURNAL, files(data)
    was = journal.read_bytes()
    async with started(data, setup=False) as client:
        first = await launched(client, data, names)
    await asyncio.to_thread(run_child, data, step, other)
    second = None if step == "second journal" else json.loads(journal.read_bytes())["id"]  # whole: its own journal
    if step == "second swap":  # the launch finishes it forward and commits it
        async with started(data, setup=False) as client:
            assert (await launched(client, data, {}))["projects served"] == ["General"]  # the other backup's
            rows = await restore_audits(client)
        assert [(row["id"], row["interrupted"], row["finished"]) for row in rows] == [(second, True, "forward")]
        [copy] = (data / "backups" / backups_module.DAMAGED).iterdir()
        assert files(copy) == half_applied(before) and set_aside(data) == set() and not journal.exists()
        return
    for _ in range(2):  # killed before its journal, or in its put back: limited, as before
        async with started(data, setup=False) as client:
            assert await launched(client, data, names) == first
    assert without_leftovers(before, files(data)) == before
    if step == "second journal":  # nothing was written over it
        assert journal.read_bytes() == was
        rows, third = await way_out(data, backup, names, before)
        assert [row["id"] for row in rows] == [third]
    else:  # the launch finished the put back, with its own row, carried to the restore that commits
        assert backups_module._read_journal(data) == {}
        rows, third = await way_out(data, backup, names, before)
        assert [(row["id"], row.get("finished")) for row in rows] == [(second, "back"), (third, None)]


async def test_the_audit_rows_a_put_back_leaves_with_an_unreadable_journal_are_written_by_the_restore_that_commits(
        tmp_path, monkeypatch):
    data = tmp_path / "data"
    backup, other, names = await chain(data, "zeroed")
    journal, before = data / "backups" / backups_module.JOURNAL, files(data)
    await asyncio.to_thread(run_child, data, "second swap", other)
    second = json.loads(journal.read_bytes())["id"]
    undo = failing_recovery(monkeypatch, 1)  # its replay cannot run: the launch puts it back, with its own row
    async with started(data, setup=False) as client:
        first = await launched(client, data, names)
    undo()
    assert first["projects served"] == "restore_interrupted" and first["project folders"] == ["Kept", "Later"]
    assert backups_module._read_journal(data) == {}
    assert backups_module._audits_to_write(data) == [{"id": second, "interrupted": True, "finished": "back"}]
    async with started(data, setup=False) as client:  # a third restore fails: the row is carried through it
        monkeypatch.setattr(backups_module, "Database", cannot_open)
        failed = await client.post("/api/backups/restore", json={"generation": other})
        monkeypatch.undo()
        assert (failed.status_code, failed.json()["code"]) == (500, "restore_failed")
    async with started(data, setup=False) as client:
        assert await launched(client, data, names) == first
    assert without_leftovers(before, files(data)) == before
    rows, fourth = await way_out(data, backup, names, before)
    assert [(row["id"], row.get("finished")) for row in rows] == [(second, "back"), (fourth, None)]  # each once


async def test_a_put_back_that_leaves_an_earlier_unfinished_journal_in_place_leaves_the_running_app_limited(
        tmp_path, monkeypatch):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    journal = data / "backups" / backups_module.JOURNAL
    real_put = backups_module._put_in_place

    def failing(*args):
        raise OSError("I/O error")

    def read_differently(data_dir, *args, **kwargs):  # the committed journal cannot be read at this second reading
        journal.write_bytes(b"\0" * 64)
        return real_put(data_dir, *args, **kwargs)

    async with started(data, setup=False) as client:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(backups_module, "_audit_restore", failing)
            first = await client.post("/api/backups/restore", json={"generation": backup})
        assert first.status_code == 200 and first.json()["not_recorded"] == ["audit"]  # committed, row unwritten
        assert (await client.get("/api/projects")).status_code == 200  # the app runs normally
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(backups_module, "_put_in_place", read_differently)
            undo = failing_recovery(patch, 1)  # the restored app cannot start: it is put back
            second = await client.post("/api/backups/restore", json={"generation": backup})
            undo()
        assert (second.status_code, second.json()["code"]) == (500, "restore_failed")
        assert backups_module._read_journal(data) == {}  # the next launch is limited
        assert (await client.get("/api/projects")).json()["code"] == "restore_interrupted"  # and so is the app now
        assert client.state.get("db") is None  # nothing is kept open on the folder put back
    async with started(data, setup=False) as client:
        assert (await client.get("/api/projects")).json()["code"] == "restore_interrupted"
        third = await client.post("/api/backups/restore", json={"generation": backup})
        assert third.status_code == 200, third.text
        rows = await restore_audits(client)
    assert [row["id"] for row in rows] == [first.json()["id"], third.json()["id"]]  # the first one's row, carried, once
    assert (data / "backups" / third.json()["damaged_copy"]).is_dir()  # the folder it found is kept


async def test_a_restore_that_fails_after_one_that_committed_with_its_row_unwritten_leaves_the_app_running(tmp_path):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)

    def failing(*args):
        raise OSError("I/O error")

    async with started(data, setup=False) as client:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(backups_module, "_audit_restore", failing)
            first = await client.post("/api/backups/restore", json={"generation": backup})
        assert first.status_code == 200 and first.json()["not_recorded"] == ["audit"]  # committed, row unwritten
        with pytest.MonkeyPatch.context() as patch:
            undo = failing_recovery(patch, 1)  # the restored app cannot start: it is put back
            second = await client.post("/api/backups/restore", json={"generation": backup})
            undo()
        assert (second.status_code, second.json()["code"]) == (500, "restore_failed")
        assert backups_module._read_journal(data)["direction"] == "done"  # committed, still holding the first row
        assert "database_damaged" not in (await client.get("/api/health")).json()  # not limited: it runs on
        assert {p["name"] for p in (await client.get("/api/projects")).json()["projects"]} == {"General", "Kept"}
    async with started(data, setup=False) as client:  # the launch writes the first restore's row and ends the journal
        assert [row["id"] for row in await restore_audits(client)] == [first.json()["id"]]
    assert not (data / "backups" / backups_module.JOURNAL).exists()
