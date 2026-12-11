"""A restore journal that cannot be read, and the restores made over it (backend/backups.py _read_journal).

The chain: a first restore is killed once the backup's database and settings files are in place and before the live
projects folder goes aside (the "forward" kill point of test_restore_kill.py), so the folder holds half of it. Its
journal then cannot be read, or is not a whole journal, so the launch is limited and offers a restore. A second restore
fails after its own journal is written and answers that nothing was changed. That must be so: every launch after it
is as limited as the one before it, every file is as it was, and a restore that commits is still the way out, keeping
the half-applied folder as a damaged copy. Then each kind of thing at the journal's path, a kill at each step of a
restore over an unreadable journal, the audit rows that a put back leaves with the record of an unreadable journal, and
the one read of the journal each operation acts on: a restore's start, a put back, a launch.
"""

import asyncio
import errno
import hashlib
import json
import os
import threading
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
    "null": lambda journal: b"null",
    "a string": lambda journal: b'"forward"',
    "a number": lambda journal: b"0",
    "a boolean": lambda journal: b"false",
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
    assert json.loads(journal.read_bytes()) == {"audits": []}  # and only that: the record does not nest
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
    "backups itself, done": lambda path: path.write_text(json.dumps(
        {**WHOLE, "direction": "done", "staged": "backups"})),
    "backups/. as a folder": lambda path: path.write_text(json.dumps({**WHOLE, "aside": "backups/."})),
    "a folder ending in a slash": lambda path: path.write_text(json.dumps({**WHOLE, "aside": "backups/"})),
    "a folder with a NUL": lambda path: path.write_text(json.dumps(
        {**WHOLE, "aside": "backups/.staging/x\0/replaced"})),
    "JSON null": lambda path: path.write_bytes(b"null"),
    "the record a put back leaves": lambda path: path.write_text(json.dumps({"audits": [{"id": "row"}]})),
    "a record with rows of another shape": lambda path: path.write_text(json.dumps(
        {"audits": [1, {}, {"id": [1]}, {"id": 5}, {"id": None}, {"id": {"a": 1}}, {"id": "row"}]})),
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
        assert backups_module._replay_pending(data)[0] == (kind != "nothing")  # staging kept, a restore limited
        rows = kind not in ("nothing", "bytes the parser gives up on", "deep nesting", "JSON of another shape",
                            "JSON null", "a record whose rows are not a list", "a directory", "a link to nothing",
                            "a file that cannot be read")  # each other kind holds one row with a string id
        assert backups_module._audits_to_write(data) == ([{"id": "row"}] if rows else [])  # carried by the next one
        assert backups_module._purge_staging(data) == ((1, 0) if kind == "nothing" else (0, 1))  # kept while unfinished
        if kind != "a whole journal":
            found = at(path)
            if kind == "nothing":
                assert backups_module.finish_interrupted_restore(data) is None
            else:
                with pytest.raises(RuntimeError):  # the launch is limited, and leaves everything as it is
                    backups_module.finish_interrupted_restore(data)
            for given in (backups_module._read_journal(data), backups_module._journal_file(data)):  # shaped, raw
                with pytest.raises(RuntimeError):  # nothing to put back from: refused before anything is written
                    backups_module._back_from_journal(data, True, given)
            assert at(path) == found
    finally:
        if kind == "a file that cannot be read":
            path.chmod(0o600)


async def test_a_backups_entry_that_is_not_a_folder_holds_no_journal(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "backups").write_bytes(b"a file")  # nothing can be at backups/restore.json: as when nothing is there
    assert backups_module._read_journal(data) is None and backups_module._replay_pending(data) == (False, None)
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
    record = {"audits": [{"id": second, "interrupted": True, "finished": "back"}]}
    assert backups_module._read_journal(data) == {} and json.loads(journal.read_bytes()) == record  # rows, no nesting
    async with started(data, setup=False) as client:  # a third restore fails: the row is carried through it
        monkeypatch.setattr(backups_module, "Database", cannot_open)
        failed = await client.post("/api/backups/restore", json={"generation": other})
        monkeypatch.undo()
        assert (failed.status_code, failed.json()["code"]) == (500, "restore_failed")
    assert json.loads(journal.read_bytes()) == record  # the same record: an in-process put back adds no row
    async with started(data, setup=False) as client:
        assert await launched(client, data, names) == first
    assert without_leftovers(before, files(data)) == before
    rows, fourth = await way_out(data, backup, names, before)
    assert [(row["id"], row.get("finished")) for row in rows] == [(second, "back"), (fourth, None)]  # each once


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


