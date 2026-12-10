"""A folder inside another data folder is never taken as the data folder, at the data-folder screen or at a launch.

A folder lies inside another data folder when a folder above it holds a scholia.sqlite3. That data folder's upkeep
can remove it with the work in it: the retention and purge of its backups (backups/daily/<stamp>,
backups/weekly/<stamp>, damaged copies, a restore's staging), a project's deletion (projects/<id>/). Every backup here
is made by the app's own backup code. The refusal's reason is "inside" (code data_folder_inside).
"""

import asyncio
import errno
import json
import os
import shutil
import sqlite3
import threading
import unicodedata
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend import backups as backups_module, data_folder, desktop
from backend.db import DB_NAME, Database, new_id
from backend.db.database import DAILY_KEPT
from network_guard import register_server
from scholia_app import FakeKeyring, started
from test_backups import archived_run
from test_corruption_restore import damage_the_projects_table
from test_data_folder import _window, apfs


@pytest.fixture(autouse=True)
def _apfs(monkeypatch):
    monkeypatch.setattr(data_folder, "file_system_type", apfs)


@pytest.fixture
def locked(monkeypatch):
    """Every folder the desktop entry takes the lock of: taking it on an existing lock file changes no byte, mode or time
    there, so a refused launch is checked to take none."""
    taken, real = [], desktop.take_lock

    def take_lock(data_dir):
        taken.append(Path(data_dir))
        return real(data_dir)

    monkeypatch.setattr(desktop, "take_lock", take_lock)
    return taken


def nothing_above(folder):
    """What the cases that must be taken assume of the host: no folder above pytest's temporary folder holds an entry
    named scholia.sqlite3, which would refuse every folder below it."""
    assert data_folder._inside_data_folder(folder) is None, f"a folder above {folder} holds {DB_NAME}: run elsewhere"


def failing_lstat(monkeypatch, failing):
    """os.lstat fails with an I/O error for the one path failing, as a fault confined to that entry would."""
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(failing):
            raise OSError(errno.EIO, "Input/output error", os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)


def held(monkeypatch, name, after):
    """Hold the restore's thread at backups.<name> (after it returns, when after) until the test lets it go."""
    reached, go, real = threading.Event(), threading.Event(), getattr(backups_module, name)

    def hold(*args):
        result = real(*args) if after else None
        reached.set()
        go.wait()
        return result if after else real(*args)

    monkeypatch.setattr(backups_module, name, hold)
    return reached, go


def contents(folder):
    """The folder and everything under it, by relative path: mode, modification time and a file's bytes. Whatever
    the app could write there changes one of them: a file written changes its time, and an entry made or removed,
    even made and removed again, changes the time of the folder that held it. Change times are not compared: the
    system can move one without any write (adding an extended attribute)."""
    def state(path):
        info = os.lstat(path)
        return info.st_mode, info.st_mtime_ns, path.read_bytes() if path.is_file() else None
    return {path.relative_to(folder).as_posix(): state(path) for path in [folder, *sorted(folder.rglob("*"))]}


def record_of(default):
    """The location record's bytes, or None when there is none."""
    record = default.parent / data_folder.LOCATION_FILE
    return record.read_bytes() if record.exists() else None


def write_record(default, path):
    """A location record naming path, as a hand edit or the screen of a build before the fix leaves it."""
    record = default.parent / data_folder.LOCATION_FILE
    record.write_text(json.dumps({"path": str(path)}))
    record.chmod(0o600)


def launch(default, then=None):
    """The desktop entry's launch: what it returned and what /api/health said in its window."""
    seen = []
    returned = desktop.run(default, _window(seen, then), keyring_backend=FakeKeyring(), listening=register_server)
    return returned, seen[0]


def weekly_of(owner):
    """A daily backup on each of eight days a month ago, the last of which moves the first to weekly."""
    start = datetime.now(UTC) - timedelta(days=30)
    with Database(owner) as db:
        for day in range(DAILY_KEPT + 1):
            db.backup_if_due(now=start + timedelta(days=day))
    [weekly] = (owner / "backups" / "weekly").iterdir()
    return weekly


