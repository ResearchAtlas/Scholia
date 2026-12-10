"""One of the app's own automatic backups is never taken as the data folder.

A backup generation (backups/daily/<stamp> or backups/weekly/<stamp> in a data folder) holds the
database and settings files of one moment, and the data folder it belongs to rotates and purges it.
Every generation here is made by the app's own backup code.
"""

import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend import data_folder, desktop
from backend.db import Database
from backend.db.database import DAILY_KEPT
from network_guard import register_server
from scholia_app import FakeKeyring, started
from test_backups import archived_run
from test_data_folder import _window, apfs

DEFECT = "a backup generation is taken as the data folder and the app runs inside it (older defect, fixed on its own)"


class BackupTakenAsDataFolder(AssertionError):
    """A backup generation was recorded or opened as the data folder, or the work done in one went with it."""


def contents(folder):
    """Everything under folder, by relative path: a file's bytes, None for a folder."""
    return {path.relative_to(folder).as_posix(): path.read_bytes() if path.is_file() else None
            for path in sorted(folder.rglob("*"))}


def generation_of(default, kind):
    """A daily or weekly backup generation of a new data folder at default, made by its own backup code."""
    db = Database(default)
    try:
        if kind == "daily":
            return db.backup()
        start = datetime.now(UTC) - timedelta(days=30)
        for day in range(DAILY_KEPT + 1):  # a daily backup each day: the last one moves the first to weekly
            db.backup_if_due(now=start + timedelta(days=day))
    finally:
        db.close()
    [weekly] = (default / "backups" / "weekly").iterdir()
    return weekly


def project_names(folder):
    conn = sqlite3.connect((folder / "scholia.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:
        return {name for (name,) in conn.execute("SELECT name FROM projects")}
    finally:
        conn.close()


@pytest.mark.xfail(strict=True, raises=BackupTakenAsDataFolder, reason=DEFECT)
def test_the_data_folder_screen_does_not_take_one_of_the_apps_own_backups(tmp_path, monkeypatch):
    monkeypatch.setattr(data_folder, "file_system_type", apfs)
    default, made = tmp_path / "Scholia", {}

    def work_then_back_up_now(http):
        assert http.post("/api/projects", json={"name": "Thesis"}).status_code == 201
        made["backup"] = http.post("/api/backups").json()["id"]

    assert desktop.run(default, _window([], work_then_back_up_now), keyring_backend=FakeKeyring(),
                       listening=register_server) == 0
    generation = default / "backups" / made["backup"]
    assert {"backup.json", "scholia.sqlite3"} <= {path.name for path in generation.iterdir()}
    os.chmod(default / "scholia.sqlite3", 0o666)  # the next launch refuses the data folder: others could change it
    before, seen, answers = contents(generation), [], {}

    def on_the_screen(http):  # the researcher points it at the backup to get their work back
        answers["chosen"] = http.post("/api/data-folder", json={"path": str(generation)}).json()

    assert desktop.run(default, _window(seen, on_the_screen), listening=register_server) == 1
    assert seen[0]["data_folder_problem"] == "unsafe" and seen[0]["data_folder"] == str(default)
    if answers["chosen"].get("ok") is True or data_folder.located(default) != default:
        raise BackupTakenAsDataFolder(f"the screen answered {answers['chosen']}")
    assert answers["chosen"]["code"].startswith("data_folder_")  # which refusal is not decided here
    assert contents(generation) == before


@pytest.mark.xfail(strict=True, raises=BackupTakenAsDataFolder, reason=DEFECT)
@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_a_launch_whose_record_names_one_of_the_apps_own_backups_does_not_open_it(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(data_folder, "file_system_type", apfs)
    default = tmp_path / "Scholia"
    generation = generation_of(default, kind)
    record = default.parent / data_folder.LOCATION_FILE  # edited by hand, or written by the screen of an earlier build
    record.write_text(json.dumps({"path": str(generation)}))
    record.chmod(0o600)
    before, seen = contents(generation), []
    opened = desktop.run(default, _window(seen), keyring_backend=FakeKeyring(), listening=register_server)
    added = sorted({name.split("/")[0] for name in contents(generation)} - {name.split("/")[0] for name in before})
    if opened != 1 or contents(generation) != before:
        raise BackupTakenAsDataFolder(f"the launch returned {opened}, ran in {seen[0]['data_folder']!r}"
                                      f" with problem {seen[0].get('data_folder_problem')!r}, and added {added} there")
    assert seen[0]["data_folder_problem"] and seen[0]["data_folder"] == str(generation)


@pytest.mark.xfail(strict=True, raises=BackupTakenAsDataFolder, reason=DEFECT)
@pytest.mark.parametrize("removal", ["retention", "purge"])
def test_work_done_after_choosing_a_backup_outlives_the_data_folders_own_backup_removal(tmp_path, monkeypatch,
                                                                                         removal):
    monkeypatch.setattr(data_folder, "file_system_type", apfs)
    default, start = tmp_path / "Scholia", datetime.now(UTC) - timedelta(days=30)
    db = Database(default)
    for day in range(2):
        db.backup_if_due(now=start + timedelta(days=day))
    db.close()
    generation = sorted((default / "backups" / "daily").iterdir())[-1]  # the newer of the two: the day before
    with contextlib.suppress(data_folder.FolderRefused):  # the screen's function; if it refuses, the data folder opens
        data_folder.choose(default, str(generation))
    seen = []

    def work(http):
        assert http.post("/api/projects", json={"name": "Recovered"}).status_code == 201

    assert desktop.run(default, _window(seen, work), keyring_backend=FakeKeyring(), listening=register_server) == 0
    worked_in = Path(seen[0]["data_folder"])
    data_folder.choose(default, str(default))  # back to the data folder itself
    db = Database(default)
    try:
        if removal == "purge":  # "Delete everywhere including backups"
            db.purge_backups(now=start + timedelta(days=2))
        else:  # a week of daily backups, as the launch or the idle check takes them
            for day in range(2, 2 + DAILY_KEPT):
                db.backup_if_due(now=start + timedelta(days=day))
    finally:
        db.close()
    if not (worked_in / "scholia.sqlite3").is_file() or "Recovered" not in project_names(worked_in):
        raise BackupTakenAsDataFolder(f"the work was done in {worked_in.relative_to(tmp_path)}; after the data"
                                      f" folder's {removal} that folder exists: {worked_in.exists()}")


@pytest.mark.asyncio
async def test_a_data_folder_after_its_restores_has_no_backup_json_on_top_and_is_still_taken(tmp_path, monkeypatch):
    # What must stay accepted: a real data folder after a restore from each kind of backup, and a copy of it
    monkeypatch.setattr(data_folder, "file_system_type", apfs)
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        assert (await client.post("/api/projects", json={"name": "Thesis"})).status_code == 201
        generation = (await client.post("/api/backups")).json()["id"]
        assert (await client.post("/api/backups/restore", json={"generation": generation})).status_code == 200
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert run.status == "succeeded", run
        assert (await client.post("/api/backups/restore", json={"file": run.result["file"]})).status_code == 200
    assert not (data / "backup.json").exists() and (data / "backups" / generation / "backup.json").is_file()
    copied = tmp_path / "Copied"
    shutil.copytree(data, copied, symlinks=True)  # moved to another place in Finder, as the data-folder screen says
    for folder in (data, copied):  # off the event loop, as the app's own checks run
        assert await asyncio.to_thread(data_folder.database_problem, folder) is None
        assert await asyncio.to_thread(data_folder.choose, tmp_path / "default", str(folder)) == folder