EARLIER = {  # what the second restore's unfinished journal says it replaced
    "one that cannot be read": {},
    "null": None,
    "a list": [],
    "a number": 5,
    "a string": "a",
    "a whole one": {**WHOLE, "id": "a", "staged": "backups/.staging/a/restore", "aside": "backups/.staging/a/replaced"},
}


@pytest.mark.parametrize("earlier", [*EARLIER, "none", "none, and the journal is done"])
async def test_delete_everywhere_keeps_all_of_staging_while_a_journal_is_unfinished(tmp_path, earlier):
    data = tmp_path / "data"
    staging = data / "backups" / backups_module.STAGING
    for folder in ("a", "b", "left"):  # the first restore's, the second's, and a copy a failed clean-up left
        (staging / folder / "restore").mkdir(parents=True)
    second = {**WHOLE, "id": "b", "staged": "backups/.staging/b/restore", "aside": "backups/.staging/b/replaced"}
    (data / "backups" / backups_module.JOURNAL).write_text(json.dumps(
        {**second, "direction": "done"} if earlier.endswith("done") else second if earlier == "none"
        else {**second, "replaced": EARLIER[earlier]}))
    removed, left = backups_module._purge_staging(data)
    if earlier.endswith("done"):  # a committed restore needs no staging
        assert (removed, left) == (3, 0) and not any(staging.iterdir())
    else:  # unfinished: nothing goes, whatever the journal and the ones it keeps name
        assert (removed, left) == (0, 3) and sorted(p.name for p in staging.iterdir()) == ["a", "b", "left"]


async def test_delete_everywhere_follows_no_names_beside_an_unfinished_journal(tmp_path):
    # The journal names X, the folder on disk is x: on a volume that reads the two as one, a purge that compared the
    # names it was given with the folders it found would remove the folder the journal needs
    data = tmp_path / "data"
    staging = data / "backups" / backups_module.STAGING
    (staging / "x" / "replaced").mkdir(parents=True)
    (staging / "x" / "replaced" / "scholia.sqlite3").write_bytes(b"the database from before the restore")
    (data / "backups" / backups_module.JOURNAL).write_text(json.dumps(
        {**WHOLE, "staged": "backups/.staging/X/restore", "aside": "backups/.staging/X/replaced"}))
    assert backups_module._purge_staging(data) == (0, 1)
    assert (staging / "x" / "replaced" / "scholia.sqlite3").read_bytes() == b"the database from before the restore"


@pytest.mark.parametrize("code", ["EIO", "EACCES", "ELOOP", "EBADF"])  # the last two, pathlib's own look passes over
async def test_a_restore_that_committed_is_answered_as_one_when_the_look_at_the_journals_path_fails(
        tmp_path, monkeypatch, code):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    real_lstat, real_stat, real_end, ended = os.lstat, os.stat, backups_module.end_journal, []

    def end(data_dir):
        real_end(data_dir)
        ended.append(True)

    def failing(real):  # once the journal has ended, the look at its path fails
        def look(path, *args, **kwargs):
            if ended and Path(os.fspath(path)).name == backups_module.JOURNAL and (
                    real is real_lstat or kwargs.get("follow_symlinks") is False):
                raise OSError(getattr(errno, code), "the look fails")
            return real(path, *args, **kwargs)
        return look

    async with started(data, setup=False) as client:
        monkeypatch.setattr(backups_module, "end_journal", end)
        monkeypatch.setattr(os, "lstat", failing(real_lstat))
        monkeypatch.setattr(os, "stat", failing(real_stat))  # pathlib's own look is os.stat without following links
        answer = await client.post("/api/backups/restore", json={"generation": backup})
        assert answer.status_code == 200, answer.text
        assert {p["name"] for p in (await client.get("/api/projects")).json()["projects"]} == {"General", "Kept"}
        assert backups_module._journal_file(data) == {}  # what is there cannot be told: unreadable, not nothing
    monkeypatch.undo()


def a_read_failing_while_a_restore_starts(patch):
    """Every read of the journal after a restore's admission and before its swap fails, as a read that meets an I/O
    error does (unreadable): what the restore does with the journal must come from its one read."""
    real_stage, real_forward, real_read, starting = (backups_module._stage, backups_module._forward,
                                                     backups_module._journal_file, [])

    def stage(*args):
        real_stage(*args)
        starting.append(True)

    def forward(*args):
        starting.clear()
        return real_forward(*args)

    patch.setattr(backups_module, "_stage", stage)
    patch.setattr(backups_module, "_forward", forward)
    patch.setattr(backups_module, "_journal_file", lambda data_dir: {} if starting else real_read(data_dir))