def generation_of(owner, kind):
    """A daily or weekly backup generation of the data folder owner, made by its own backup code."""
    if kind == "weekly":
        return weekly_of(owner)
    with Database(owner) as db:
        return db.backup()


def project_names(folder):
    conn = sqlite3.connect((folder / DB_NAME).as_uri() + "?mode=ro", uri=True)
    try:
        return {name for (name,) in conn.execute("SELECT name FROM projects")}
    finally:
        conn.close()


def refused(default, path):
    """The code choose, the screen's function, refuses path with."""
    with pytest.raises(data_folder.FolderRefused) as refusal:
        data_folder.choose(default, str(path))
    return refusal.value.code


def chosen(default, path):
    """None when choose, the screen's function, takes path; else the code it refuses it with."""
    try:
        data_folder.choose(default, str(path))
    except data_folder.FolderRefused as refusal:
        return refusal.code
    return None


def make(http, name):
    assert http.post("/api/projects", json={"name": name}).status_code == 201


# At the screen and at a launch


@pytest.mark.parametrize("owner", ["default", "chosen"])
@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_the_screen_refuses_a_backup_of_the_data_folder_and_leaves_the_record_and_the_backup_as_they_were(
        tmp_path, owner, kind):
    default, made = tmp_path / "Scholia", {}
    folder = default if owner == "default" else tmp_path / "Research" / "Scholia"
    if owner == "chosen":
        folder.parent.mkdir()
        data_folder.choose(default, str(folder))

    def work_then_back_up_now(http):
        make(http, "Thesis")
        made["backup"] = http.post("/api/backups").json()["id"]

    assert launch(default, work_then_back_up_now)[0] == 0
    generation = folder / "backups" / made["backup"] if kind == "daily" else weekly_of(folder)
    os.chmod(folder / DB_NAME, 0o666)  # the next launch refuses the data folder: others could change it
    before, record, answers = contents(generation), record_of(default), {}

    def on_the_screen(http):  # the researcher points it at the backup to get their work back
        answers["chosen"] = http.post("/api/data-folder", json={"path": str(generation)})

    returned, health = launch(default, on_the_screen)
    assert returned == 1 and health["data_folder_problem"] == "unsafe" and health["data_folder"] == str(folder)
    assert answers["chosen"].status_code == 400 and answers["chosen"].json()["code"] == "data_folder_inside"
    assert record_of(default) == record  # none for the default folder; the chosen folder's, byte for byte
    assert contents(generation) == before


@pytest.mark.parametrize("owner", ["default", "another"])
@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_a_launch_whose_record_names_a_backup_refuses_it_and_writes_nothing(tmp_path, locked, owner, kind):
    default = tmp_path / "Scholia"
    generation = generation_of(default if owner == "default" else tmp_path / "Owner", kind)
    write_record(default, generation)
    before, record = contents(generation), record_of(default)
    returned, health = launch(default)
    assert returned == 1 and health["data_folder_problem"] == "inside" and health["data_folder"] == str(generation)
    assert contents(generation) == before and locked == []
    assert record_of(default) == record


def test_a_backup_an_earlier_build_ran_in_is_refused_untouched_and_a_copy_of_it_outside_opens(tmp_path, monkeypatch,
                                                                                               locked):
    default = tmp_path / "Scholia"
    generation = generation_of(default, "daily")
    write_record(default, generation)
    with monkeypatch.context() as patch:  # an earlier build: every check but this one
        patch.setattr(data_folder, "_inside_data_folder", lambda folder: None)
        returned, health = launch(default, lambda http: make(http, "Recovered"))
    assert returned == 0 and health["data_folder"] == str(generation)
    assert {"scholia.lock", "index", "backups", "logs"} <= {path.name for path in generation.iterdir()}
    before, record = contents(generation), record_of(default)
    locked.clear()
    returned, health = launch(default)
    assert returned == 1 and health["data_folder_problem"] == "inside" and locked == []
    assert contents(generation) == before and record_of(default) == record
    copied = tmp_path / "Recovered work"  # as the refusal says: the whole folder copied outside, then chosen
    shutil.copytree(generation, copied, symlinks=True)
    assert data_folder.choose(default, str(copied)) == copied
    returned, health = launch(default)
    assert returned == 0 and health["data_folder"] == str(copied) and "Recovered" in project_names(copied)


