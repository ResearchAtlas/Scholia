"""A folder inside another data folder is never taken as the data folder, at the data-folder screen or at a launch.

A folder lies inside another data folder when a folder above it holds a scholia.sqlite3. That data folder's upkeep
can remove it with the work in it: the retention and purge of its backups (backups/daily/<stamp>,
backups/weekly/<stamp>, damaged copies, a restore's staging), a project's deletion (projects/<id>/). Every backup here
is made by the app's own backup code. The refusal's reason is "inside" (code data_folder_inside).
"""

import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import unicodedata
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend import data_folder, desktop
from backend.db import DB_NAME, Database, new_id
from backend.db.database import DAILY_KEPT
from network_guard import register_server
from scholia_app import FakeKeyring, started
from test_backups import archived_run, held_at
from test_corruption_restore import damage_the_projects_table
from test_data_folder import _window, apfs


@pytest.fixture(autouse=True)
def _apfs(monkeypatch):
    monkeypatch.setattr(data_folder, "file_system_type", apfs)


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
def test_a_launch_whose_record_names_a_backup_refuses_it_and_writes_nothing(tmp_path, owner, kind):
    default = tmp_path / "Scholia"
    generation = generation_of(default if owner == "default" else tmp_path / "Owner", kind)
    write_record(default, generation)
    before, record = contents(generation), record_of(default)
    returned, health = launch(default)
    assert returned == 1 and health["data_folder_problem"] == "inside" and health["data_folder"] == str(generation)
    assert contents(generation) == before
    assert record_of(default) == record


def test_a_backup_an_earlier_build_ran_in_is_refused_untouched_and_a_copy_of_it_outside_opens(tmp_path, monkeypatch):
    default = tmp_path / "Scholia"
    generation = generation_of(default, "daily")
    write_record(default, generation)
    fixed = data_folder.database_problem

    def earlier_build(folder):
        held = fixed(folder)
        return None if held and held[0] == "inside" else held

    with monkeypatch.context() as patch:
        patch.setattr(data_folder, "database_problem", earlier_build)
        returned, health = launch(default, lambda http: make(http, "Recovered"))
    assert returned == 0 and health["data_folder"] == str(generation)
    assert {"scholia.lock", "index", "backups", "logs"} <= {path.name for path in generation.iterdir()}
    before, record = contents(generation), record_of(default)
    returned, health = launch(default)
    assert returned == 1 and health["data_folder_problem"] == "inside"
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
@pytest.mark.parametrize("held, name", [(False, "restore"), (True, "replaced")])
async def test_a_restores_staging_folders_are_refused(tmp_path, monkeypatch, held, name):
    data, default = tmp_path / "data", tmp_path / "Scholia"
    reached, go = held_at(monkeypatch, "_put_in_place", after=held)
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
def test_other_spellings_of_a_backup_are_refused_at_the_screen_and_at_a_launch(tmp_path, spelling):
    default, owner = tmp_path / "Scholia", tmp_path / "Données"
    generation = generation_of(owner, "daily")
    if spelling == "a link above":
        (tmp_path / "link").symlink_to(owner / "backups")
    path = {"another case": owner / "BACKUPS" / "Daily" / generation.name,
            "decomposed": Path(unicodedata.normalize("NFD", str(generation))),
            "a link above": tmp_path / "link" / "daily" / generation.name,
            "/System/Volumes/Data": Path("/System/Volumes/Data" + str(generation.resolve()))}[spelling]
    try:
        same = str(path) != str(generation) and os.path.samefile(path, generation)
    except OSError:
        same = False
    if not same:
        pytest.skip(f"on this volume, {spelling} does not name the same folder")
    before = contents(generation)
    assert refused(default, path) == "data_folder_inside" and record_of(default) is None
    write_record(default, path)
    returned, health = launch(default)
    assert returned == 1 and health["data_folder_problem"] == "inside"
    assert contents(generation) == before


def test_a_folder_below_one_whose_database_is_a_dangling_link_is_refused(tmp_path):
    # the name is what marks a data folder, not what it leads to
    default, outer = tmp_path / "Scholia", tmp_path / "Outer"
    outer.mkdir()
    (outer / DB_NAME).symlink_to(tmp_path / "nowhere")
    assert refused(default, outer / "New") == "data_folder_inside"
    assert not (outer / "New").exists()