async def test_a_read_that_fails_while_a_restore_starts_never_limits_a_folder_whose_journal_was_committed(tmp_path):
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
            a_read_failing_while_a_restore_starts(patch)
            failing_recovery(patch, 1)  # the restored app cannot start: it is put back
            second = await client.post("/api/backups/restore", json={"generation": backup})
        assert (second.status_code, second.json()["code"]) == (500, "restore_failed")
        assert "database_damaged" not in (await client.get("/api/health")).json()  # it runs on
    async with started(data, setup=False) as client:  # and the launch writes the first restore's row
        assert "database_damaged" not in (await client.get("/api/health")).json()
        assert [row["id"] for row in await restore_audits(client)] == [first.json()["id"]]


async def test_a_read_that_fails_while_a_restore_starts_loses_no_audit_row_a_record_holds(tmp_path):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    row = {"id": "a-restore-a-launch-put-back", "interrupted": True, "finished": "back"}
    (data / "backups" / backups_module.JOURNAL).write_text(json.dumps({"audits": [row]}))
    async with started(data, setup=False) as client:
        with pytest.MonkeyPatch.context() as patch:
            a_read_failing_while_a_restore_starts(patch)
            answer = await client.post("/api/backups/restore", json={"generation": backup})
        assert answer.status_code == 200, answer.text
        assert [audit["id"] for audit in await restore_audits(client)] == [row["id"], answer.json()["id"]]


async def test_a_put_back_in_process_acts_on_the_journal_whose_id_it_checked(tmp_path, monkeypatch):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    real_open, real_read, real_back, given = (backups_module.Database, backups_module._read_journal,
                                              backups_module._back, [])

    def read_then_another(data_dir):  # a second read would find another restore's journal
        journal = real_read(data_dir)
        read_then_another.reads += 1
        return journal if read_then_another.reads == 1 or not journal else {**journal, "id": "another restore"}

    def cannot_open_once(*args, **kwargs):  # the swap is done: from here the journal is read for the put back
        if not given:
            given.append(None)
            read_then_another.reads = 0
            monkeypatch.setattr(backups_module, "_read_journal", read_then_another)
            raise RuntimeError("the restored database cannot be opened")
        return real_open(*args, **kwargs)

    def back(data_dir, journal, audit=False):
        given.append(journal["id"])
        return real_back(data_dir, journal, audit)

    async with started(data, setup=False) as client:
        monkeypatch.setattr(backups_module, "Database", cannot_open_once)
        monkeypatch.setattr(backups_module, "_back", back)
        answer = await client.post("/api/backups/restore", json={"generation": backup})
        assert (answer.status_code, answer.json()["code"]) == (500, "restore_failed")
    assert len(given) == 2 and given[1] != "another restore"  # its own journal, as read when its id was checked


async def test_a_launch_that_puts_a_replayed_restore_back_acts_on_the_journal_it_read(tmp_path, monkeypatch):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    await asyncio.to_thread(run_child, data, "forward", backup)
    restore_id = json.loads((data / "backups" / backups_module.JOURNAL).read_bytes())["id"]
    real_read = backups_module._read_journal

    def read_then_another(data_dir):  # a second read would find another restore's journal
        journal = real_read(data_dir)
        read_then_another.reads += 1
        return journal if read_then_another.reads == 1 or not journal else {**journal, "id": "another restore"}

    read_then_another.reads = 0
    monkeypatch.setattr(backups_module, "_read_journal", read_then_another)
    failing_recovery(monkeypatch, 1)  # the replay cannot run: the launch puts it back, with its own row
    async with started(data, setup=False) as client:
        rows = await restore_audits(client)
    assert [(row["id"], row["finished"]) for row in rows] == [(restore_id, "back")]


async def test_a_restore_reads_the_journal_once_from_its_admission_to_its_own_journal(tmp_path, monkeypatch):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    real_read, real_forward, reads, by_then = backups_module._journal_file, backups_module._forward, [], []

    def read(data_dir):
        reads.append(True)
        return real_read(data_dir)

    def forward(data_dir, journal):  # its own journal is written: the reads so far
        by_then.append(len(reads))
        return real_forward(data_dir, journal)

    async with started(data, setup=False) as client:
        monkeypatch.setattr(backups_module, "_journal_file", read)
        monkeypatch.setattr(backups_module, "_forward", forward)
        answer = await client.post("/api/backups/restore", json={"generation": backup})
        assert answer.status_code == 200, answer.text
    assert by_then == [1]