# Folders inside another data folder that are not finished backups


@pytest.mark.parametrize("where", ["New", "backups/New", "backups/.staging/New", "backups/damaged/New",
                                   "projects/<id>/New"])
def test_a_folder_not_made_yet_inside_another_data_folder_is_refused_and_never_made(tmp_path, where):
    default, owner = tmp_path / "Scholia", tmp_path / "Owner"
    generation_of(owner, "daily")
    target = owner / where.replace("<id>", new_id())
    target.parent.mkdir(parents=True, exist_ok=True)  # as a restore, a damaged restore or a new project makes it
    before = contents(target.parent)
    assert refused(default, target) == "data_folder_inside"
    assert not target.exists() and contents(target.parent) == before and record_of(default) is None


def test_a_backup_a_crash_left_half_made_is_refused(tmp_path):
    default, owner = tmp_path / "Scholia", tmp_path / "Owner"
    generation = generation_of(owner, "daily")
    half = generation.with_name(f".{generation.name}.tmp")  # a crash after the database was copied, before backup.json
    shutil.copytree(generation, half)
    (half / "backup.json").unlink()
    before = contents(half)
    assert refused(default, half) == "data_folder_inside"
    assert contents(half) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("after, name", [(False, "restore"), (True, "replaced")])
async def test_a_restores_staging_folders_are_refused(tmp_path, monkeypatch, after, name):
    data, default = tmp_path / "data", tmp_path / "Scholia"
    reached, go = held(monkeypatch, "_put_in_place", after=after)
    async with started(data) as client:
        assert (await client.post("/api/projects", json={"name": "Thesis"})).status_code == 201
        generation = (await client.post("/api/backups")).json()["id"]
        restoring = asyncio.create_task(client.post("/api/backups/restore", json={"generation": generation}))
        try:
            assert await asyncio.to_thread(reached.wait, 10)
            [staging] = (data / "backups" / ".staging").iterdir()
            assert (staging / name / DB_NAME).exists()
            before = contents(staging / name)
            assert await asyncio.to_thread(refused, default, staging / name) == "data_folder_inside"
            assert contents(staging / name) == before
        finally:
            go.set()
        assert (await restoring).status_code == 200


@pytest.mark.asyncio
async def test_a_damaged_copy_a_restore_set_aside_is_refused(tmp_path):
    data, default, project = tmp_path / "data", tmp_path / "Scholia", new_id()

    def a_backup_then_damage():
        with Database(data) as db:
            db.write(lambda conn: conn.execute(
                "INSERT INTO projects (id, name, kind) VALUES (?, 'Good', 'research')", (project,)))
            good = db.backup(now=datetime.now(UTC) - timedelta(days=1))
        damage_the_projects_table(data, project)
        return good

    good = await asyncio.to_thread(a_backup_then_damage)
    async with started(data, setup=False) as client:
        answer = await client.post("/api/backups/restore", json={"generation": f"daily/{good.name}"})
        assert answer.status_code == 200, answer.text
    aside = data / "backups" / answer.json()["damaged_copy"]
    before = contents(aside)
    assert await asyncio.to_thread(refused, default, aside) == "data_folder_inside"
    assert contents(aside) == before


# Other spellings of the same folder


@pytest.mark.parametrize("spelling", ["another case", "decomposed", "a link above", "/System/Volumes/Data"])
def test_other_spellings_of_a_backup_are_refused_at_the_screen_and_at_a_launch(tmp_path, locked, spelling):
    default, owner = tmp_path / "Scholia", tmp_path / "Données"
    generation = generation_of(owner, "daily")
    if spelling == "a link above":
        (tmp_path / "link").symlink_to(owner / "backups")
    path = {"another case": owner / "BACKUPS" / "Daily" / generation.name,
            "decomposed": Path(unicodedata.normalize("NFD", str(generation))),
            "a link above": tmp_path / "link" / "daily" / generation.name,
            "/System/Volumes/Data": Path("/System/Volumes/Data" + str(generation.resolve()))}[spelling]
    if spelling != "a link above":  # the volume's own spellings: another volume may not take them
        try:
            same = str(path) != str(generation) and os.path.samefile(path, generation)
        except OSError:
            same = False
        if not same:
            pytest.skip(f"on this volume, {spelling} does not name the same folder")
    assert os.path.samefile(path, generation)
    before = contents(generation)
    assert refused(default, path) == "data_folder_inside" and record_of(default) is None
    write_record(default, path)
    returned, health = launch(default)
    assert returned == 1 and health["data_folder_problem"] == "inside" and locked == []
    assert contents(generation) == before