def test_a_backup_named_through_its_data_folder_is_refused_when_the_backups_folder_leads_elsewhere(tmp_path):
    # the path as written passes through the data folder, the path with links followed does not
    default, owner, store = tmp_path / "Scholia", tmp_path / "Owner", tmp_path / "Store"
    generation = generation_of(owner, "daily")
    (owner / "backups").rename(store)
    (owner / "backups").symlink_to(store)
    assert refused(default, owner / "backups" / "daily" / generation.name) == "data_folder_inside"


# What must still be taken, and what the rule refuses that nothing would remove


@pytest.mark.asyncio
async def test_a_real_data_folder_after_restores_its_copy_and_backups_copied_or_unpacked_outside_are_taken(tmp_path):
    data, destination, default = tmp_path / "data", tmp_path / "chosen", tmp_path / "Scholia"
    destination.mkdir()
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
    assert await asyncio.to_thread(data_folder.choose, default, str(default)) == default  # the default chosen back
    assert record_of(default) is None


def test_a_data_folder_under_a_folder_named_backups_is_taken_until_a_loose_database_file_sits_above_it(tmp_path):
    default, disk = tmp_path / "Scholia", tmp_path / "Disk"
    study = disk / "Backups" / "Study"
    study.parent.mkdir(parents=True)
    Database(study).close()
    assert data_folder.choose(default, str(study)) == study
    (disk / DB_NAME).write_bytes((study / DB_NAME).read_bytes())  # a loose copy: nothing would remove the study
    assert refused(default, study) == "data_folder_inside"  # the rule's cost, refused all the same
    assert data_folder.located(default) == study  # the earlier choice stays


@pytest.mark.skipif(os.getuid() == 0, reason="root searches any folder")
def test_a_folder_whose_parent_cannot_be_searched_gets_the_existing_answer_and_is_not_made(tmp_path):
    # Whether a database is above cannot be told, so the rule raises rather than take the folder. The checks before it
    # already raise there (the synced check's look for the nearest existing folder), and the screen's route answers
    # data_folder_invalid for any such error
    default, locked = tmp_path / "Scholia", tmp_path / "Locked"
    locked.mkdir(mode=0o700)
    locked.chmod(0o600)
    try:
        with pytest.raises(PermissionError):
            data_folder._inside_data_folder(locked / "New")
        with pytest.raises(PermissionError):
            data_folder.choose(default, str(locked / "New"))
    finally:
        locked.chmod(0o700)
    assert not (locked / "New").exists() and record_of(default) is None


# What the refusal keeps: work done after the screen is not removed by the other data folder's upkeep


@pytest.mark.parametrize("removal", ["retention", "purge"])
def test_work_done_after_choosing_a_backup_outlives_the_data_folders_own_backup_removal(tmp_path, removal):
    default, start = tmp_path / "Scholia", datetime.now(UTC) - timedelta(days=30)
    with Database(default) as db:
        for day in range(2):
            db.backup_if_due(now=start + timedelta(days=day))
    generation = sorted((default / "backups" / "daily").iterdir())[-1]  # the newer of the two: the day before
    taken = True
    try:
        data_folder.choose(default, str(generation))  # the screen's function; refused, the data folder opens
    except data_folder.FolderRefused:
        taken = False
    before = contents(generation)
    returned, health = launch(default, lambda http: make(http, "Recovered"))
    worked_in = Path(health["data_folder"])
    if not taken:
        assert worked_in == default and contents(generation) == before  # the launch left the backup as it was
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
    chosen = project_folder / "Recovered"  # a new folder: the screen makes it when it takes it
    with contextlib.suppress(data_folder.FolderRefused):  # refused, the data folder opens instead
        data_folder.choose(default, str(chosen))
    returned, health = launch(default, lambda http: make(http, "Recovered"))
    worked_in = Path(health["data_folder"])
    data_folder.choose(default, str(default))  # back to the data folder itself, where the project is deleted
    returned, health = launch(default, lambda http: http.delete(f"/api/projects/{made['project']}").raise_for_status())
    assert returned == 0 and not project_folder.exists()
    assert (worked_in / DB_NAME).is_file() and "Recovered" in project_names(worked_in), (
        f"the work was done in {worked_in.relative_to(tmp_path)}, which the project's deletion removed")