JUNK = [{"id": [1]}, 1, {"id": 5}, {"id": None}, {"id": None}, {"id": {"a": 1}}, {"id": "row"}]


@pytest.mark.parametrize("earlier", ["with an earlier journal", "with none"])
async def test_the_rows_inside_an_earlier_journal_are_carried_as_a_restores_are(tmp_path, earlier):
    data = tmp_path / "data"
    (data / "backups").mkdir(parents=True)
    first = {**WHOLE, "id": "a", "audits": JUNK}
    journal = {**WHOLE, "id": "b", "audits": JUNK}
    if earlier == "with an earlier journal":
        journal["replaced"] = first
    (data / "backups" / backups_module.JOURNAL).write_text(json.dumps(journal))
    put_back = backups_module._back_from_journal(data, True, backups_module._read_journal(data))  # as at launch
    rows = [{"id": "row"}, {"id": "b", "interrupted": True, "finished": "back"}]
    assert put_back == ({**first, "audits": rows} if earlier == "with an earlier journal" else
                        {**journal, "direction": "done", "audits": rows})
    assert backups_module._read_journal(data) == put_back


@pytest.mark.parametrize("journal", ["committed", "replayed"])
async def test_a_launch_writes_only_the_rows_of_a_journal_it_can_write(tmp_path, journal):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    path = data / "backups" / backups_module.JOURNAL
    if journal == "committed":
        path.write_text(json.dumps({**WHOLE, "direction": "done", "audits": JUNK}))
    else:  # a restore killed in its swap, whose journal carries the rows: the launch finishes it forward
        await asyncio.to_thread(run_child, data, "forward", backup)
        path.write_text(json.dumps({**json.loads(path.read_bytes()), "audits": JUNK}))
    replayed = None if journal == "committed" else json.loads(path.read_bytes())["id"]
    async with started(data, setup=False) as client:
        assert [row["id"] for row in await restore_audits(client)] == ["row", *([replayed] if replayed else [])]
    assert not path.exists()  # ended: no row left that can never be written


def held_after_its_first_read(patch):
    """The first restore request's reading of the journal returns only when released: (read, release). The request has
    its reading and is delayed before it resumes."""
    real, read, release, calls = backups_module._replay_pending, threading.Event(), threading.Event(), []

    def pending(data_dir):
        calls.append(True)
        found = real(data_dir)
        if len(calls) == 1:
            read.set()
            assert release.wait(30)
        return found

    patch.setattr(backups_module, "_replay_pending", pending)
    return read, release


def only_for(patch, generation):
    """True while the restore of generation is the one putting its backup in place or back."""
    real, now = backups_module._put_in_place, {}

    def put(data_dir, staged, aside, restore_id, audits=(), listed=None, generation_=None, **more):
        now["generation"] = generation_
        return real(data_dir, staged, aside, restore_id, audits, listed, generation_, **more)

    patch.setattr(backups_module, "_put_in_place", put)
    return lambda: now.get("generation") == generation


async def test_a_restore_delayed_at_its_reading_holds_the_lock_while_another_would_be_interrupted(tmp_path):
    # B has read the journal and is delayed; A is asked meanwhile, and would fail before the projects folder goes aside
    # with its put back unpublished. A reading taken before the lock let A run, then B act on a journal it no longer had
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    names = {kept: "Kept", later: "Later"}
    other = next(f"daily/{p.name}" for p in (data / "backups" / "daily").iterdir() if f"daily/{p.name}" != backup)
    with pytest.MonkeyPatch.context() as patch:
        async with started(data, setup=False) as client:
            read, release = held_after_its_first_read(patch)
            for_a = only_for(patch, backup)
            real_move, real_write = backups_module._move, backups_module.write_private

            def move(source, target):  # A fails before the live projects folder goes aside
                if for_a() and source == data / "projects":
                    raise OSError(errno.EIO, "I/O error")
                return real_move(source, target)

            def write(path, payload):  # and A's put back cannot be published
                if for_a() and Path(path).name == backups_module.JOURNAL and b'"direction": "back"' in payload:
                    raise OSError(errno.EIO, "I/O error")
                return real_write(path, payload)

            patch.setattr(backups_module, "_move", move)
            patch.setattr(backups_module, "write_private", write)
            b = asyncio.create_task(client.post("/api/backups/restore", json={"generation": other}))
            try:
                assert await asyncio.to_thread(read.wait, 10)  # B has its reading
                a = await client.post("/api/backups/restore", json={"generation": backup})
            finally:  # however this ends, B ends inside the app's lifespan
                patch.setattr(backups_module, "Database", cannot_open)  # B's restored database cannot be opened
                release.set()
                b = await b
    assert (a.status_code, a.json().get("code")) == (409, "restoring")  # B held the lock: A never ran
    assert (b.status_code, b.json()["code"]) == (500, "restore_failed")
    for _ in range(2):  # no launch runs projects beside folders that are not theirs
        async with started(data, setup=False) as client:
            assert await launched(client, data, names) == {"limited": "normal", "projects served": [
                "General", "Kept", "Later"], "project folders": ["Kept", "Later"]}