@pytest.mark.parametrize("kind", ["a file", "a link to a folder", "a dangling link", "a FIFO"])
def test_a_folder_below_any_entry_of_the_databases_name_but_a_folder_is_refused(tmp_path, kind):
    # the name is what marks a data folder, not what it leads to; a folder of that name is not a database
    default, outer = tmp_path / "Scholia", tmp_path / "Outer"
    outer.mkdir()
    marker = outer / DB_NAME
    {"a file": lambda: marker.write_bytes(b""), "a link to a folder": lambda: marker.symlink_to(tmp_path),
     "a dangling link": lambda: marker.symlink_to(tmp_path / "nowhere"), "a FIFO": lambda: os.mkfifo(marker)}[kind]()
    assert refused(default, outer / "New") == "data_folder_inside"
    assert not (outer / "New").exists()


def test_a_folder_named_like_the_database_is_taken_and_does_not_refuse_the_folders_beside_it(tmp_path, locked):
    default, research = tmp_path / "Scholia", tmp_path / "Research"
    research.mkdir()
    nothing_above(tmp_path)
    named = research / DB_NAME
    assert data_folder.choose(default, str(named)) == named  # made by the screen, a folder, and taken
    assert data_folder.choose(default, str(research / "Other")) == research / "Other"  # beside a folder of that name
    write_record(default, named)
    returned, health = launch(default)
    assert returned == 0 and health["data_folder"] == str(named) and locked == [named]


@pytest.mark.parametrize("step", ["the first link", "a later link"])
def test_a_link_that_passes_through_another_data_folder_at_one_step_is_refused(tmp_path, locked, step):
    # neither the path as written nor the path with every link followed passes through Owner; the path does at the step
    # where the link into Owner's backups is followed
    default, owner, store = tmp_path / "Scholia", tmp_path / "Owner", tmp_path / "Store"
    generation = generation_of(owner, "daily")
    (owner / "backups").rename(store)
    (owner / "backups").symlink_to(store)
    if step == "the first link":
        (tmp_path / "Daily").symlink_to(owner / "backups" / "daily")
        path = tmp_path / "Daily" / generation.name
    else:  # a link to a plain folder first, and in it the link into Owner's backups
        (tmp_path / "Plain").mkdir()
        (tmp_path / "Plain" / "daily").symlink_to(owner / "backups" / "daily")
        (tmp_path / "Hop").symlink_to(tmp_path / "Plain")
        path = tmp_path / "Hop" / "daily" / generation.name
    before = contents(store)
    assert refused(default, path) == "data_folder_inside" and record_of(default) is None
    write_record(default, path)
    returned, health = launch(default)
    assert returned == 1 and health["data_folder_problem"] == "inside" and locked == []
    assert contents(store) == before


def test_a_backup_named_through_its_data_folder_is_refused_when_the_backups_folder_leads_elsewhere(tmp_path, locked):
    # the path as written passes through the data folder, the path with links followed does not
    default, owner, store = tmp_path / "Scholia", tmp_path / "Owner", tmp_path / "Store"
    generation = generation_of(owner, "daily")
    (owner / "backups").rename(store)
    (owner / "backups").symlink_to(store)
    path = owner / "backups" / "daily" / generation.name
    assert refused(default, path) == "data_folder_inside"
    write_record(default, path)
    returned, health = launch(default)
    assert returned == 1 and health["data_folder_problem"] == "inside" and locked == []


def test_a_chosen_folder_that_is_a_loop_of_links_ends_as_an_error_and_nothing_is_made(tmp_path):
    # the error a lookup of the path gives (too many links), which the screen's route answers data_folder_invalid
    default, first, second = tmp_path / "Scholia", tmp_path / "First", tmp_path / "Second"
    first.symlink_to(second)
    second.symlink_to(first)
    with pytest.raises(OSError) as raised:
        data_folder.choose(default, str(first))
    assert raised.value.errno == errno.ELOOP and first.is_symlink() and record_of(default) is None