async def test_a_restore_delayed_at_its_reading_holds_the_lock_while_another_would_commit_without_its_row(tmp_path):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    other = next(f"daily/{p.name}" for p in (data / "backups" / "daily").iterdir() if f"daily/{p.name}" != backup)
    with pytest.MonkeyPatch.context() as patch:
        async with started(data, setup=False) as client:
            read, release = held_after_its_first_read(patch)
            for_a, real_audit = only_for(patch, backup), backups_module._audit_restore

            def audit(conn, record):  # A's audit row cannot be written
                if for_a():
                    raise OSError(errno.EIO, "I/O error")
                return real_audit(conn, record)

            patch.setattr(backups_module, "_audit_restore", audit)
            b = asyncio.create_task(client.post("/api/backups/restore", json={"generation": other}))
            try:
                assert await asyncio.to_thread(read.wait, 10)
                a = await client.post("/api/backups/restore", json={"generation": backup})
            finally:  # however this ends, B ends inside the app's lifespan
                release.set()
                b = await b
    async with started(data, setup=False) as client:
        rows = [row["id"] for row in await restore_audits(client)]
    assert (a.status_code, a.json().get("code")) == (409, "restoring") and b.status_code == 200, b.text
    assert rows == [b.json()["id"]]  # every restore answered as done has its audit row


async def test_two_restores_asked_at_once_one_delayed_at_its_reading_are_answered_200_and_409(tmp_path):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    with pytest.MonkeyPatch.context() as patch:
        async with started(data, setup=False) as client:
            read, release = held_after_its_first_read(patch)
            first = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
            try:
                assert await asyncio.to_thread(read.wait, 10) and client.state["restore_lock"].locked()
                second = await client.post("/api/backups/restore", json={"generation": backup})
            finally:  # however this ends, the first request ends inside the app's lifespan
                release.set()
                first = await first
    assert sorted((r.status_code, r.json().get("code")) for r in (first, second)) == [(200, None), (409, "restoring")]


X = "backups/.staging/x"
AS_WRITTEN = {  # whole: a journal the writers write, in any spelling of its folders an earlier build replayed
    "as written": WHOLE,
    "a . part": {**WHOLE, "staged": f"{X}/./restore"},
    "a doubled slash": {**WHOLE, "staged": "backups//.staging/x/restore"},
    "a closing slash": {**WHOLE, "aside": f"{X}/replaced/"},
    "./ before backups": {**WHOLE, "staged": f"./{X}/restore"},
    "a damaged copy set aside": {**WHOLE, "aside": "backups/damaged/20261211T000000000000Z"},
    "the backups listed before it": {**WHOLE, "listed": ["20261211T000000000000Z"], "generation": None},
    "an earlier journal": {**WHOLE, "replaced": {**WHOLE, "id": "a"}},
    "an earlier one that could not be read": {**WHOLE, "replaced": {}},
    "an earlier record an older build kept": {**WHOLE, "replaced": {"audits": [{"id": "row"}]}},
}
NEVER_WRITTEN = {  # unreadable: no writer writes it, and a replay, a put back or a purge would act on it
    "the staging root as its folder": {**WHOLE, "staged": "backups/.staging"},
    "an automatic backup as its folder": {**WHOLE, "staged": "backups/daily/20261211T000000000000Z"},
    "the automatic backups as its set-aside folder": {**WHOLE, "aside": "backups/daily"},
    "a .. in its folder": {**WHOLE, "aside": "backups/.staging/../replaced"},
    "staged in a set-aside folder's form": {**WHOLE, "staged": "backups/.staging/x/replaced"},
    "staged in a damaged copy's form": {**WHOLE, "staged": "backups/damaged/20261211T000000000000Z"},
    "a part after restore": {**WHOLE, "staged": "backups/.staging/x/restore/more"},
    "a second part that is not the staging folder": {**WHOLE, "staged": "backups/daily/x/restore"},
    "a part below a damaged copy's name": {**WHOLE, "aside": "backups/damaged/20261211T000000000000Z/more"},
    "the staging folder's name in another case": {**WHOLE, "staged": "backups/.STAGING/x/restore"},
    "restore in another case": {**WHOLE, "staged": "backups/.staging/x/Restore"},
    "an earlier journal that is null": {**WHOLE, "replaced": None},
    "an earlier journal that is a list": {**WHOLE, "replaced": []},
    "no id": {key: value for key, value in WHOLE.items() if key != "id"},
    "an id that is a list": {**WHOLE, "id": []},
    "an id that is a number": {**WHOLE, "id": 7},
    "no live_database": {key: value for key, value in WHOLE.items() if key != "live_database"},
    "a live_database that is a string": {**WHOLE, "live_database": "no"},
    "a live_database that is 0": {**WHOLE, "live_database": 0},
    "a live_database that is 1": {**WHOLE, "live_database": 1},
    "no live": {key: value for key, value in WHOLE.items() if key != "live"},
    "a live that is a string": {**WHOLE, "live": "projects"},
    "no backup": {key: value for key, value in WHOLE.items() if key != "backup"},
    "a listed that is a string": {**WHOLE, "listed": "abc"},
    "a listed that is null": {**WHOLE, "listed": None},
    "a listed of numbers": {**WHOLE, "listed": [1]},
}