# A folder above that cannot be looked at


def test_an_error_looking_above_is_answered_unchecked_at_the_screen_and_at_a_launch_with_no_path(
        tmp_path, monkeypatch, caplog, locked):
    default, disk = tmp_path / "Scholia", tmp_path / "Disk"
    study = disk / "Backups" / "Study"
    study.parent.mkdir(parents=True)
    Database(study).close()
    nothing_above(tmp_path)
    assert data_folder.choose(default, str(study)) == study  # taken while every folder above can be looked at
    record, marker = record_of(default), disk / DB_NAME
    failing_lstat(monkeypatch, marker)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    with pytest.raises(data_folder.FolderRefused) as refusal:
        data_folder.choose(default, str(study))
    assert refusal.value.code == "data_folder_unchecked" and record_of(default) == record
    returned, health = launch(default)  # the record names the study: no error leaves the launch, which says why
    assert returned == 1 and health["data_folder_problem"] == "unchecked" and locked == []
    assert str(marker) not in str(refusal.value) + json.dumps(health)
    assert [r.getMessage() for r in caplog.records if r.name == data_folder.log.name] == [
        f"a folder above a chosen data folder could not be checked (OSError, errno {errno.EIO})"] * 2
    assert not any(str(tmp_path) in r.getMessage() for r in caplog.records)


def test_a_database_on_the_path_as_written_is_found_before_an_error_on_the_path_with_links_followed(tmp_path,
                                                                                                    monkeypatch):
    # the forms are looked at in one order, as written first, so the answer does not depend on the order of a set
    default, owner, elsewhere = tmp_path / "Scholia", tmp_path / "Owner", tmp_path / "Elsewhere"
    generation_of(owner, "daily")
    elsewhere.mkdir()
    (owner / "link").symlink_to(elsewhere)
    failing_lstat(monkeypatch, elsewhere / DB_NAME)
    assert refused(default, owner / "link" / "New") == "data_folder_inside"


# What must still be taken, and what the rule refuses that nothing would remove


@pytest.mark.asyncio
async def test_a_real_data_folder_after_restores_its_copy_and_backups_copied_or_unpacked_outside_are_taken(tmp_path):
    data, destination, default = tmp_path / "data", tmp_path / "chosen", tmp_path / "Scholia"
    destination.mkdir()
    await asyncio.to_thread(nothing_above, tmp_path)
    async with started(data) as client:
        assert (await client.post("/api/projects", json={"name": "Thesis"})).status_code == 201
        generation = (await client.post("/api/backups")).json()["id"]
        assert (await client.post("/api/backups/restore", json={"generation": generation})).status_code == 200
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert run.status == "succeeded", run
        assert (await client.post("/api/backups/restore", json={"file": run.result["file"]})).status_code == 200
    copied, generation_copied, unpacked = tmp_path / "Copied", tmp_path / "Copied backup", tmp_path / "Unpacked"
    shutil.copytree(data, copied, symlinks=True)  # moved to another place in Finder, as the data-folder screen says
    shutil.copytree(data / "backups" / generation, generation_copied)
    unpacked.mkdir(mode=0o700)
    with zipfile.ZipFile(run.result["file"]) as archive:  # a full backup unpacked by hand
        archive.extractall(unpacked)
    for folder in (data, copied, generation_copied, unpacked):  # off the event loop, as the app's own checks run
        assert await asyncio.to_thread(data_folder.database_problem, folder) is None
        assert await asyncio.to_thread(data_folder.choose, default, str(folder)) == folder
        returned, health = await asyncio.to_thread(launch, default)  # and opened from that record
        assert returned == 0 and health["data_folder"] == str(folder) and "data_folder_problem" not in health
    assert await asyncio.to_thread(data_folder.choose, default, str(default)) == default  # the default chosen back
    assert record_of(default) is None