@pytest.mark.parametrize("kind", [*AS_WRITTEN, *NEVER_WRITTEN])
@pytest.mark.parametrize("direction", ["forward", "back", "done"])
async def test_a_whole_journal_is_one_the_writers_write_in_every_field_a_caller_relies_on(tmp_path, kind, direction):
    data = tmp_path / "data"
    staging = data / "backups" / backups_module.STAGING
    for folder in ("x", "left"):
        (staging / folder / "restore").mkdir(parents=True)
    said = {**(AS_WRITTEN.get(kind) or NEVER_WRITTEN[kind]), "direction": direction}
    path = data / "backups" / backups_module.JOURNAL
    path.write_text(json.dumps(said))
    if kind in AS_WRITTEN:
        assert backups_module._read_journal(data) == said
        assert backups_module._replay_pending(data)[0] == (direction != "done")
    else:  # for every caller: the launch is limited, a put back refused, a purge removes nothing
        found = at(path)
        assert backups_module._read_journal(data) == {} and backups_module._replay_pending(data)[0]
        with pytest.raises(RuntimeError):
            backups_module.finish_interrupted_restore(data)
        with pytest.raises(RuntimeError):
            backups_module._back_from_journal(data, True, backups_module._journal_file(data))
        assert backups_module._purge_staging(data) == (0, 2) and at(path) == found
        assert sorted(p.name for p in staging.iterdir()) == ["left", "x"]


A = {**WHOLE, "id": "a", "audits": [{"id": "row"}], "staged": "backups/.staging/a/restore",
     "aside": "backups/.staging/a/replaced"}
NOT_KEPT = {  # an earlier journal no restore keeps: not whole, or done
    **NEVER_WRITTEN,
    "done": {**A, "direction": "done"},
    "done, and its id a list": {**A, "direction": "done", "id": []},
    "a listed that is null, where the journal over it has a list": {**A, "listed": None},
}


@pytest.mark.parametrize("kind", ["as a restore keeps it", *NOT_KEPT])
@pytest.mark.parametrize("depth", [2, 3])
@pytest.mark.parametrize("caller", ["a launch over a back journal", "a launch whose replay failed", "in process"])
async def test_an_earlier_journal_a_put_back_writes_back_passes_the_readers_check_or_only_its_record_goes_back(
        tmp_path, caller, depth, kind):
    # The earlier journal a restore keeps is the one journal acted on that was not just read from the path: one that
    # says "done", or is not whole, must never be taken as committed by whoever the put back hands it to
    data = tmp_path / "data"
    (data / "backups" / backups_module.STAGING).mkdir(parents=True)
    path, innermost = data / "backups" / backups_module.JOURNAL, NOT_KEPT.get(kind, A)
    back, journal = caller == "a launch over a back journal", innermost
    for name in ("b", "c")[:depth - 1]:  # each restore over the last, in the direction the caller finds
        journal = {**WHOLE, "id": name, "audits": [], "listed": ["one"], "staged": f"backups/.staging/{name}/restore",
                   "aside": f"backups/.staging/{name}/replaced", "direction": "back" if back else "forward",
                   "replaced": journal}
    path.write_text(json.dumps(journal))
    try:
        handed = (backups_module.finish_interrupted_restore(data) if back else
                  backups_module._back_from_journal(data, caller != "in process", backups_module._read_journal(data)))
    except RuntimeError:  # the launch read what the put back left, and is limited
        handed = {}
    assert handed is not None and handed.get("direction") != "done"  # never ended, never taken as committed
    left = json.loads(path.read_bytes())
    if not back and depth == 3:  # one put back: the middle journal is back as it was kept, the innermost inside it
        assert left["id"] == "b" and left["replaced"] == innermost
    elif kind == "as a restore keeps it":  # the whole earlier journal is back
        assert {**left, "audits": None} == {**A, "audits": None} and backups_module._read_journal(data) == left
    else:  # only the record of the rows goes back, which no reader takes as a whole journal
        assert set(left) == {"audits"} and backups_module._read_journal(data) == {}
    if caller != "in process" and (back or depth == 2):  # a launch's put backs leave their rows, in their order
        own = [{"id": name, "interrupted": True, "finished": "back"} for name in reversed(("b", "c")[:depth - 1])]
        assert left["audits"][-len(own):] == own


def said(data):
    """The journal's bytes as JSON, or None when there is none."""
    path = data / "backups" / backups_module.JOURNAL
    return json.loads(path.read_bytes()) if path.exists() else None


def mixed(now):
    """A launch that serves projects beside folders that are not theirs: a half-applied folder running."""
    served = [name for name in now["projects served"] if name != "General"]
    return now["limited"] == "normal" and now["project folders"] != served


async def two_failed_restores(data, second, edit=None):
    """A is interrupted in its swap (database and settings in, projects not) and cannot be put back: its forward
    journal stays. B, over it, fails as second says: "its put back is interrupted" leaves B's back journal over A's;
    "its swap is interrupted" leaves B's forward journal over A's; "in process" lets B's put back run after edit has
    changed, on disk, the earlier journal B's own journal keeps. Returns the folder names."""
    backup, kept, later = await prepare(data)
    names = {kept: "Kept", later: "Later"}
    other = next(f"daily/{p.name}" for p in (data / "backups" / "daily").iterdir() if f"daily/{p.name}" != backup)
    with pytest.MonkeyPatch.context() as patch:
        async with started(data, setup=False) as client:
            for_a = only_for(patch, backup)
            real_move, real_write = backups_module._move, backups_module.write_private
            real_back = backups_module._back

            def move(source, target):  # A's swap stops before the projects folder goes aside; so does B's, if asked
                if source == data / "projects" and (for_a() or second == "its swap is interrupted"):
                    raise OSError(errno.EIO, "I/O error")
                return real_move(source, target)

            def write(path, payload):  # no put back can be published: A's, or B's when its swap is interrupted
                if Path(path).name == backups_module.JOURNAL and b'"direction": "back"' in payload and (
                        for_a() or second == "its swap is interrupted"):
                    raise OSError(errno.EIO, "I/O error")
                return real_write(path, payload)

            def back(data_dir, journal, audit=False):  # B's put back writes its direction and stops, if asked
                if second == "its put back is interrupted" and not for_a():
                    real_write(data_dir / "backups" / backups_module.JOURNAL,
                               json.dumps({**journal, "direction": "back"}).encode())
                    raise OSError(errno.EIO, "I/O error")
                return real_back(data_dir, journal, audit)

            def cannot_open_after_the_edit(*args, **kwargs):  # B's swap is done: its restored database cannot open
                if edit is not None and second == "in process":
                    journal = said(data)
                    (data / "backups" / backups_module.JOURNAL).write_text(
                        json.dumps({**journal, "replaced": edit(journal["replaced"])}))
                raise RuntimeError("the restored database cannot be opened")

            patch.setattr(backups_module, "_move", move)
            patch.setattr(backups_module, "write_private", write)
            patch.setattr(backups_module, "_back", back)
            a = await client.post("/api/backups/restore", json={"generation": backup})
            assert (a.status_code, a.json()["code"]) == (500, "restore_interrupted")
            patch.setattr(backups_module, "Database", cannot_open_after_the_edit)
            b = await client.post("/api/backups/restore", json={"generation": other})
            assert b.status_code == 500, b.text
    if edit is not None and second != "in process":
        journal = said(data)
        (data / "backups" / backups_module.JOURNAL).write_text(
            json.dumps({**journal, "replaced": edit(journal["replaced"])}))
    return names