def test_a_data_folder_under_a_folder_named_backups_is_taken_until_a_loose_database_file_sits_above_it(tmp_path):
    default, disk = tmp_path / "Scholia", tmp_path / "Disk"
    nothing_above(tmp_path)
    study = disk / "Backups" / "Study"
    study.parent.mkdir(parents=True)
    Database(study).close()
    assert data_folder.choose(default, str(study)) == study
    (disk / DB_NAME).write_bytes((study / DB_NAME).read_bytes())  # a loose copy: nothing would remove the study
    assert refused(default, study) == "data_folder_inside"  # the rule's cost, refused all the same
    assert data_folder.located(default) == study  # the earlier choice stays


@pytest.mark.skipif(os.getuid() == 0, reason="root searches any folder")
def test_a_folder_whose_parent_cannot_be_searched_gets_the_existing_answer_and_is_not_made(tmp_path):
    # Whether a database is above cannot be told, so the rule does not take the folder (unchecked). The screen's choice
    # meets the error first in its synced check, as before this rule, and the route answers data_folder_invalid
    default, closed = tmp_path / "Scholia", tmp_path / "Closed"
    closed.mkdir(mode=0o700)
    closed.chmod(0o600)
    try:
        try:
            os.lstat(closed / "New")
        except FileNotFoundError:
            pytest.fail("the temporary folder's volume does not enforce a folder's permissions, which this test needs")
        except PermissionError:
            pass
        assert data_folder._inside_data_folder(closed / "New")[0] == "unchecked"
        with pytest.raises(PermissionError):
            data_folder.choose(default, str(closed / "New"))
    finally:
        closed.chmod(0o700)
    assert not (closed / "New").exists() and record_of(default) is None


# What the refusal keeps: work done after the screen is not removed by the other data folder's upkeep


@pytest.mark.parametrize("removal", ["retention", "purge"])
def test_work_done_after_choosing_a_backup_outlives_the_data_folders_own_backup_removal(tmp_path, removal):
    default, start = tmp_path / "Scholia", datetime.now(UTC) - timedelta(days=30)
    with Database(default) as db:
        for day in range(2):
            db.backup_if_due(now=start + timedelta(days=day))
    generation = sorted((default / "backups" / "daily").iterdir())[-1]  # the newer of the two: the day before
    code = chosen(default, generation)  # the screen's function; refused, the data folder opens
    before = contents(generation)
    returned, health = launch(default, lambda http: make(http, "Recovered"))
    worked_in = Path(health["data_folder"])
    if code is not None:
        assert code == "data_folder_inside" and worked_in == default and contents(generation) == before
    data_folder.choose(default, str(default))  # back to the data folder itself
    with Database(default) as db:
        if removal == "purge":  # "Delete everywhere including backups"
            db.purge_backups(now=start + timedelta(days=2))
        else:  # a week of daily backups, as the launch or the idle check takes them
            for day in range(2, 2 + DAILY_KEPT):
                db.backup_if_due(now=start + timedelta(days=day))
    assert (worked_in / DB_NAME).is_file() and "Recovered" in project_names(worked_in), (
        f"the work was done in {worked_in.relative_to(tmp_path)}, which the data folder's {removal} removed")
    assert not generation.exists()  # the data folder's own retention and purge still remove its old backup


def test_work_done_after_choosing_a_folder_in_a_project_outlives_that_projects_deletion(tmp_path):
    default, made = tmp_path / "Scholia", {}

    def a_project(http):
        made["project"] = http.post("/api/projects", json={"name": "Thesis"}).json()["id"]

    assert launch(default, a_project)[0] == 0
    project_folder = default / "projects" / made["project"]
    code = chosen(default, project_folder / "Recovered")  # a new folder: the screen makes it when it takes it
    returned, health = launch(default, lambda http: make(http, "Recovered"))
    worked_in = Path(health["data_folder"])
    assert code in (None, "data_folder_inside")  # refused, the data folder opens instead
    data_folder.choose(default, str(default))  # back to the data folder itself, where the project is deleted
    returned, health = launch(default, lambda http: http.delete(f"/api/projects/{made['project']}").raise_for_status())
    assert returned == 0 and not project_folder.exists()
    assert (worked_in / DB_NAME).is_file() and "Recovered" in project_names(worked_in), (
        f"the work was done in {worked_in.relative_to(tmp_path)}, which the project's deletion removed")