EARLIER_EDITED = {  # the earlier journal B's journal keeps, changed by hand
    "as written": None,
    "done, and its id a list": lambda j: {**j, "direction": "done", "id": []},
    "done and otherwise whole": lambda j: {**j, "direction": "done"},
    "its id a list": lambda j: {**j, "id": []},
    "its listed null": lambda j: {**j, "listed": None},
    "its live a string": lambda j: {**j, "live": "projects"},
}


@pytest.mark.parametrize("earlier", list(EARLIER_EDITED))
@pytest.mark.parametrize("second", ["its put back is interrupted", "its swap is interrupted", "in process"])
async def test_two_failed_restores_never_leave_a_launch_running_a_half_applied_folder(
        tmp_path, monkeypatch, second, earlier):
    data = tmp_path / "data"
    names = await two_failed_restores(data, second, EARLIER_EDITED[earlier])
    undo = failing_recovery(monkeypatch, 1) if second == "its swap is interrupted" else None  # B's replay cannot run
    for attempt in range(2):
        async with started(data, setup=False) as client:
            assert not mixed(await launched(client, data, names))  # no launch runs a half-applied folder
        if undo and attempt == 0:
            undo()


WRONG_KIND = {  # one field of a real journal changed to a kind no writer writes
    "no id": lambda j: {k: v for k, v in j.items() if k != "id"},
    "id a list": lambda j: {**j, "id": []},
    "id a number": lambda j: {**j, "id": 7},
    "live a string": lambda j: {**j, "live": "projects"},
    "no live": lambda j: {k: v for k, v in j.items() if k != "live"},
    "no backup": lambda j: {k: v for k, v in j.items() if k != "backup"},
    "no live_database": lambda j: {k: v for k, v in j.items() if k != "live_database"},
    "live_database a string": lambda j: {**j, "live_database": ""},
    "live_database 0": lambda j: {**j, "live_database": 0},
    "live_database 1": lambda j: {**j, "live_database": 1},
    "listed a string": lambda j: {**j, "listed": "abc"},
    "listed null": lambda j: {**j, "listed": None},
    "replaced null": lambda j: {**j, "replaced": None},
    "replaced a list": lambda j: {**j, "replaced": []},
    "aside the automatic backups": lambda j: {**j, "aside": "backups/daily"},
    "staged an automatic backup": lambda j: {**j, "staged": "backups/daily/" + j["generation"].split("/")[1]},
}


@pytest.mark.parametrize("field", list(WRONG_KIND))
@pytest.mark.parametrize("killed", ["in its swap", "in its put back"])
async def test_a_launch_over_a_journal_with_a_field_of_a_kind_no_writer_writes_is_limited_and_moves_nothing(
        tmp_path, killed, field):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    await asyncio.to_thread(run_child, data, "forward" if killed == "in its swap" else "back", backup)
    path = data / "backups" / backups_module.JOURNAL
    path.write_text(json.dumps(WRONG_KIND[field](json.loads(path.read_bytes()))))
    before = files(data)
    async with started(data, setup=False) as client:
        assert (await client.get("/api/projects")).json()["code"] == "restore_interrupted"
    assert files(data) == before  # nothing moved, nothing removed


SPELT = {  # the folders as earlier builds read them: a path's own spelling
    "a . part": lambda j: {**j, "staged": j["staged"].replace("/restore", "/./restore")},
    "a doubled slash": lambda j: {**j, "aside": j["aside"].replace("backups/", "backups//")},
    "a closing slash": lambda j: {**j, "staged": j["staged"] + "/"},
    "./ before backups": lambda j: {**j, "staged": "./" + j["staged"]},
}


@pytest.mark.parametrize("spelling", list(SPELT))
async def test_a_launch_replays_a_journal_whose_folders_are_spelt_as_earlier_builds_replayed_them(tmp_path, spelling):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    await asyncio.to_thread(run_child, data, "forward", backup)
    path = data / "backups" / backups_module.JOURNAL
    journal = SPELT[spelling](json.loads(path.read_bytes()))
    path.write_text(json.dumps(journal))
    async with started(data, setup=False) as client:
        assert await launched(client, data, {kept: "Kept"}) == {
            "limited": "normal", "projects served": ["General", "Kept"], "project folders": ["Kept"]}
        assert [(row["id"], row["finished"]) for row in await restore_audits(client)] == [(journal["id"], "forward")]
    assert not path.exists()
