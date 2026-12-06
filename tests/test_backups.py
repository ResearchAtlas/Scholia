"""Backups, full backups, restore and project export through the API, on synthetic data."""

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import stat
import shutil
import threading
import types
import uuid
import zipfile
from pathlib import Path

import pyzipper
import pytest

import backend.backups as backups_module
import backend.runs as runs_module
from backend.db import DB_NAME, Database, new_id
from backend.db.migrations import MIGRATIONS
from scholia_app import background_idle, run_finished, send, started, stored_material

pytestmark = pytest.mark.asyncio

PASSPHRASE = "correct horse battery staple"


async def rows(client, sql, *args):
    return await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(sql, args).fetchall())


async def new_project(client, name="Thesis", sensitivity="normal"):
    project = (await client.post("/api/projects", json={"name": name})).json()["id"]
    if sensitivity != "normal":  # sensitivity levels come with S1-11; set as its endpoint will
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE projects SET sensitivity = ? WHERE id = ?", (sensitivity, project)))
    return project


async def audit(client, event):
    return [json.loads(data) for (data,) in await rows(client, "SELECT data FROM audit_log WHERE event = ?", event)]


class Archived:
    """A full backup's or export's run once it has ended: its status, its result and a failure's code."""

    def __init__(self, row):
        self.row, self.status, self.result = row, row["status"], row["result"] or {}
        self.code = self.result.get("reason")

    def __repr__(self):
        return repr(self.row)


async def archived_run(client, path, body):
    """Start a full backup or an export, which answers 202 with its run, and wait for the run."""
    started_run = await client.post(path, json=body)
    assert started_run.status_code == 202, started_run.text
    return Archived(await run_finished(client, started_run.json()["run_id"]))


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def names(path):
    with pyzipper.AESZipFile(path) as archive:
        return sorted(info.filename for info in archive.infolist())


def read(path, name, passphrase=None):
    with pyzipper.AESZipFile(path) as archive:
        if passphrase:
            archive.setpassword(passphrase.encode())
        return archive.read(name)


# Listing and Back up now


async def test_backups_are_listed_with_kind_time_versions_and_size(tmp_path):
    async with started(tmp_path / "data") as client:
        [launch] = (await client.get("/api/backups")).json()["backups"]  # the day's backup, taken at launch
        response = await client.post("/api/backups")
        assert response.status_code == 200
        listed = (await client.get("/api/backups")).json()["backups"]
    assert [b["id"] for b in listed] == [response.json()["id"], launch["id"]]  # newest first
    assert listed[0]["kind"] == "daily" and listed[0]["schema_version"] == len(MIGRATIONS)
    assert listed[0]["app_version"] and listed[0]["size"] > 0 and listed[0]["time"].endswith("Z")


async def test_a_backup_is_taken_while_idle_and_never_while_a_run_is_active(tmp_path, monkeypatch):
    checks = []
    monkeypatch.setattr(backups_module, "IDLE_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(Database, "backup_if_due", lambda self, now=None: checks.append(now))
    async with started(tmp_path / "data") as client:
        while not checks:  # idle: the check runs
            await asyncio.sleep(0.01)
        client.provider.hold = asyncio.Event()
        conversation = (await client.post("/api/conversations", json={"title": "t"})).json()["id"]
        turn = asyncio.create_task(send(client, conversation))
        await client.provider.started.wait()
        checks.clear()
        await asyncio.sleep(0.1)  # several checks pass while the turn runs
        assert checks == []
        client.provider.hold.set()
        await turn
        await background_idle(client)
        while not checks:
            await asyncio.sleep(0.01)


async def test_a_run_waiting_on_its_question_does_not_hold_off_the_idle_backup_but_a_working_run_does(tmp_path,
                                                                                                    monkeypatch,
                                                                                                    reading_stub):
    from test_materials import PDF, added, hold_extraction, listing, project_of
    checks = []
    monkeypatch.setattr(backups_module, "IDLE_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(Database, "backup_if_due", lambda self, now=None: checks.append(now))
    reached, go = hold_extraction(reading_stub, tmp_path)
    async with started(tmp_path / "data") as client:
        project = await project_of(client, level="local_only")
        await added(client, project, PDF)
        await asyncio.to_thread(reached.wait, 10)  # its reading works
        checks.clear()
        await asyncio.sleep(0.1)
        assert checks == []  # a working run holds the backup off
        go.set()
        deadline = asyncio.get_running_loop().time() + 10
        while not (await listing(client, project))["asks"]:  # read; its lookup now waits on its question
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.02)
        checks.clear()
        while not checks:  # nothing works meanwhile: the backup is taken
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        assert (await listing(client, project))["asks"]  # the question still open


# Full backups


async def test_a_full_backup_holds_the_database_content_and_settings_and_never_keys_logs_or_the_lock(tmp_path):
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        project = await new_project(client)
        await client.put("/api/instructions", json={"project_id": project, "text": "Use APA."})
        sha256 = await stored_material(client, project, b"%PDF-1.7 a paper", "application/pdf")
        await asyncio.to_thread(client.state["content"].put, b"nothing refers to me", "text/plain")
        (data / "credentials.json").write_text('{"openrouter": "sk-or-never-copied"}')
        (data / "scholia.lock").write_text("")
        (data / "logs").mkdir(exist_ok=True)
        (data / "logs" / "scholia.log").write_text("a log line")
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert run.status == "succeeded", run
        result = run.result
        [audited] = await audit(client, "full_backup")
    path = destination / result["file"].rsplit("/", 1)[1]
    assert result["encrypted"] is False and result["content_files"] == 1 and result["missing_files"] == 0
    assert audited["file"] == str(path) and audited["encrypted"] is False  # its destination, audited
    assert names(path) == sorted([DB_NAME, "backup.json", "config.toml", f"projects/{project}/config.toml",
                                  f"projects/{project}/AGENTS.md", f"content/{sha256[:2]}/{sha256}"])
    assert read(path, f"content/{sha256[:2]}/{sha256}") == b"%PDF-1.7 a paper"
    assert read(path, f"projects/{project}/AGENTS.md") == b"Use APA."
    assert json.loads(read(path, "backup.json"))["schema_version"] == len(MIGRATIONS)
    assert not any(b"sk-or-never-copied" in read(path, name) for name in names(path))
    assert mode(path) == 0o600
    assert sorted(p.name for p in destination.iterdir()) == [path.name]  # no temporary file left
    assert not list((data / "backups" / backups_module.STAGING).iterdir())  # nor its copy in the data folder


async def test_a_full_backup_holding_a_private_project_needs_a_passphrase_and_is_encrypted(tmp_path):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        await new_project(client, "Interviews", "private")
        refused = await client.post("/api/backups/full", json={"destination": str(destination)})
        assert (refused.status_code, refused.json()["code"]) == (400, "passphrase_required")
        assert list(destination.iterdir()) == []
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination), "passphrase": PASSPHRASE})
        assert run.status == "succeeded" and run.result["encrypted"] is True
    [path] = destination.iterdir()
    with pyzipper.AESZipFile(path) as archive:
        assert all(info.flag_bits & 1 for info in archive.infolist())  # every entry is encrypted
    with zipfile.ZipFile(path) as archive, pytest.raises(RuntimeError):
        archive.read(DB_NAME)  # not without the passphrase
    copy = tmp_path / "copy.sqlite3"
    copy.write_bytes(read(path, DB_NAME, PASSPHRASE))
    with sqlite3.connect(copy) as conn:
        assert conn.execute("SELECT name FROM projects WHERE sensitivity = 'private'").fetchall() == [("Interviews",)]


async def test_a_full_backup_holds_no_file_of_a_project_deleted_moments_before(tmp_path):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        private = await new_project(client, "Interviews", "private")
        await stored_material(client, private, b"Participant 7 transcript", "text/plain")
        assert (await client.delete(f"/api/projects/{private}")).status_code == 200  # its file is not collected yet
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert run.status == "succeeded" and run.result["encrypted"] is False  # no Private project is left
        assert run.result["content_files"] == 0
    [path] = destination.iterdir()
    assert not any(n.startswith("content/") for n in names(path))
    assert not any(b"Participant 7" in read(path, name) for name in names(path))


async def test_a_full_backup_never_holds_a_key_typed_into_a_settings_file(tmp_path):
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        project = await new_project(client)
        personal, project_config = data / "config.toml", data / "projects" / project / "config.toml"
        personal.write_text("# my key is sk-or-typed-into-a-comment\n" + personal.read_text() + '\n[ui]\nlanguage = "en"\n'
                            '[misc]\nopenrouter = "sk-or-typed-into-an-ordinary-name"\n'
                            '[providers.extra]\nkind = "openai-compatible"\napi_key = "sk-or-typed-into-personal"\n')
        project_config.write_text(project_config.read_text() + 'token = "sk-or-typed-into-project"\n'
                                  'openrouter = "sk-or-typed-into-a-project-name"  # and sk-or-typed-into-a-note\n')
        (data / "projects" / project / "AGENTS.md").write_text("Use APA.")
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert run.status == "succeeded", run
        exported = await archived_run(client, f"/api/projects/{project}/export", {"destination": str(destination)})
        assert exported.status == "succeeded", exported
    path = destination / run.result["file"].rsplit("/", 1)[1]
    export = destination / exported.result["file"].rsplit("/", 1)[1]
    for archive in (path, export):  # read, not as compressed bytes
        assert not any(b"sk-or-typed-into" in read(archive, name) for name in names(archive)), archive.name
    assert b'language = "en"' in read(path, "config.toml") and b"citation_style" in read(
        path, f"projects/{project}/config.toml")  # what the app reads stays
    assert b"citation_style" in read(export, "settings/config.toml") and b"#" not in read(export, "settings/config.toml")


async def test_the_zotero_switch_survives_a_full_backup_and_its_restore(tmp_path):
    # M2 audit 6 F2: [zotero] was an open section, which the archive's filter (known_only) leaves out
    from backend import zotero
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        current = (await client.get("/api/settings")).json()
        saved = await client.put("/api/settings", json={"hash": current["hash"], "updates": {"zotero.enabled": False}})
        assert saved.status_code == 200, saved.text
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert run.status == "succeeded", run
        assert b"enabled = false" in read(destination / run.result["file"].rsplit("/", 1)[1], "config.toml")
        response = await client.post("/api/backups/restore", json={"file": run.result["file"]})
        assert response.status_code == 200, response.text
        assert not zotero.enabled(data)
        assert (await client.get("/api/zotero/status")).json() == {"state": "off"}


async def test_a_restored_full_backup_shows_its_own_run_as_it_ended(tmp_path):
    # M2 audit 6 F4: its copy of the database was taken while its run ran, so recovery ended that run interrupted
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert run.status == "succeeded", run
        response = await client.post("/api/backups/restore", json={"file": run.result["file"]})
        assert response.status_code == 200, response.text
        [(status, finished, summary)] = await rows(client, "SELECT status, finished_at, summary FROM runs WHERE id = ?",
                                                   run.row["run_id"])
        assert status == "succeeded" and finished and json.loads(summary)["projects"] == run.result["projects"]
        events = [kind for (kind,) in await rows(client, "SELECT type FROM run_events WHERE run_id = ? ORDER BY seq",
                                                 run.row["run_id"])]
        assert events[-1:] == ["run_finished"] and events.count("run_finished") == 1
        [listed] = [r for r in (await client.get("/api/activity")).json()["runs"] if r["run_id"] == run.row["run_id"]]
        assert listed["status"] == "succeeded"
    assert not [p for p in destination.iterdir() if p.suffix != ".zip"]  # nothing else left beside it


@pytest.mark.parametrize("archive", ["full", "export"])
async def test_a_paper_deleted_after_an_archive_listed_its_file_and_before_it_held_it_stays_in_the_archive(
        tmp_path, monkeypatch, archive):
    # PR 59 batch 1, item 2: the deletion's collection, which no longer waits for files to be idle, removed a file the
    # archive's copy or read of the records listed, before the archive held it
    from backend.db import ContentStore, delete
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        project = await new_project(client)
        sha256 = await stored_material(client, project, b"%PDF-1.7 a paper", "application/pdf")
        [(material,)] = await rows(client, "SELECT id FROM materials WHERE project_id = ?", project)
        real, deleted = ContentStore.hold, []

        def deleted_first(self, hashes=()):  # the paper deleted in the interval, its deletion's collection run
            if sha256 in hashes and not deleted:
                deleted.append(delete(client.state["db"], self, "material", material))
            return real(self, hashes)

        monkeypatch.setattr(ContentStore, "hold", deleted_first)
        path = "/api/backups/full" if archive == "full" else f"/api/projects/{project}/export"
        run = await archived_run(client, path, {"destination": str(destination)})
        assert run.status == "succeeded" and deleted, run
    file = destination / run.result["file"].rsplit("/", 1)[1]
    if archive == "full":
        assert run.result["missing_files"] == 0
        assert read(file, f"content/{sha256[:2]}/{sha256}") == b"%PDF-1.7 a paper"
    else:
        [listed] = json.loads(read(file, "materials.json"))
        assert read(file, listed["versions"][0]["file"]) == b"%PDF-1.7 a paper"


async def test_a_full_backup_is_recorded_before_anything_is_written_and_removed_if_it_fails(tmp_path, monkeypatch):
    import errno
    import backend.db.database as database_module
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        real = database_module._fsync

        def failing(path):  # the folder cannot be synced once the file is in it
            if path == destination:
                raise OSError(errno.EIO, "I/O error")
            real(path)

        monkeypatch.setattr(backups_module, "_fsync", failing)
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert (run.status, run.code) == ("failed", "write_failed")
        assert list(destination.iterdir()) == []  # not left half published
        [attempt] = await audit(client, "full_backup")
        assert attempt["file"].startswith(str(destination))

        monkeypatch.setattr(backups_module, "_fsync", real)
        db, real_write, real_name, armed = client.state["db"], client.state["db"].write, backups_module._free_name, []

        def named(*args):  # the archive's own record is the next write
            armed.append(True)
            return real_name(*args)

        def unrecordable(fn, committed=None):
            if armed and armed.pop():
                raise OSError(errno.EIO, "I/O error")
            return real_write(fn, committed)

        monkeypatch.setattr(backups_module, "_free_name", named)
        monkeypatch.setattr(db, "write", unrecordable)
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert (run.status, run.code) == ("failed", "write_failed")
        assert list(destination.iterdir()) == []  # nothing written where it could not be recorded


@pytest.mark.parametrize("where, code", [("relative", "invalid_destination"), ("missing", "destination_not_found"),
                                         ("inside", "destination_in_data_folder")])
async def test_a_full_backup_goes_only_to_an_existing_folder_outside_the_data_folder(tmp_path, where, code):
    data = tmp_path / "data"
    destination = {"relative": "backups", "missing": str(tmp_path / "nowhere"),
                   "inside": str(data / "backups")}[where]
    async with started(data) as client:
        response = await client.post("/api/backups/full", json={"destination": destination})
        assert (response.status_code, response.json()["code"]) == (400, code)
        assert await audit(client, "full_backup") == []


async def test_a_folder_that_cannot_be_written_gets_a_code_and_no_path_in_the_log(tmp_path, caplog):
    destination = tmp_path / "read-only"
    destination.mkdir()
    os.chmod(destination, 0o500)
    try:
        async with started(tmp_path / "data") as client:
            project = await new_project(client)
            for path, body in (("/api/backups/full", {}), (f"/api/projects/{project}/export", {})):
                run = await archived_run(client, path, {"destination": str(destination), **body})
                assert (run.status, run.code) == ("failed", "destination_not_writable")
            # Each attempt was recorded before anything was written there, so nothing leaves unrecorded.
            assert len(await audit(client, "full_backup")) == len(await audit(client, "project_export")) == 1
    finally:
        os.chmod(destination, 0o700)
    assert list(destination.iterdir()) == []
    assert str(destination) not in caplog.text and "PermissionError" in caplog.text


async def test_a_full_disk_while_copying_the_database_is_disk_full(tmp_path, monkeypatch, caplog):
    import sqlite3 as sqlite
    destination = tmp_path / "chosen"
    destination.mkdir()

    def full(self, source, target):
        error = sqlite.OperationalError("database or disk is full")
        error.sqlite_errorcode, error.sqlite_errorname = sqlite.SQLITE_FULL, "SQLITE_FULL"
        raise error

    async with started(tmp_path / "data") as client:
        monkeypatch.setattr(Database, "_copy", full)
        response = await client.post("/api/backups")
        assert (response.status_code, response.json()["code"]) == (507, "disk_full")
        run = await archived_run(client, "/api/backups/full", {"destination": str(destination)})
        assert (run.status, run.code) == ("failed", "disk_full")
    assert "SQLITE_FULL" in caplog.text and str(tmp_path) not in caplog.text


async def test_a_full_disk_while_reading_a_backup_file_is_not_called_damage(tmp_path, monkeypatch):
    import errno
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        file = (await archived_run(client, "/api/backups/full", {"destination": str(destination)})).result["file"]

        def full(staging, relative, source):
            raise OSError(errno.ENOSPC, "No space left on device", str(staging))

        monkeypatch.setattr(backups_module, "_write_staged", full)
        response = await client.post("/api/backups/restore", json={"file": file})
        assert (response.status_code, response.json()["code"]) == (507, "disk_full")
        assert str(tmp_path) not in response.text and not client.state["db"].closed


# Restore


async def test_restoring_an_automatic_backup_brings_back_its_state_and_runs_on(tmp_path):
    data = tmp_path / "data"
    async with started(data) as client:
        kept = await new_project(client, "Kept")
        await client.put("/api/instructions", json={"text": "Before"})
        backup = (await client.post("/api/backups")).json()["id"]
        later = await new_project(client, "Later")
        await client.put("/api/instructions", json={"text": "After"})
        old_db, old_harness = client.state["db"], client.state["harness"]

        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert response.status_code == 200, response.text
        result = response.json()
        assert old_db.closed and old_harness.registry.closed  # the previous ones were stopped
        projects = {p["name"] for p in (await client.get("/api/projects")).json()["projects"]}
        assert projects == {"General", "Kept"}
        assert (await client.get("/api/instructions")).json()["text"] == "Before"
        assert sorted(p.name for p in (data / "projects").iterdir()) == [kept]
        assert not (data / "projects" / later).exists()
        # The safety copy holds the state before the restore, and can itself be restored.
        listed = [b["id"] for b in (await client.get("/api/backups")).json()["backups"]]
        assert result["safety_copy"] in listed and result["damaged_copy"] is None
        conn = sqlite3.connect((data / "backups" / result["safety_copy"] / DB_NAME).as_uri() + "?mode=ro", uri=True)
        assert {name for (name,) in conn.execute("SELECT name FROM projects")} == {"General", "Kept", "Later"}
        conn.close()
        [record] = await audit(client, "restore")
        assert (record["source"], record["backup"], record["safety_copy"]) == ("automatic", backup,
                                                                               result["safety_copy"])
        # The harness runs again in the same process.
        conversation = (await client.post("/api/conversations", json={"project_id": kept})).json()["id"]
        assert (await send(client, conversation))[-1]["status"] == "succeeded"
        restored_db = client.state["db"]
    assert restored_db.closed  # closing the app closed what the restore opened


async def test_a_restore_works_where_the_file_system_has_no_hard_links(tmp_path, monkeypatch):
    import errno

    def no_links(source, target, **kwargs):  # such as an exFAT drive
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(backups_module.os, "link", no_links)
    data = tmp_path / "data"
    async with started(data) as client:
        kept = await new_project(client, "Kept")
        backup = (await client.post("/api/backups")).json()["id"]
        await new_project(client, "Later")
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert response.status_code == 200, response.text
        assert {p["name"] for p in (await client.get("/api/projects")).json()["projects"]} == {"General", "Kept"}
        assert kept in {p["id"] for p in (await client.get("/api/projects")).json()["projects"]}
        # A failed restore puts the database it kept aside (a copy here) back in place.
        later = await new_project(client, "After")
        real = Database.__init__
        opened = []

        def failing_once(self, data_dir, **options):
            if not opened:
                opened.append(True)
                raise RuntimeError("a migration failed")
            real(self, data_dir, **options)

        monkeypatch.setattr(Database, "__init__", failing_once)
        failed = await client.post("/api/backups/restore", json={"generation": backup})
        assert (failed.status_code, failed.json()["code"]) == (500, "restore_failed")
        assert (await client.get(f"/api/projects/{later}")).status_code == 200


@pytest.mark.parametrize("source", ["automatic", "file"])
async def test_a_restore_of_an_older_schemas_backup_keeps_its_safety_copy(tmp_path, source):
    # M2 audit 6 F1: the backups taken before the restored database's migrations rotated the safety copy out. Its state
    # at its own schema is then in one backup, taken before the migrations, as at a launch (design review H, R3).
    data = tmp_path / "data"

    def older():  # an M1 data folder (schema 3) and its backup
        with Database(data, migrations=MIGRATIONS[:3]) as db:
            generation = db.backup()
        with zipfile.ZipFile(tmp_path / "m1.zip", "w") as archive:  # the same backup as a file
            for path in generation.iterdir():
                archive.write(path, path.name)
        return generation.name

    name = await asyncio.to_thread(older)
    async with started(data) as client:
        later = await new_project(client, "Later")
        before = {b["id"].split("/")[1] for b in (await client.get("/api/backups")).json()["backups"]}
        [old] = [b["id"] for b in (await client.get("/api/backups")).json()["backups"] if b["id"].endswith(name)]
        body = {"generation": old} if source == "automatic" else {"file": str(tmp_path / "m1.zip")}
        response = await client.post("/api/backups/restore", json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["schema_version"] == len(MIGRATIONS)
        listed = {b["id"]: b for b in (await client.get("/api/backups")).json()["backups"]}
        assert result["safety_copy"] in listed and listed[result["safety_copy"]]["schema_version"] == len(MIGRATIONS)
        conn = sqlite3.connect((data / "backups" / result["safety_copy"] / DB_NAME).as_uri() + "?mode=ro", uri=True)
        assert later in {project for (project,) in conn.execute("SELECT id FROM projects")}
        conn.close()
        assert old in listed  # and the backup restored from
        added = sorted(b["schema_version"] for i, b in listed.items() if i.split("/")[1] not in before)
        assert added == [3, len(MIGRATIONS)]


@pytest.mark.parametrize("outcome", ["committed", "rolled back"])
async def test_a_restore_of_an_older_automatic_backup_keeps_the_backup_before_its_migrations_only_when_committed(
        tmp_path, monkeypatch, outcome):
    # PR 59 batch 1, item 5, and design review H, R3 and R4: committed, the restore adds its safety copy and the backup
    # before its migrations; rolled back, only its safety copy
    data = tmp_path / "data"

    def older():  # an M1 data folder (schema 3) with its backup
        with Database(data, migrations=MIGRATIONS[:3]) as db:
            return db.backup().name

    name = await asyncio.to_thread(older)
    async with started(data) as client:
        [old] = [b["id"] for b in (await client.get("/api/backups")).json()["backups"] if b["id"].endswith(name)]
        before = {b["id"] for b in (await client.get("/api/backups")).json()["backups"]}
        if outcome == "rolled back":
            def failing(*args):
                raise OSError("the journal cannot be written")
            monkeypatch.setattr(backups_module, "_commit_journal", failing)
        response = await client.post("/api/backups/restore", json={"generation": old})
        assert response.status_code == (200 if outcome == "committed" else 500), response.text
        listed = {b["id"]: b for b in (await client.get("/api/backups")).json()["backups"]}
    added = sorted(listed[i]["schema_version"] for i in set(listed) - before)
    assert added == ([3, len(MIGRATIONS)] if outcome == "committed" else [len(MIGRATIONS)]) and old in listed


async def test_a_rolled_back_restore_from_an_older_schema_file_leaves_only_its_safety_copy(tmp_path, monkeypatch):
    # Design review H, B7 (Fable round 2's two failed file restores): the copy the migrations took held the file's
    # records, records purged earlier included, in an automatic backup though nothing was changed
    data = tmp_path / "data"

    def older():
        with Database(data, migrations=MIGRATIONS[:3]) as db:
            generation = db.backup()
        with zipfile.ZipFile(tmp_path / "m1.zip", "w") as archive:
            for path in generation.iterdir():
                archive.write(path, path.name)

    await asyncio.to_thread(older)
    async with started(data) as client:
        before = {b["id"] for b in (await client.get("/api/backups")).json()["backups"]}

        def failing(*args):
            raise OSError("the journal cannot be written")
        monkeypatch.setattr(backups_module, "_commit_journal", failing)
        for _ in range(2):
            response = await client.post("/api/backups/restore", json={"file": str(tmp_path / "m1.zip")})
            assert (response.status_code, response.json()["code"]) == (500, "restore_failed")
        listed = {b["id"]: b for b in (await client.get("/api/backups")).json()["backups"]}
    assert sorted(listed[i]["schema_version"] for i in set(listed) - before) == [len(MIGRATIONS)] * 2  # safety copies


async def test_a_restore_from_an_older_schema_file_put_back_only_at_the_next_launch_leaves_only_its_safety_copy(
        tmp_path, monkeypatch):
    # PR 59's Fable round 3 (R4's limits, P3, privacy and deletion): a restore that failed and could not be put back
    # at once was put back by a later launch, which kept the copy its migrations took, the file's records (records
    # purged earlier included) then in an automatic backup though nothing was changed
    data = tmp_path / "data"

    def older():
        with Database(data, migrations=MIGRATIONS[:3]) as db:
            generation = db.backup()
        with zipfile.ZipFile(tmp_path / "m1.zip", "w") as archive:
            for path in generation.iterdir():
                archive.write(path, path.name)

    await asyncio.to_thread(older)
    real, calls = backups_module._back_from_journal, []

    def failing_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise OSError("the files cannot be put back now")
        return real(*args)

    committing = backups_module._commit_journal

    def failing(data_dir, journal, audits):  # the restore's commit and the launch's replay forward, not a put back
        if not any(audit.get("finished") == "back" for audit in audits):
            raise OSError("the journal cannot be written")
        return committing(data_dir, journal, audits)
    monkeypatch.setattr(backups_module, "_commit_journal", failing)
    monkeypatch.setattr(backups_module, "_back_from_journal", failing_once)
    async with started(data) as client:
        before = {b["id"] for b in (await client.get("/api/backups")).json()["backups"]}
        response = await client.post("/api/backups/restore", json={"file": str(tmp_path / "m1.zip")})
        assert (response.status_code, response.json()["code"]) == (500, "restore_interrupted")
    async with started(data) as client:  # the launch replays it, cannot commit it, and puts the previous state back
        assert len(calls) == 2
        listed = {b["id"]: b for b in (await client.get("/api/backups")).json()["backups"]}
    assert sorted(listed[i]["schema_version"] for i in set(listed) - before) == [len(MIGRATIONS)]  # its safety copy


def fables_folder(data, now):
    """Weekly backups 16 and 9 days old and daily ones 6 to 1 days old, at schema 3 (Fable's folder): the daily names."""
    from datetime import timedelta
    with Database(data, migrations=MIGRATIONS[:3]) as db:
        return [db.backup(now=now - timedelta(days=days)).name for days in (16, 9, 6, 5, 4, 3, 2, 1)][2:]


async def test_failed_restores_leave_the_weeks_backups(tmp_path, monkeypatch):
    # Design review H, B2 (Fable's recheck probe C): each failed restore rotated one of the week's backups out with its
    # safety copy, and on 74bf868 another with the backup before its migrations
    from datetime import UTC, datetime
    data = tmp_path / "data"
    week = await asyncio.to_thread(fables_folder, data, datetime.now(UTC))
    async with started(data) as client:
        def failing(*args):
            raise OSError("the journal cannot be written")
        monkeypatch.setattr(backups_module, "_commit_journal", failing)
        for _ in range(4):
            response = await client.post("/api/backups/restore", json={"generation": f"daily/{week[1]}"})
            assert response.status_code == 500, response.text
        listed = {b["id"] for b in (await client.get("/api/backups")).json()["backups"]}
    assert {f"daily/{name}" for name in week} <= listed


@pytest.mark.parametrize("outcome", ["committed", "rolled back"])
@pytest.mark.parametrize("rotation", ["promoted", "deleted"])
async def test_a_restore_of_a_backup_over_a_week_old_next_in_line_to_rotate_leaves_it_where_it_was(
        tmp_path, monkeypatch, rotation, outcome):
    # PR 59 batch 1, item 5, rewritten for design review H and again for design review R (Option 1): a backup over a
    # week old next in line to rotate (to weekly, or away) stays where it was during its own restore, since nothing is
    # rotated while a restore is in progress; committed adds the safety copy and the backup before its migrations,
    # rolled back the safety copy only
    from datetime import UTC, datetime, timedelta
    data = tmp_path / "data"
    now = datetime.now(UTC)

    def older():  # with "deleted", a weekly one two days older than it, so the rotation deletes it
        with Database(data, migrations=MIGRATIONS[:3]) as db:
            if rotation == "deleted":
                db.backup(now=now - timedelta(days=10))
            name = db.backup(now=now - timedelta(days=8)).name
            for days in range(5, 0, -1):
                db.backup(now=now - timedelta(days=days))
            return name

    name = await asyncio.to_thread(older)
    async with started(data) as client:  # its upgrade's backup: seven daily, the one restored the oldest
        before = {b["id"] for b in (await client.get("/api/backups")).json()["backups"]}
        assert f"daily/{name}" in before and len([b for b in before if b.startswith("daily/")]) == 7
        if outcome == "rolled back":
            def failing(*args):
                raise OSError("the journal cannot be written")
            monkeypatch.setattr(backups_module, "_commit_journal", failing)
        response = await client.post("/api/backups/restore", json={"generation": f"daily/{name}"})
        assert response.status_code == (200 if outcome == "committed" else 500), response.text
        listed = {b["id"]: b for b in (await client.get("/api/backups")).json()["backups"]}
    added = sorted(b["schema_version"] for i, b in listed.items() if i not in before)
    assert added == ([3, len(MIGRATIONS)] if outcome == "committed" else [len(MIGRATIONS)])
    assert before <= set(listed) and f"daily/{name}" in listed  # every backup where it was, the source too


@pytest.mark.parametrize("source", ["weekly", "daily"])
async def test_a_restore_that_fails_leaves_the_backup_it_restores_where_it_was(tmp_path, monkeypatch, source):
    # PR 59's rechecks (Fable 2, P3; Fable round 3, the weekly site): at the current schema, the safety copy's
    # rotation promoted a daily one and so trimmed the oldest weekly backup, or deleted the oldest daily one over a week
    # old; when the restore then failed, that backup was gone, and its state in no backup ("nothing was changed")
    from datetime import UTC, datetime, timedelta
    data = tmp_path / "data"
    now = datetime.now(UTC)

    def folder():  # weekly 60 to 39 days old; daily over a week old, the launch's backup promoting the 30-day one
        with Database(data) as db:
            weekly = [db.backup(now=now - timedelta(days=days)) for days in (60, 53, 46, 39)]
            (data / "backups" / "weekly").mkdir()
            for generation in weekly:
                generation.rename(data / "backups" / "weekly" / generation.name)
            return {days: db.backup(now=now - timedelta(days=days)).name
                    for days in (30, 22 if source == "weekly" else 26, 14, 13, 12, 11, 10)}, weekly[1].name

    daily, weekly = await asyncio.to_thread(folder)
    restored = f"weekly/{weekly}" if source == "weekly" else f"daily/{daily[26]}"
    async with started(data) as client:
        assert restored in {b["id"] for b in (await client.get("/api/backups")).json()["backups"]}
        real = backups_module._commit_journal

        def failing(*args):
            raise OSError("the journal cannot be written")
        monkeypatch.setattr(backups_module, "_commit_journal", failing)
        response = await client.post("/api/backups/restore", json={"generation": restored})
        assert response.status_code == 500, response.text
        assert restored in {b["id"] for b in (await client.get("/api/backups")).json()["backups"]}
        monkeypatch.setattr(backups_module, "_commit_journal", real)
        response = await client.post("/api/backups/restore", json={"generation": restored})
        assert response.status_code == 200, response.text


async def restored_from_fables_folder(tmp_path, more, days=5):
    """Fable's folder, its backup of days days ago restored, then more backups: (its name, the list, the names
    before)."""
    from datetime import UTC, datetime
    data = tmp_path / "data"
    week = await asyncio.to_thread(fables_folder, data, datetime.now(UTC))
    async with started(data) as client:
        before = {b["id"].split("/")[1] for b in (await client.get("/api/backups")).json()["backups"]}
        source = week[6 - days]
        response = await client.post("/api/backups/restore", json={"generation": f"daily/{source}"})
        assert response.status_code == 200, response.text
        for _ in range(more):
            assert (await client.post("/api/backups")).status_code == 200
        return source, (await client.get("/api/backups")).json()["backups"], before


async def test_a_restored_backup_under_a_week_old_outlives_the_next_backups(tmp_path):
    # Design review H, B5 and B6 (Fable's round 2 trigger A): the restored backup, as the oldest daily one, went at the
    # next backup
    name, listed, _ = await restored_from_fables_folder(tmp_path, 3)
    assert f"daily/{name}" in {b["id"] for b in listed}


async def test_a_restored_backup_has_one_backup_of_its_state_after_two_more_backups(tmp_path):
    # Design review H, B6: with the restore's own backup before its migrations, the restored state at its schema is in
    # a backup of its own, which lasts a week whatever else is taken
    _, listed, before = await restored_from_fables_folder(tmp_path, 2, days=4)  # the design review's B6 probe
    assert [b["schema_version"] for b in listed if b["id"].split("/")[1] not in before].count(3) == 1


async def test_a_restore_stops_a_running_turn(tmp_path):
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        await send(client, (await client.post("/api/conversations", json={"title": "t"})).json()["id"])
        client.provider.started.clear()  # the catalog and the endpoints, read: what is held next is the call
        client.provider.hold = asyncio.Event()
        conversation = (await client.post("/api/conversations", json={"title": "t"})).json()["id"]
        turn = asyncio.create_task(send(client, conversation))
        await client.provider.started.wait()
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert response.status_code == 200
        assert (await turn)[-1]["status"] == "interrupted"
        client.provider.hold.set()


async def test_a_backup_from_a_newer_version_is_refused_with_its_explanation(tmp_path):
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        with sqlite3.connect(data / "backups" / backup / DB_NAME) as conn:
            conn.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
        project = await new_project(client)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "newer_schema")
        assert "newer version" in response.json()["message"]
        assert (await client.get(f"/api/projects/{project}")).status_code == 200  # nothing changed
        assert not client.state["db"].closed


@pytest.mark.parametrize("generation", ["daily/../../x", "monthly/20260101T000000000000Z", "daily/nope",
                                        "daily/../../../elsewhere/20260101T000000000000Z"])
async def test_only_a_listed_backup_can_be_restored(tmp_path, generation):
    async with started(tmp_path / "data") as client:
        response = await client.post("/api/backups/restore", json={"generation": generation})
        assert (response.status_code, response.json()["code"]) == (404, "not_found")
        both = await client.post("/api/backups/restore", json={"generation": "daily/x", "file": "/x.zip"})
        assert (both.status_code, both.json()["code"]) == (400, "invalid_request")
        relative = await client.post("/api/backups/restore", json={"file": "backup.zip"})
        assert (relative.status_code, relative.json()["code"]) == (400, "invalid_request")


async def test_restoring_an_encrypted_full_backup_needs_its_passphrase_and_brings_its_files(tmp_path):
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        project = await new_project(client, "Interviews", "private")
        sha256 = await stored_material(client, project, b"transcript one", "text/plain")
        file = (await archived_run(client, "/api/backups/full", {"destination": str(destination),
                                                             "passphrase": PASSPHRASE})).result["file"]
        await client.delete(f"/api/projects/{project}")
        assert not (data / "content" / sha256[:2] / sha256).exists()  # gone with the deletion (M2 audit 1 F8)

        for body, code in (({"file": file}, "passphrase_required"),
                           ({"file": file, "passphrase": "wrong"}, "wrong_passphrase")):
            response = await client.post("/api/backups/restore", json=body)
            assert (response.status_code, response.json()["code"]) == (400, code)
        response = await client.post("/api/backups/restore", json={"file": file, "passphrase": PASSPHRASE})
        assert response.status_code == 200, response.text
        assert response.json()["missing_files"] == [] and response.json()["source"] == "full"
        assert (await client.get(f"/api/projects/{project}")).json()["name"] == "Interviews"
        assert (data / "content" / sha256[:2] / sha256).read_bytes() == b"transcript one"
        assert mode(data / "content" / sha256[:2] / sha256) == 0o600


async def test_a_file_that_is_not_a_backup_is_refused(tmp_path):
    other = tmp_path / "other.zip"
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("../escape.txt", "x")
    async with started(tmp_path / "data") as client:
        response = await client.post("/api/backups/restore", json={"file": str(other)})
        assert (response.status_code, response.json()["code"]) == (400, "not_a_backup")
    assert not (tmp_path / "escape.txt").exists()


async def test_a_restore_whose_database_cannot_be_opened_puts_everything_back(tmp_path, monkeypatch):
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        project = await new_project(client)
        real = Database.__init__
        opened = []

        def failing_once(self, data_dir, **options):
            if not opened:
                opened.append(True)
                raise RuntimeError("a migration failed")
            real(self, data_dir, **options)

        monkeypatch.setattr(Database, "__init__", failing_once)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (500, "restore_failed")
        assert (await client.get(f"/api/projects/{project}")).status_code == 200  # as it was, running again
        assert (data / "projects" / project / "config.toml").is_file()


async def test_a_restore_whose_harness_cannot_start_puts_everything_back_and_runs_on(tmp_path, monkeypatch):
    from backend.runs import Harness
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        project = await new_project(client)
        real, recovered = Harness.recover, []

        async def failing_once(self, kick=True):
            recovered.append(self)
            if len(recovered) == 1:
                raise RuntimeError("recovery failed")
            await real(self, kick)

        monkeypatch.setattr(Harness, "recover", failing_once)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (500, "restore_failed")
        assert (await client.get(f"/api/projects/{project}")).status_code == 200  # the previous state, running
        assert (await client.post("/api/projects", json={"name": "After"})).status_code == 201
        assert (data / "projects" / project / "config.toml").is_file()
        assert not (data / "backups" / backups_module.JOURNAL).exists()
        assert list((data / "backups" / backups_module.STAGING).iterdir()) == []


# Project export


async def test_a_project_exports_as_markdown_json_its_files_and_settings_without_keys(tmp_path):
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        project = await new_project(client)
        other = await new_project(client, "Other")
        conversation = (await client.post("/api/conversations", json={"project_id": project,
                                                                      "title": "Sampling"})).json()["id"]
        await send(client, conversation, "How large a sample do I need?")
        await client.post("/api/conversations", json={"project_id": other, "title": "Elsewhere"})
        await client.put("/api/instructions", json={"project_id": project, "text": "Use APA."})
        config = data / "projects" / project / "config.toml"
        config.write_text(config.read_text() + 'api_key = "sk-or-typed-by-hand"\n')  # ignored by the app
        sha256 = await asyncio.to_thread(client.state["content"].put, b"%PDF-1.7 a paper", "application/pdf")
        material, version = new_id(), new_id()

        def add_material(conn):
            conn.execute("INSERT INTO materials (id, project_id, title, source) VALUES (?, ?, 'A paper', 'upload')",
                         (material, project))
            conn.execute("INSERT INTO material_versions (id, material_id, seq, file_sha256, is_current)"
                         " VALUES (?, ?, 0, ?, 1)", (version, material, sha256))
        await asyncio.to_thread(client.state["db"].write, add_material)

        run = await archived_run(client, f"/api/projects/{project}/export", {"destination": str(destination)})
        assert run.status == "succeeded", run
        result = run.result
        [audited] = await audit(client, "project_export")
    path = destination / result["file"].rsplit("/", 1)[1]
    assert audited["file"] == str(path) and (result["conversations"], result["turns"]) == (1, 1)
    assert names(path) == sorted(["project.json", "conversations.json", f"conversations/{conversation}.md",
                                  "materials.json", f"materials/{material}/v0.pdf", "settings/config.toml",
                                  "settings/AGENTS.md"])
    markdown = read(path, f"conversations/{conversation}.md").decode()
    assert "# Sampling" in markdown and "How large a sample do I need?" in markdown and "An answer." in markdown
    [exported] = json.loads(read(path, "conversations.json"))
    [turn] = exported["turns"]
    assert turn["status"] == "succeeded" and turn["accounting"] and turn["cost_usd"] > 0
    assert json.loads(read(path, "project.json"))["project"]["name"] == "Thesis"
    assert json.loads(read(path, "materials.json"))[0]["versions"][0]["file"] == f"materials/{material}/v0.pdf"
    assert read(path, f"materials/{material}/v0.pdf") == b"%PDF-1.7 a paper"
    assert read(path, "settings/AGENTS.md") == b"Use APA."
    assert b"sk-or-typed-by-hand" not in read(path, "settings/config.toml")
    assert not any(b"Elsewhere" in read(path, name) for name in names(path)) and mode(path) == 0o600


async def test_a_project_export_holds_its_citations_notes_asks_and_waiting_messages(tmp_path):
    # M2 audit 6 F3 (and 5 F4): the export kept an answer's markers but not what they cite, nor the steering notes a
    # step read, the asks a turn put and their answers, the messages waiting to send, or the turn a memory names
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        project = await new_project(client)
        conversation = (await client.post("/api/conversations", json={"project_id": project,
                                                                      "title": "Sampling"})).json()["id"]
        run_id = (await send(client, conversation, "How large a sample do I need?"))[0]["run_id"]
        own_file = await stored_material(client, project, b"%PDF-1.7 a paper", "application/pdf")
        [(material, version)] = await rows(client, "SELECT m.id, v.id FROM materials m JOIN material_versions v"
                                                   " ON v.material_id = m.id WHERE m.project_id = ?", project)
        elsewhere = await new_project(client, "Elsewhere")  # a paper of the project a moved conversation came from
        foreign_file = await stored_material(client, elsewhere, b"%PDF-1.7 another paper", "application/pdf")
        [(foreign,)] = await rows(client, "SELECT id FROM materials WHERE project_id = ?", elsewhere)
        ask, citation, memory, own_passage, foreign_passage = new_id(), new_id(), new_id(), new_id(), new_id()

        def record(conn):
            from backend.extraction import PDF, extractor_of
            for file, passage, ordinal in ((own_file, own_passage, 3), (foreign_file, foreign_passage, 5)):
                extraction = new_id()  # each paper's reading, one passage each
                conn.execute("INSERT INTO extractions (id, file_sha256, extractor, extractor_version, status)"
                             " VALUES (?, ?, ?, ?, 'done')", (extraction, file, *extractor_of(PDF)))
                conn.execute("INSERT INTO passages (id, extraction_id, ordinal, kind, text)"
                             " VALUES (?, ?, ?, 'paragraph', 'the passage')", (passage, extraction, ordinal))
            (seq,) = conn.execute("SELECT max(seq) + 1 FROM run_events WHERE run_id = ?", (run_id,)).fetchone()
            events = [("steering_note", {"text": "Only recent ones"}), ("step_started", {"step": 7, "steering": [seq]}),
                      ("model_attempt", {"step": 7, "dispatched": True}), ("steering_note", {"text": "Never read"}),
                      ("ask", {"ask_id": ask, "kind": "choice", "options": ["1", "2"], "text_box": True, "params": {}}),
                      ("ask_answered", {"ask_id": ask, "by": "researcher", "text": "The 2019 one"})]
            for i, (kind, event) in enumerate(events):
                conn.execute("INSERT INTO run_events (run_id, seq, type, data) VALUES (?, ?, ?, ?)",
                             (run_id, seq + i, kind, json.dumps(event)))
            conn.execute("INSERT INTO citations (id, owner_kind, owner_id, material_id, material_version_id,"
                         " passage_id, quote, context, page, existence, support)"
                         " VALUES (?, 'answer', ?, ?, ?, ?, 'n = 40 sufficed', ?, 4, 'ok', 'supported')",
                         (citation, run_id, material, version, own_passage,
                          json.dumps({"marker": "[S1.1]", "offset": 3, "sentence": "Forty."})))
            conn.execute("INSERT INTO citations (id, owner_kind, owner_id, material_id, material_version_id,"
                         " passage_id, quote, context, page, evidence_type, existence) VALUES (?, 'answer', ?, ?,"
                         " (SELECT id FROM material_versions WHERE material_id = ?), ?, 'words of another project', ?,"
                         " 9, 'rct', 'ok')", (new_id(), run_id, foreign, foreign, foreign_passage,
                                              json.dumps({"marker": "[S2.1]", "offset": 9, "sentence": "Also."})))
            conn.execute("INSERT INTO citations (id, owner_kind, owner_id, context, page, evidence_type, existence)"
                         " VALUES (?, 'answer', ?, ?, 7, 'cohort', 'source_removed')",  # its paper deleted since
                         (new_id(), run_id, json.dumps({"marker": "[S3.1]", "offset": 12, "sentence": None})))
            conn.execute("INSERT INTO queued_messages (id, conversation_id, text) VALUES (?, ?, 'And the power?')",
                         (new_id(), conversation))
            conn.execute("INSERT INTO memory_records (id, scope, project_id, type, content, status) VALUES"
                         " (?, 'project', ?, 'decision', 'We sample forty', 'confirmed')", (memory, project))
            conn.execute("INSERT INTO memory_sources (memory_id, source_kind, source_id) VALUES (?, 'turn', ?)",
                         (memory, run_id))
        await asyncio.to_thread(client.state["db"].write, record)
        run = await archived_run(client, f"/api/projects/{project}/export", {"destination": str(destination)})
        assert run.status == "succeeded", run
    path = destination / run.result["file"].rsplit("/", 1)[1]
    markdown = read(path, f"conversations/{conversation}.md").decode()
    [exported] = json.loads(read(path, "conversations.json"))
    [turn] = exported["turns"]
    assert [note["text"] for note in turn["steering"]] == ["Only recent ones"]  # the unread one waits, not read
    [asked] = turn["asks"]
    assert (asked["kind"], asked["options"], asked["answer"]["text"], asked["answer"]["by"]) == (
        "choice", ["1", "2"], "The 2019 one", "researcher")
    cited, moved, removed = turn["citations"]
    assert (moved["marker"], moved["material_id"]) == ("[S2.1]", foreign)
    assert [moved[k] for k in ("material_version", "passage_id", "passage", "quote", "page", "evidence_type")] == [None] * 6
    assert (removed["page"], removed["evidence_type"], removed["existence"]) == (7, "cohort", "source_removed")
    assert "- [S3.1] page 7" in markdown.splitlines()
    assert not any(b"words of another project" in read(path, name) for name in names(path))
    assert "- [S2.1]" in markdown.splitlines()
    assert {k: cited[k] for k in ("id", "marker", "material_id", "material_version", "passage_id", "passage", "quote",
                                  "page", "existence", "support")} == {
        "id": citation, "marker": "[S1.1]", "material_id": material, "material_version": 0, "passage_id": own_passage,
        "passage": 3, "quote": "n = 40 sufficed", "page": 4, "existence": "ok", "support": "supported"}
    assert foreign_passage not in json.dumps(exported)
    assert material in {m["id"] for m in json.loads(read(path, "materials.json"))}
    assert [q["text"] for q in exported["queued"]] == ["And the power?"]
    [kept] = json.loads(read(path, "memory.json"))
    assert kept["sources"] == [{"kind": "turn", "id": run_id}] and turn["run_id"] == run_id
    lines = [line for line in markdown.splitlines() if line]
    assert lines.index("*Note for Scholia: Only recent ones*") < lines.index(
        "*Scholia asked (choice). The answer: The 2019 one*") < lines.index("## Scholia")
    assert "- [S1.1] A paper, page 4: “n = 40 sufficed”" in lines and "Never read" not in markdown
    assert lines[-2:] == ["## Waiting to send", "And the power?"]


async def step_reached(gate, sending, timeout=15):
    """Wait for the gated step, at most timeout seconds; a send that ended first raises its error or fails."""
    reached = asyncio.ensure_future(gate.reached.wait())
    done, _ = await asyncio.wait({reached, sending}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    if reached not in done:
        reached.cancel()
        if sending in done:
            raise AssertionError(f"the turn ended before its gated step: {sending.result()}")
        sending.cancel()
        raise AssertionError("the gated step did not start in time")


async def exported_conversation(client, project, conversation, destination):
    """A project export's record and Markdown of one conversation."""
    run = await archived_run(client, f"/api/projects/{project}/export", {"destination": str(destination)})
    assert run.status == "succeeded", run
    path = destination / run.result["file"].rsplit("/", 1)[1]
    [found] = [c for c in json.loads(read(path, "conversations.json")) if c["id"] == conversation]
    return found, read(path, f"conversations/{conversation}.md").decode()


async def test_an_export_holds_a_note_not_read_yet_and_then_as_read_once(tmp_path):
    # PR 59 batch 1, item 1: a note sent while its turn runs, not read by a step yet and not queued yet, was in neither
    # the turn's steering nor the waiting messages
    from agentic import Scripted, call
    from test_follow_up import Gate, running_run, steer
    destination = tmp_path / "chosen"
    destination.mkdir()
    gate = Gate(0)
    provider = Scripted(None, "Done.")
    provider.script[0] = gate.wrap(provider, {"calls": [call("list_materials")]})
    async with started(tmp_path / "data", provider) as client:
        project = await new_project(client)
        conversation = (await client.post("/api/conversations", json={"project_id": project})).json()["id"]
        sending = asyncio.create_task(send(client, conversation, "Which papers do I have?"))
        await step_reached(gate, sending)
        assert (await steer(client, await running_run(client, conversation), "Only recent ones")).status_code == 200
        waiting, markdown = await exported_conversation(client, project, conversation, destination)
        [turn] = waiting["turns"]
        assert [(n["text"], n["state"]) for n in turn["steering"]] == [("Only recent ones", "pending")]
        assert waiting["queued"] == [] and "*Note for Scholia, not read yet: Only recent ones*" in markdown
        gate.open.set()
        assert (await asyncio.wait_for(sending, 30))[-1]["status"] == "succeeded"
        done, markdown = await exported_conversation(client, project, conversation, destination)
        assert [(n["text"], n["state"]) for n in done["turns"][0]["steering"]] == [("Only recent ones", "read")]
        assert done["queued"] == [] and markdown.count("Only recent ones") == 1


async def test_an_export_holds_a_note_queued_at_its_turns_end_only_as_waiting(tmp_path):
    # PR 59 batch 1, item 1: no step was left to read it, so the turn's end queued it: once, as a waiting message
    from agentic import Scripted
    from test_follow_up import Gate, running_run, steer
    destination = tmp_path / "chosen"
    destination.mkdir()
    gate = Gate(0)
    provider = Scripted(None)
    provider.script.append(gate.wrap(provider, "The answer."))
    provider.script.pop(0)
    async with started(tmp_path / "data", provider) as client:
        project = await new_project(client)
        conversation = (await client.post("/api/conversations", json={"project_id": project})).json()["id"]
        sending = asyncio.create_task(send(client, conversation, "How many?"))
        await step_reached(gate, sending)  # the last step (an answer) is in flight
        assert (await steer(client, await running_run(client, conversation), "Also say how many")).status_code == 200
        gate.open.set()
        assert (await asyncio.wait_for(sending, 30))[-1]["status"] == "succeeded"
        found, markdown = await exported_conversation(client, project, conversation, destination)
    assert found["turns"][0]["steering"] == [] and [q["text"] for q in found["queued"]] == ["Also say how many"]
    assert markdown.count("Also say how many") == 1


async def test_a_private_project_exports_only_encrypted(tmp_path):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        project = await new_project(client, "Interviews", "local_only")
        await client.post("/api/conversations", json={"project_id": project, "title": "Participant 7"})
        refused = await client.post(f"/api/projects/{project}/export", json={"destination": str(destination)})
        assert (refused.status_code, refused.json()["code"]) == (400, "passphrase_required")
        run = await archived_run(client, f"/api/projects/{project}/export",
                            {"destination": str(destination), "passphrase": PASSPHRASE})
        assert run.status == "succeeded" and run.result["encrypted"] is True
        missing = await client.post(f"/api/projects/{new_id()}/export", json={"destination": str(destination)})
        assert missing.status_code == 404
    [path] = destination.iterdir()
    assert b"Participant 7" not in path.read_bytes()  # titles are inside, never in the names
    assert b"Participant 7" in read(path, "conversations.json", PASSPHRASE)


def held_at(monkeypatch, name, after=False):
    """Hold the archive's thread at its first call of backups.<name> (after it returns, when
    after), until the returned Event is set; reached is set once it is held there."""
    reached, go, real = threading.Event(), threading.Event(), getattr(backups_module, name)

    def held(*args):
        first = not reached.is_set()
        result = real(*args) if after else None
        if first:
            reached.set()
            go.wait(10)
        return result if after else real(*args)

    monkeypatch.setattr(backups_module, name, held)
    return reached, go


class Destination:
    """What an archive writes to its destination file, below its guard: each write's size, and a
    hold at the first write of at least hold_at bytes, inside the archive's lock."""

    def __init__(self, monkeypatch, hold_at=None, then=None):
        self.sizes, self.reached, self.go, self.hold_at, self.then = [], threading.Event(), threading.Event(), \
            hold_at, then
        real, outer = backups_module._Guarded, self

        class Recording:
            def __init__(self, raw):
                self.raw = raw

            def write(self, data):
                if outer.hold_at is not None and len(data) >= outer.hold_at and not outer.reached.is_set():
                    outer.reached.set()
                    outer.go.wait(10)
                written = self.raw.write(data)
                outer.sizes.append(len(data))
                if outer.then and len(outer.sizes) == outer.then[0]:
                    outer.then[1]()
                return written

            def __getattr__(self, name):
                return getattr(self.raw, name)

        monkeypatch.setattr(backups_module, "_Guarded", lambda raw, archive: real(Recording(raw), archive))


async def archived_while(client, monkeypatch, url, destination, point, change):
    """Start an archive to destination without a passphrase, hold it at point, make change through
    the API, let it go on, and return its run once it has ended."""
    reached, go = held_at(monkeypatch, *point)
    task = asyncio.create_task(archived_run(client, url, {"destination": str(destination)}))
    await asyncio.to_thread(reached.wait, 10)
    changed = await change()
    assert changed.status_code == 200, changed.text
    go.set()
    return await task


POINTS = {"before its first write": ("_free_name",), "with its content written": ("_fsync",)}


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("archive", ["export", "full backup"])
async def test_a_project_made_stricter_while_an_archive_is_written_stops_it(tmp_path, monkeypatch, archive, point):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        project = await new_project(client, "Interviews")
        await client.post("/api/conversations", json={"project_id": project, "title": "Participant 7"})
        url = f"/api/projects/{project}/export" if archive == "export" else "/api/backups/full"
        refused = await archived_while(client, monkeypatch, url, destination, POINTS[point], lambda: client.post(
            f"/api/projects/{project}/sensitivity", json={"level": "private"}))
        assert (refused.status, refused.code) == ("failed", "passphrase_required")
        assert list(destination.iterdir()) == []  # what it wrote is gone
        run = await archived_run(client, url, {"destination": str(destination), "passphrase": PASSPHRASE})
        assert run.status == "succeeded" and run.result["encrypted"] is True


@pytest.mark.parametrize("held", ["a write of its content", "its naming"])
async def test_a_stricter_level_applies_only_once_the_archive_can_write_no_more(tmp_path, monkeypatch, held):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        project = await new_project(client, "Interviews")
        sha256 = await stored_material(client, project, os.urandom(3 << 20), "application/pdf")
        assert sha256
        if held == "its naming":
            reached, go = held_at(monkeypatch, "_publish", after=True)  # inside the archive's hold
        else:
            written = Destination(monkeypatch, hold_at=backups_module._CHUNK)  # a full piece of the file
            reached, go = written.reached, written.go
        exporting = asyncio.create_task(archived_run(client, f"/api/projects/{project}/export",
                                                {"destination": str(destination)}))
        await asyncio.to_thread(reached.wait, 10)
        change = asyncio.create_task(client.post(f"/api/projects/{project}/sensitivity", json={"level": "private"}))
        await asyncio.sleep(0.3)
        assert not change.done()  # not confirmed while the archive can still write
        assert (await rows(client, "SELECT sensitivity FROM projects WHERE id = ?", project)) == [("normal",)]
        assert project in client.state["gate"]._under_way  # the project's requests are held meanwhile
        go.set()
        assert (await change).status_code == 200
        run = await exporting
        assert (await rows(client, "SELECT sensitivity FROM projects WHERE id = ?", project)) == [("private",)]
    if held == "its naming":  # complete before the change took effect
        assert run.status == "succeeded" and len(list(destination.iterdir())) == 1
    else:  # its write in progress finished; nothing more was written, and what it wrote is gone
        assert (run.status, run.code) == ("failed", "passphrase_required")
        assert list(destination.iterdir()) == []


@pytest.mark.parametrize("change", ["review lock", "move into a Private project", "move into a Normal project"])
async def test_locking_or_moving_a_conversation_out_stops_an_export(tmp_path, monkeypatch, change):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        project = await new_project(client, "Interviews")
        other = await new_project(client, "Other", "private" if change == "move into a Private project" else "normal")
        conversation = (await client.post("/api/conversations", json={"project_id": project,
                                                                      "title": "Participant 7"})).json()["id"]
        path, body = ((f"/api/projects/{project}/review-lock", {"locked": True}) if change == "review lock" else
                      (f"/api/conversations/{conversation}/move", {"project_id": other}))
        refused = await archived_while(client, monkeypatch, f"/api/projects/{project}/export", destination,
                                       POINTS["with its content written"], lambda: client.post(path, json=body))
        assert (refused.status, refused.code) == ("failed", "passphrase_required")
        assert list(destination.iterdir()) == []


async def test_a_move_whose_request_is_cancelled_still_stops_the_source_exports_until_it_ends(tmp_path, monkeypatch):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        source, other = await new_project(client, "Interviews"), await new_project(client, "Other")
        conversation = (await client.post("/api/conversations", json={"project_id": source,
                                                                      "title": "Participant 7"})).json()["id"]
        db, real, reached, go, holding = client.state["db"], client.state["db"].write, threading.Event(), \
            threading.Event(), [True]

        def write(fn, committed=None):  # the move's write, held before it commits
            if holding and holding.pop():
                reached.set()
                go.wait(10)
            return real(fn, committed)

        monkeypatch.setattr(db, "write", write)
        move = asyncio.create_task(client.post(f"/api/conversations/{conversation}/move", json={"project_id": other}))
        await asyncio.to_thread(reached.wait, 10)
        move.cancel()  # the request goes; the move it began is still under way
        await asyncio.sleep(0.1)
        export = asyncio.create_task(archived_run(client, f"/api/projects/{source}/export",
                                             {"destination": str(destination)}))
        await asyncio.sleep(0.1)
        go.set()
        with contextlib.suppress(asyncio.CancelledError):
            await move
        run = await export
        assert (run.status, run.code) == ("failed", "passphrase_required")
        assert list(destination.iterdir()) == []
        assert await rows(client, "SELECT project_id FROM conversations WHERE id = ?", conversation) == [(other,)]


async def test_an_archive_writes_at_most_a_chunk_at_a_time(tmp_path, monkeypatch):
    destination, source = tmp_path / "chosen", tmp_path / "big.bin"
    destination.mkdir()
    source.write_bytes(os.urandom(3 * backups_module._CHUNK + 12345))  # incompressible
    text = os.urandom(2 * backups_module._CHUNK + 777)  # a large entry given whole
    written = Destination(monkeypatch)
    path = await asyncio.to_thread(
        backups_module._write_zip, destination, "scholia-project", [("big.bin", source), ("text.md", text)], None,
        stop=lambda: False, audit=lambda path: None, archive=backups_module._Archive(None, stopped=False))
    assert written.sizes and max(written.sizes) <= backups_module._CHUNK
    assert sum(written.sizes) >= path.stat().st_size  # all of it through the guard (headers are rewritten)
    assert read(path, "big.bin") == source.read_bytes() and read(path, "text.md") == text


async def test_a_stopped_archive_writes_nothing_more_not_even_its_closing_records(tmp_path, monkeypatch):
    destination, source = tmp_path / "chosen", tmp_path / "big.bin"
    destination.mkdir()
    source.write_bytes(os.urandom(2 * backups_module._CHUNK))
    archive = backups_module._Archive(None, stopped=False)
    written = Destination(monkeypatch, then=(2, lambda: setattr(archive, "stopped", True)))
    with pytest.raises(backups_module.BackupError) as error:
        await asyncio.to_thread(backups_module._write_zip, destination, "scholia-project", [("big.bin", source)],
                                None, stop=lambda: False, audit=lambda path: None, archive=archive)
    assert (error.value.status, error.value.code) == (400, "passphrase_required")
    assert len(written.sizes) == 2  # no write after the stop: no buffered data, header or central directory
    assert list(destination.iterdir()) == []


async def test_archives_holding_a_project_stop_once_their_write_in_progress_ends(tmp_path):
    archives = backups_module.Archives()
    with archives.watching({"a"}) as of_a, archives.watching({"b"}) as of_b, archives.watching(None) as of_all:
        of_a.lock.acquire()  # a write of it in progress
        entered = asyncio.Event()

        async def change():
            async with archives.stricter("a"):
                entered.set()
                with archives.watching({"a"}) as meanwhile:  # registered while the change is pending
                    assert meanwhile.stopped
                await asyncio.sleep(0)

        task = asyncio.create_task(change())
        await asyncio.sleep(0.2)
        assert not entered.is_set()  # it waits for that write
        of_a.lock.release()
        await task
        assert (of_a.stopped, of_b.stopped, of_all.stopped) == (True, False, True)
        with archives.watching({"a"}) as later:  # after the change: it reads the new level
            assert not later.stopped
    with pytest.raises(RuntimeError), archives.watching({"c"}):
        raise RuntimeError("its archive failed")
    assert not archives._writing  # each one leaves the register, however it ends


async def test_an_archive_of_text_alone_stops_when_the_app_closes_and_leaves_nothing(tmp_path):
    destination = tmp_path / "chosen"
    destination.mkdir()
    closing = iter([False, False])  # the app closes once the first entry is written
    with pytest.raises(backups_module.BackupError) as error:
        await asyncio.to_thread(backups_module._write_zip, destination, "scholia-project",
                                [("a.md", b"text"), ("b.md", b"more")], None, stop=lambda: next(closing, True),
                                audit=lambda path: None)
    assert (error.value.status, error.value.code) == (503, "closing")
    assert list(destination.iterdir()) == []


async def test_an_export_whose_last_check_fails_leaves_no_file(tmp_path, monkeypatch):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        project = await new_project(client)
        db, real, written = client.state["db"], backups_module._write_zip, threading.Event()

        def write_zip(*args, **options):
            path = real(*args, **options)
            written.set()
            return path

        def read(fn, real_read=db.read):
            if written.is_set():  # the check that the project still exists, once the file is there
                raise backups_module.DatabaseClosedError("the database is closed")
            return real_read(fn)

        monkeypatch.setattr(backups_module, "_write_zip", write_zip)
        monkeypatch.setattr(db, "read", read)
        started_run = await client.post(f"/api/projects/{project}/export", json={"destination": str(destination)})
        assert started_run.status_code == 202
        await background_idle(client)  # the list reads the database too: it is read once the run has ended
        monkeypatch.undo()
        run = await run_finished(client, started_run.json()["run_id"])
        assert (run["status"], run["result"]["reason"]) == ("failed", "closing")
    assert list(destination.iterdir()) == []


@pytest.mark.parametrize("language, lines", [
    ("en", ["# Untitled conversation", "## Researcher (t1)", "## From another conversation (t2)",
            "*No answer: Failed*"]),
    ("zh-CN", ["# 未命名对话", "## 研究者 (t1)", "## 来自另一个对话 (t2)", "*没有回答：失败*"])])
async def test_an_exports_headings_are_in_the_interface_language(language, lines):
    conversation = {"title": None, "turns": [
        {"author": "researcher", "started_at": "t1", "message": {"text": "Q"}, "answer": {"text": "A"},
         "status": "succeeded"},
        {"author": "parent", "started_at": "t2", "message": {"text": "Q2"}, "answer": None, "status": "failed"}]}
    written = backups_module._conversation_markdown(conversation, language).decode().splitlines()
    assert all(line in written for line in lines)


async def test_a_project_export_takes_the_interface_language(tmp_path):
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        project = await new_project(client)
        conversation = (await client.post("/api/conversations", json={"project_id": project,
                                                                      "title": "Sampling"})).json()["id"]
        await send(client, conversation, "How large a sample do I need?")
        url = f"/api/projects/{project}/export"
        unknown = await client.post(url, json={"destination": str(destination), "language": "fr"})
        assert (unknown.status_code, unknown.json()["code"]) == (400, "invalid_request")  # a supported one only
        run = await archived_run(client, url, {"destination": str(destination), "language": "zh-CN"})
        assert run.status == "succeeded", run
    [path] = destination.iterdir()
    assert "## 研究者 (" in read(path, f"conversations/{conversation}.md").decode()


async def test_a_restored_app_takes_requests_only_once_its_runs_are_recovered(tmp_path, monkeypatch):
    from backend.runs import Harness
    real, seen = Harness.recover, []

    async def recover(self, kick=True):
        seen.append(state.get("harness") is self)  # visible to requests while it recovers?
        await real(self, kick)

    async with started(tmp_path / "data") as client:
        state = client.state
        backup = (await client.post("/api/backups")).json()["id"]
        monkeypatch.setattr(Harness, "recover", recover)
        assert (await client.post("/api/backups/restore", json={"generation": backup})).status_code == 200
    assert seen == [False]


# A restore excludes every other change


def hold(monkeypatch, owner, name):
    """Hold owner.name (run in a worker thread) until released: (started, release) events."""
    started_, release = threading.Event(), threading.Event()
    real = getattr(owner, name)

    def held(*args, **kwargs):
        started_.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, held)
    return started_, release


async def test_during_a_restore_only_health_the_backups_and_the_restore_are_served(tmp_path, monkeypatch):
    data = tmp_path / "data"
    async with started(data) as client:
        conversation = (await client.post("/api/conversations", json={"title": "t"})).json()["id"]
        backup = (await client.post("/api/backups")).json()["id"]
        read = (await client.get("/api/settings")).json()["hash"]
        swapping, release = hold(monkeypatch, backups_module, "_put_in_place")
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        await asyncio.to_thread(swapping.wait, 10)
        refused = [
            await client.put("/api/settings", json={"hash": read, "updates": {"ui.language": "zh-CN"}}),
            await client.put("/api/instructions", json={"text": "Written during the restore"}),
            await client.post("/api/projects", json={"name": "Created during the restore"}),
            await client.post(f"/api/conversations/{conversation}/message/stream", json={"content": "hi"}),
            await client.get("/api/projects"),  # reads, and GET routes that write an audit row, too
            await client.get("/api/providers/openrouter/models"),
            await client.post("/api/backups/restore", json={"generation": backup}),  # one restore at a time
        ]
        assert [(r.status_code, r.json()["code"]) for r in refused] == [(503, "restoring")] * 6 + [(409, "restoring")]
        assert (await client.get("/api/health")).status_code == 200
        assert (await client.get("/api/backups")).status_code == 200
        release.set()
        assert (await restore).status_code == 200
        assert (await client.get("/api/instructions")).json()["text"] == ""  # nothing landed in the swap
        assert {p["name"] for p in (await client.get("/api/projects")).json()["projects"]} == {"General"}
        assert (await client.put("/api/instructions", json={"text": "After"})).status_code == 200  # served again


async def test_a_turn_running_when_a_restore_starts_ends_before_the_safety_copy(tmp_path, monkeypatch):
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        await send(client, (await client.post("/api/conversations", json={"title": "t"})).json()["id"])
        client.provider.started.clear()  # the catalog and the endpoints, read: what is held next is the call
        client.provider.hold = asyncio.Event()
        conversation = (await client.post("/api/conversations", json={"title": "t"})).json()["id"]
        turn = asyncio.create_task(send(client, conversation))
        await client.provider.started.wait()
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert response.status_code == 200
        assert (await turn)[-1]["status"] == "interrupted"
        client.provider.hold.set()
        safety = data / "backups" / response.json()["safety_copy"] / DB_NAME
    conn = sqlite3.connect(safety.as_uri() + "?mode=ro", uri=True)
    try:  # the safety copy holds the turn as it ended, nothing it could commit after the copy
        assert conn.execute("SELECT status FROM runs WHERE kind = 'turn' ORDER BY started_at").fetchall() == [
            ("succeeded",), ("interrupted",)]  # the turn that read the catalog first, then the one running
    finally:
        conn.close()


async def test_a_request_let_in_before_the_app_was_limited_is_refused_once_inside(tmp_path):
    data = tmp_path / "data"
    async with started(data) as client:
        state = client.state
        async with state["writers"].alone():  # as a restore holds it
            save = asyncio.create_task(client.put("/api/instructions", json={"text": "Queued"}))
            await asyncio.sleep(0.1)
            assert not save.done()  # it passed the first check and waits inside the gate
            backups_module._limit(state, "restore_interrupted", "a restore could neither be finished nor undone")
        response = await save
        assert (response.status_code, response.json()["code"]) == (503, "restore_interrupted")
        assert not (data / "AGENTS.md").exists()


async def test_a_cancelled_restore_waiting_its_turn_lets_every_queued_request_in():
    writers = backups_module.Writers()
    release = asyncio.Event()
    entered = []

    async def request(name):  # a request that stays inside, as a slow save does
        async with writers.shared():
            entered.append(name)
            await release.wait()

    async def restoring():
        async with writers.alone():
            pass

    async with writers.shared():
        restore = asyncio.create_task(restoring())  # waits for the request inside
        await asyncio.sleep(0)
        queued = [asyncio.create_task(request(name)) for name in ("first", "second")]  # behind the restore
        await asyncio.sleep(0)
        assert entered == []
        restore.cancel()  # the restore's request went away: both are eligible now
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert sorted(entered) == ["first", "second"]
    release.set()
    await asyncio.gather(*queued)


async def test_a_restore_waits_for_a_deletion_and_its_purge(tmp_path, monkeypatch):
    import backend.app as app_module
    async with started(tmp_path / "data") as client:
        conversation = (await client.post("/api/conversations", json={"title": "Participant 7"})).json()["id"]
        older = (await client.post("/api/backups")).json()["id"]  # it holds the conversation
        deleted, release = hold(monkeypatch, app_module, "delete")  # committed; the purge has not begun
        deletion = asyncio.create_task(client.delete(f"/api/conversations/{conversation}",
                                                     params={"purge_backups": "true"}))
        await asyncio.to_thread(deleted.wait, 10)
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": older}))
        await asyncio.sleep(0.2)
        assert not restore.done()  # it would bring the conversation back between the deletion and its purge
        release.set()
        assert (await deletion).json()["purged_backups"] >= 1
        assert (await restore).status_code == 404  # the backup that held it was purged first
        assert (await client.get(f"/api/conversations/{conversation}")).status_code == 404


async def test_a_cancelled_deletion_still_purges_the_backups(tmp_path, monkeypatch):
    import backend.app as app_module
    async with started(tmp_path / "data") as client:
        conversation = (await client.post("/api/conversations", json={"title": "Participant 7"})).json()["id"]
        await client.post("/api/backups")
        deleting, release = hold(monkeypatch, app_module, "delete")
        deletion = asyncio.create_task(client.delete(f"/api/conversations/{conversation}",
                                                     params={"purge_backups": "true"}))
        await asyncio.to_thread(deleting.wait, 10)
        deletion.cancel()  # the window closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await deletion
        assert len(await audit(client, "backup_purge")) == 1  # its object is gone, so it could not be asked again
        assert len((await client.get("/api/backups")).json()["backups"]) == 1


async def test_a_restore_refuses_when_running_work_does_not_stop_and_runs_on(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        real = Harness.shutdown

        async def stuck(self, timeout=10.0):
            await real(self, timeout)
            return 1  # a task still running after the timeout

        monkeypatch.setattr(Harness, "shutdown", stuck)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "work_running")
        monkeypatch.setattr(Harness, "shutdown", real)
        assert (await client.post("/api/projects", json={"name": "After"})).status_code == 201  # running again


async def test_a_refused_restore_of_a_damaged_app_leaves_its_harness_stopped(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        client.state["db"]._damaged = "integrity_check failed"  # as a backup's full check marks it
        real, resumed = Harness.shutdown, []

        async def stuck(self, timeout=10.0):
            await real(self, timeout)
            return 1  # a task still running after the timeout

        async def resume(self):
            resumed.append(True)

        monkeypatch.setattr(Harness, "shutdown", stuck)
        monkeypatch.setattr(Harness, "resume", resume)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "work_running")
        assert resumed == []  # nothing runs in a limited app
        assert (await client.get("/api/health")).json().get("database_damaged")


async def test_damage_found_while_a_restore_waits_for_work_to_stop_leaves_the_harness_stopped(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        real, resumed, db = Harness.shutdown, [], client.state["db"]

        async def stuck(self, timeout=10.0):
            await real(self, timeout)
            db._damaged = "integrity_check failed"  # a backup let in before found it meanwhile
            return 1  # a task still running after the timeout

        async def resume(self):
            resumed.append(True)

        monkeypatch.setattr(Harness, "shutdown", stuck)
        monkeypatch.setattr(Harness, "resume", resume)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "work_running")
        assert resumed == []


async def test_background_runs_start_at_launch_only_once_the_launch_backup_has_checked_the_database(tmp_path,
                                                                                                    monkeypatch):
    from backend.runs import Harness
    kicked = []

    async def kick(self):
        kicked.append(True)

    def finds_damage(self):  # the launch's daily backup: its full check fails
        self._damaged = "integrity_check failed"

    monkeypatch.setattr(Harness, "kick_background", kick)
    monkeypatch.setattr(Database, "backup_if_due", finds_damage)
    async with started(tmp_path / "data", setup=False) as client:  # limited: setup is refused too
        assert kicked == []  # nothing runs on its own on a database found damaged
        assert (await client.get("/api/health")).json().get("database_damaged")
    monkeypatch.undo()
    monkeypatch.setattr(Harness, "kick_background", kick)
    async with started(tmp_path / "other"):
        assert kicked == [True]  # a sound database's runs start after its launch backup


async def test_damage_found_while_writes_are_released_leaves_the_harness_stopped(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        real, real_release, resumed = Harness.shutdown, Database.release_writes, []

        async def stuck(self, timeout=10.0):
            await real(self, timeout)
            return 1  # a task still running after the timeout

        def release_then_damaged(self):
            real_release(self)
            self._damaged = "integrity_check failed"  # found by a check that ran meanwhile

        async def resume(self):
            resumed.append(True)

        monkeypatch.setattr(Harness, "shutdown", stuck)
        monkeypatch.setattr(Harness, "resume", resume)
        monkeypatch.setattr(Database, "release_writes", release_then_damaged)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "work_running")
        assert resumed == []


async def test_a_backup_that_finds_the_database_damaged_stops_the_work_running_on_it(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        stopped = []
        real = Harness.shutdown

        async def shutdown(self, timeout=10.0):
            stopped.append(True)
            return await real(self, timeout)

        import backend.db.database as database_module

        def failing_check(path, check, **kwargs):
            raise database_module.DatabaseDamagedError(f"{check} failed: synthetic")

        monkeypatch.setattr(Harness, "shutdown", shutdown)
        monkeypatch.setattr(database_module, "_open_checked", failing_check)
        response = await client.post("/api/backups")  # Back up now: its full check fails
        assert (response.status_code, response.json()["code"]) == (409, "database_damaged")
        for _ in range(100):
            if stopped:
                break
            await asyncio.sleep(0.01)
        assert stopped and client.state["harness"].registry.closed  # nothing more is admitted or runs on it


async def test_a_backup_rotated_away_while_staged_is_still_restored(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        real = backups_module._stage

        def staged_then_rotated(data_dir, body, staging):
            real(data_dir, body, staging)
            shutil.rmtree(data_dir / "backups" / body.generation)  # as retention may, before the swap

        monkeypatch.setattr(backups_module, "_stage", staged_then_rotated)
        assert (await client.post("/api/backups/restore", json={"generation": backup})).status_code == 200


async def test_a_listing_writing_its_audit_row_when_a_restore_starts_is_waited_for(tmp_path):
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        client.provider.hold = asyncio.Event()
        listing = asyncio.create_task(client.get("/api/providers/openrouter/models"))
        await client.provider.started.wait()  # its request is out; its audit row is written
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        await asyncio.sleep(0.2)
        assert not restore.done()  # it waits for the listing to end before copying anything
        client.provider.hold.set()
        assert (await listing).status_code == 200
        response = await restore
        assert response.status_code == 200
    conn = sqlite3.connect((data / "backups" / response.json()["safety_copy"] / DB_NAME).as_uri() + "?mode=ro", uri=True)
    try:  # the listing's outbound audit row is in the safety copy, not lost with the old database
        assert conn.execute("SELECT count(*) FROM audit_log WHERE event = 'outbound'").fetchone()[0] >= 1
    finally:
        conn.close()


async def test_a_restore_refused_for_work_that_does_not_stop_leaves_that_work_with_its_harness(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        harness, release = client.state["harness"], asyncio.Event()
        stuck = harness._detach(release.wait())  # detached work that outlasts the shutdown's wait
        real = Harness.shutdown
        monkeypatch.setattr(Harness, "shutdown", lambda self, timeout=10.0: real(self, 0.05))
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "work_running")
        assert client.state["harness"] is harness and stuck in harness._tasks  # not replaced: it still owns the work
        assert not harness.registry.closed
        conversation = (await client.post("/api/conversations", json={"title": "t"})).json()["id"]
        assert (await send(client, conversation))[-1]["status"] == "succeeded"  # it admits turns again
        release.set()
        await stuck
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert response.status_code == 200, response.text  # nothing left running: it goes ahead


async def test_a_write_a_cancelled_task_left_running_never_lands_after_the_safety_copy(tmp_path, monkeypatch):
    import time
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        db = client.state["db"]
        running, go, outcome = threading.Event(), threading.Event(), []

        def late_write():  # a worker its cancelled task no longer waits for, paused before its write
            running.set()
            go.wait(5)
            try:
                db.write(lambda conn: conn.execute("INSERT INTO audit_log (event, data) VALUES ('late', '{}')"))
                outcome.append("committed")
            except Exception as error:
                outcome.append(type(error).__name__)

        task = asyncio.create_task(asyncio.to_thread(late_write))
        await asyncio.to_thread(running.wait, 5)
        task.cancel()  # the task ends; its worker thread goes on
        real_backup = Database.backup

        def safety_copy_then_the_late_write(self, *args, **kwargs):
            generation = real_backup(self, *args, **kwargs)
            go.set()
            deadline = time.monotonic() + 5
            while not outcome and time.monotonic() < deadline:
                time.sleep(0.01)
            return generation

        monkeypatch.setattr(Database, "backup", safety_copy_then_the_late_write)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert response.status_code == 200, response.text
    conn = sqlite3.connect((data / "backups" / response.json()["safety_copy"] / DB_NAME).as_uri() + "?mode=ro", uri=True)
    try:
        in_copy = conn.execute("SELECT count(*) FROM audit_log WHERE event = 'late'").fetchone()[0]
    finally:
        conn.close()
    assert outcome == ["DatabaseClosedError"] and in_copy == 0  # refused, never committed after the copy


async def test_a_restore_whose_safety_copy_fails_leaves_the_app_writing(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]

        refused = []

        def failing(self, *args, **kwargs):
            try:  # writes are held from before the safety copy
                self.write(lambda conn: conn.execute("INSERT INTO audit_log (event, data) VALUES ('late', '{}')"))
            except Exception as error:
                refused.append(type(error).__name__)
            raise OSError("I/O error")

        monkeypatch.setattr(Database, "backup", failing)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (500, "safety_copy_failed")
        assert refused == ["DatabaseClosedError"]
        assert (await client.post("/api/projects", json={"name": "After"})).status_code == 201  # admitted again


async def test_a_restore_that_fails_unexpectedly_before_the_swap_leaves_the_app_running(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        harness, real, calls = client.state["harness"], backups_module._purges, []

        async def failing_the_second_time(state):  # the check made once every request is out
            calls.append(True)
            if len(calls) == 2:
                raise OSError("I/O error")
            return await real(state)

        monkeypatch.setattr(backups_module, "_purges", failing_the_second_time)
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (500, "restore_failed")
        assert not harness.registry.closed and not client.state["db"]._held
        assert (await client.post("/api/projects", json={"name": "After"})).status_code == 201


async def test_a_write_queued_before_a_restore_is_in_its_safety_copy(tmp_path):
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        db = client.state["db"]
        writing, go = threading.Event(), threading.Event()

        def slow(conn):  # queued and running on the writer, its task cancelled
            writing.set()
            go.wait(5)
            conn.execute("INSERT INTO audit_log (event, data) VALUES ('queued', '{}')")

        task = asyncio.create_task(asyncio.to_thread(db.write, slow))
        await asyncio.to_thread(writing.wait, 5)
        task.cancel()
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        await asyncio.sleep(0.3)
        assert not restore.done()  # it waits for the write already queued
        go.set()
        response = await restore
        assert response.status_code == 200, response.text
    conn = sqlite3.connect((data / "backups" / response.json()["safety_copy"] / DB_NAME).as_uri() + "?mode=ro", uri=True)
    try:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE event = 'queued'").fetchone()[0] == 1
    finally:
        conn.close()


async def test_a_title_run_a_refused_restore_stopped_runs_again(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        harness, calling, calls = client.state["harness"], asyncio.Event(), []

        async def title(body):
            calls.append(body)
            if len(calls) == 1:  # the first title call waits until the restore's shutdown stops it
                calling.set()
                await asyncio.Event().wait()
            return client.provider.answer("Cohort studies")

        client.provider.title_replies = [title, title]
        conversation = (await client.post("/api/conversations", json={})).json()["id"]
        await send(client, conversation)
        await calling.wait()
        release = asyncio.Event()
        stuck = harness._detach(release.wait())  # other work that outlasts the shutdown's wait
        real = Harness.shutdown
        monkeypatch.setattr(Harness, "shutdown", lambda self, timeout=10.0: real(self, 0.2))
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "work_running")
        release.set()
        await stuck
        await background_idle(client)
        assert len(calls) == 2  # the stopped title run started again on the same harness
        assert (await client.get(f"/api/conversations/{conversation}")).json()["title"] == "Cohort studies"


async def test_a_title_run_still_stopping_when_a_restore_is_refused_runs_again_once_stopped(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        calling, calls = asyncio.Event(), []

        async def title(body):
            calls.append(body)
            if len(calls) == 1:  # the first title call takes longer to stop than the shutdown waits
                calling.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await asyncio.sleep(0.5)
                    raise
            return client.provider.answer("Cohort studies")

        client.provider.title_replies = [title, title]
        conversation = (await client.post("/api/conversations", json={})).json()["id"]
        await send(client, conversation)
        await calling.wait()
        real = Harness.shutdown
        monkeypatch.setattr(Harness, "shutdown", lambda self, timeout=10.0: real(self, 0.1))
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "work_running")
        await background_idle(client)
        assert len(calls) == 2  # started again once it had stopped, by the harness admitting again
        assert (await client.get(f"/api/conversations/{conversation}")).json()["title"] == "Cohort studies"


async def test_a_cancel_while_a_refused_restore_still_stops_a_title_run_ends_it(tmp_path, monkeypatch):
    from backend.runs import Harness
    async with started(tmp_path / "data") as client:
        backup = (await client.post("/api/backups")).json()["id"]
        calling, stopping, calls = asyncio.Event(), asyncio.Event(), []

        async def title(body):
            calls.append(body)
            calling.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:  # its cleanup outlasts the shutdown's wait
                stopping.set()
                await asyncio.sleep(0.5)
                raise

        client.provider.title_replies = [title, title]
        conversation = (await client.post("/api/conversations", json={})).json()["id"]
        await send(client, conversation)
        await calling.wait()
        [(run_id,)] = await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT id FROM runs WHERE workflow = 'title'").fetchall())  # S1-21a: an extraction runs beside it
        real = Harness.shutdown
        monkeypatch.setattr(Harness, "shutdown", lambda self, timeout=10.0: real(self, 0.1))
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "work_running")
        assert stopping.is_set() and run_id in client.state["harness"].registry.runs  # still stopping
        cancel = await client.post(f"/api/runs/{run_id}/cancel")  # the researcher's Cancel, admitted again
        assert cancel.json()["status"] == "cancelled"
        await background_idle(client)
        assert len(calls) == 1  # never started again
        [(status, reason)] = await rows(client, "SELECT status, cancel_reason FROM runs WHERE id = ?", run_id)
        assert (status, reason) == ("cancelled", "researcher")


async def test_the_backup_before_a_project_deletion_waits_for_a_restore_staging_its_backup(tmp_path, monkeypatch):
    data = tmp_path / "data"
    async with started(data) as client:
        project = (await client.post("/api/projects", json={"name": "Thesis"})).json()["id"]
        backup = (await client.post("/api/backups")).json()["id"]
        staging, release = hold(monkeypatch, backups_module, "_stage")
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        await asyncio.to_thread(staging.wait, 10)
        backed_up = threading.Event()
        real = backups_module.backup_before_deletion

        def backup_before_deletion(db):
            backed_up.set()
            return real(db)

        monkeypatch.setattr(backups_module, "backup_before_deletion", backup_before_deletion)
        deletion = asyncio.create_task(client.delete(f"/api/projects/{project}"))
        await asyncio.sleep(0.3)
        assert not backed_up.is_set()  # its retention could move the generation being staged
        release.set()
        assert (await restore).status_code == 200
        await deletion
        assert backed_up.is_set()


async def test_a_temporary_name_taken_by_someone_else_is_never_written_to_nor_removed_by_the_write(tmp_path):
    destination, theirs, run_id = tmp_path / "Backups", b"another writer's temporary file", str(uuid.uuid4())
    destination.mkdir()
    source = tmp_path / "a.txt"
    source.write_bytes(b"x")

    def audit(path):  # just before it creates its temporary file, another writer takes that name
        (destination / f".scholia-{run_id}.zip.tmp").write_bytes(theirs)

    with pytest.raises(FileExistsError):
        await asyncio.to_thread(backups_module._write_zip, destination, "scholia-backup", [("a.txt", source)],
                                None, stop=lambda: False, audit=audit, run_id=run_id)
    assert [p.read_bytes() for p in destination.iterdir()] == [theirs]  # theirs is left as it was


async def test_a_run_id_that_gives_no_temporary_name_writes_under_a_fresh_one(tmp_path):
    destination, audited = tmp_path / "Backups", []
    destination.mkdir()
    source = tmp_path / "a.txt"
    source.write_bytes(b"x")
    path = await asyncio.to_thread(backups_module._write_zip, destination, "scholia-backup", [("a.txt", source)],
                                   None, stop=lambda: False, audit=audited.append, run_id="../not-a-run")
    assert audited == [path] and list(destination.iterdir()) == [path]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Backups", "a.txt"]  # nothing written beside it


async def test_a_temporary_file_that_cannot_be_removed_after_a_failure_leaves_that_failure_as_it_was(tmp_path):
    destination, checks = tmp_path / "Backups", []
    destination.mkdir()
    source = tmp_path / "a.txt"
    source.write_bytes(b"x")

    def stop():  # at its second check the app is closing, and the folder refuses removals
        checks.append(True)
        if len(checks) == 2:
            destination.chmod(0o500)
        return len(checks) >= 2

    try:
        with pytest.raises(backups_module.BackupError) as raised:
            await asyncio.to_thread(backups_module._write_zip, destination, "scholia-backup", [("a.txt", source)],
                                    None, stop=stop, audit=lambda path: None)
        assert raised.value.code == "closing"  # not the removal's refusal
        [left] = destination.iterdir()  # a known limit: its run ends with that failure, so no launch restarts it
        assert left.name.startswith(".scholia-") and left.name.endswith(".zip.tmp")
    finally:
        destination.chmod(0o700)


async def test_an_archive_named_whose_temporary_name_cannot_be_removed_does_not_stay_named(tmp_path, monkeypatch):
    import errno
    destination, real = tmp_path / "Backups", backups_module.Path.unlink
    destination.mkdir()
    source = tmp_path / "a.txt"
    source.write_bytes(b"x")

    def unlink(self, missing_ok=False):  # its temporary name cannot be removed, once named or after
        if self.name.endswith(".zip.tmp"):
            raise OSError(errno.EIO, "I/O error")
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(backups_module.Path, "unlink", unlink)
    with pytest.raises(OSError):
        await asyncio.to_thread(backups_module._write_zip, destination, "scholia-backup", [("a.txt", source)],
                                None, stop=lambda: False, audit=lambda path: None)
    assert [p.name.endswith(".zip.tmp") for p in destination.iterdir()] == [True]  # its archive's name is removed


# The temporary file a crash left: removed when a launch ends its run interrupted (_remove_temporary)


def remove(folder, run_id):
    """_remove_temporary, which must end within 5 s: it never opens what it finds at the name, so nothing holds it."""
    thread = threading.Thread(target=backups_module._remove_temporary, args=(str(folder), run_id), name="remover",
                              daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()


def removals_ended():
    """Wait for the removals a run's ending started (backups._start_removal), which it does not wait for itself: each
    must end within 10 s."""
    for thread in threading.enumerate():
        if thread.name == "scholia-archive-removal":
            thread.join(10)
            assert not thread.is_alive()


async def ended(client, run_id, timeout=15.0):
    """The run's status as its record holds it, once it has ended."""
    await run_finished(client, run_id, timeout)
    return (await rows(client, "SELECT status FROM runs WHERE id = ?", run_id))[0][0]


@pytest.mark.parametrize("kind", ["link", "folder", "fifo", "hard link"])
async def test_only_a_regular_file_at_the_runs_temporary_name_is_removed_and_never_what_it_leads_to(tmp_path, kind):
    folder, theirs, run_id = tmp_path / "chosen", tmp_path / "theirs.txt", str(uuid.uuid4())
    folder.mkdir()
    theirs.write_bytes(b"their file")
    at = folder / f".scholia-{run_id}.zip.tmp"
    {"link": lambda: at.symlink_to(theirs), "folder": at.mkdir, "fifo": lambda: os.mkfifo(at),
     "hard link": lambda: os.link(theirs, at)}[kind]()
    remove(folder, run_id)
    assert theirs.read_bytes() == b"their file"
    assert at.exists(follow_symlinks=False) is (kind != "hard link")  # a second name of a file goes, the file stays


async def test_a_recorded_folder_that_is_not_a_folder_is_never_opened_as_a_file(tmp_path):
    os.mkfifo(tmp_path / "chosen")
    remove(tmp_path / "chosen", str(uuid.uuid4()))  # opened as anything but a folder, it would wait for a writer


async def test_no_temporary_name_is_built_but_from_an_id_of_the_form_runs_have(tmp_path):
    folder = tmp_path / "chosen"
    (folder / ".scholia-x").mkdir(parents=True)
    (folder / ".scholia-x" / "y.zip.tmp").write_bytes(b"theirs")
    for run_id in ("x/y", "../x", "", None, 7, "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D",
                   "0a1b2c3d-4e5f-1a6b-8c7d-9e0f1a2b3c4d"):  # upper case; not the form new_id gives (version 4)
        assert backups_module._temporary_name(run_id) is None
    remove(folder, "x/y")
    assert (folder / ".scholia-x" / "y.zip.tmp").read_bytes() == b"theirs"


@pytest.mark.parametrize("refused", ["the folder", "the file"])
async def test_a_removal_the_system_refuses_leaves_the_file_and_says_so_without_its_path(tmp_path, caplog, refused):
    folder, run_id = tmp_path / "chosen", str(uuid.uuid4())
    folder.mkdir()
    at = folder / f".scholia-{run_id}.zip.tmp"
    at.write_bytes(b"partial")
    if refused == "the folder":  # EACCES: it cannot be written
        folder.chmod(0o500)
    else:  # EPERM: locked, as Finder's Locked does
        os.chflags(at, stat.UF_IMMUTABLE)
    try:
        with caplog.at_level(logging.WARNING, logger="backend.backups"):
            remove(folder, run_id)
    finally:
        folder.chmod(0o700)
        os.chflags(at, 0)
    assert at.read_bytes() == b"partial"
    assert "temporary file was left (PermissionError)" in caplog.text
    assert str(tmp_path) not in caplog.text and run_id not in caplog.text


def remover():
    return threading.current_thread().name == "remover"


async def test_the_folders_handle_is_closed_whatever_the_removal_meets(tmp_path, monkeypatch):
    import errno
    folder, run_id, fifo, locked, unreadable = tmp_path / "chosen", *(str(uuid.uuid4()) for _ in range(4))
    folder.mkdir()
    (folder / f".scholia-{run_id}.zip.tmp").write_bytes(b"partial")
    os.mkfifo(folder / f".scholia-{fifo}.zip.tmp")
    (folder / f".scholia-{locked}.zip.tmp").write_bytes(b"partial")
    os.chflags(folder / f".scholia-{locked}.zip.tmp", stat.UF_IMMUTABLE)  # its unlink is refused
    real_stat = os.stat

    def failing_stat(path, *args, **kwargs):  # the check of one name fails, the folder open
        if remover() and path == f".scholia-{unreadable}.zip.tmp":
            raise OSError(errno.EIO, "I/O error")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", failing_stat)
    before = len(os.listdir("/dev/fd"))
    try:
        for at, name in ((folder, run_id), (folder, run_id), (folder, fifo), (folder, locked), (folder, unreadable),
                         (tmp_path / "unplugged", run_id)):
            remove(at, name)  # removed; then not there; not a file; its unlink refused; its check failed; no folder
    finally:
        os.chflags(folder / f".scholia-{locked}.zip.tmp", 0)
    assert len(os.listdir("/dev/fd")) == before


@pytest.mark.parametrize("fails", [None, "the sync", "the close", "no full sync"])
async def test_a_removed_file_is_synced_gone_through_its_folders_handle_and_never_said_left(tmp_path, monkeypatch,
                                                                                            caplog, fails):
    import errno
    folder, run_id, opened, synced = tmp_path / "chosen", str(uuid.uuid4()), [], []
    folder.mkdir()
    at = folder / f".scholia-{run_id}.zip.tmp"
    at.write_bytes(b"partial")
    real_open, real_fcntl, real_fsync, real_close = os.open, backups_module.fcntl.fcntl, os.fsync, os.close

    def opening(path, *args, **kwargs):  # the remover's one handle: its folder's
        fd = real_open(path, *args, **kwargs)
        if remover():
            opened.append(fd)
        return fd

    def sync(how, fd):  # how it synced, what it was given, and whether the name was gone then
        if remover():
            synced.append((how, fd, not at.exists()))
            if fails == "the sync":
                raise OSError(errno.EIO, "I/O error")

    def fcntl(fd, command, *args):
        if command == backups_module.fcntl.F_FULLFSYNC:
            sync("full", fd)
        return real_fcntl(fd, command, *args)

    def fsync(fd):
        sync("plain", fd)
        return real_fsync(fd)

    def close(fd):
        real_close(fd)
        if remover() and fails == "the close":
            raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "close", close)
    if fails == "no full sync":  # a system without F_FULLFSYNC: the plain sync
        monkeypatch.setattr(backups_module, "fcntl", types.SimpleNamespace(fcntl=fcntl))
    else:
        monkeypatch.setattr(backups_module.fcntl, "fcntl", fcntl)
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        remove(folder, run_id)
    how = "plain" if fails == "no full sync" else "full"  # the drive's cache too, where the system can
    assert not at.exists() and len(opened) == 1 and synced == [(how, opened[0], True)]  # its folder, the name gone
    assert "was left" not in caplog.text


async def test_a_removal_whose_thread_cannot_start_is_said_left_and_raises_nothing(monkeypatch, caplog):
    class Unstartable:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(backups_module, "threading", types.SimpleNamespace(Thread=Unstartable))
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        backups_module._start_removal("/nowhere", str(uuid.uuid4()))
    assert "temporary file was left (RuntimeError)" in caplog.text


async def test_a_folder_moved_and_linked_from_where_it_was_is_still_reached(tmp_path):
    moved, run_id = tmp_path / "moved", str(uuid.uuid4())
    moved.mkdir()
    (moved / f".scholia-{run_id}.zip.tmp").write_bytes(b"partial")
    (tmp_path / "chosen").symlink_to(moved)
    remove(tmp_path / "chosen", run_id)
    assert list(moved.iterdir()) == []


async def left_running(data, *destinations):
    """Record a full backup run running to each destination, as a crash leaves one, for the next launch to restart;
    returns their ids."""
    ids = [str(uuid.uuid4()) for _ in destinations]
    async with started(data) as client:
        [general] = [p["id"] for p in (await client.get("/api/projects")).json()["projects"] if p["kind"] == "general"]
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.executemany(
            "INSERT INTO runs (id, project_id, kind, workflow, inputs) VALUES (?, ?, 'background', 'full_backup', ?)",
            [(run_id, general, json.dumps({"destination": destination, "encrypted": False}))
             for run_id, destination in zip(ids, destinations)]))
    return ids


async def test_a_launch_removes_the_file_its_unfinished_archive_was_writing_and_nothing_else(tmp_path):
    data, folder = tmp_path / "data", tmp_path / "chosen"
    folder.mkdir()
    [run_id] = await left_running(data, str(folder))
    at = folder / f".scholia-{run_id}.zip.tmp"  # whoever made it: the launch may remove a file at that exact name
    at.write_bytes(b"partial")
    others = {"notes.txt": b"notes", ".other.tmp": b"another program's", f".scholia-{uuid.uuid4()}.zip.tmp": b"other"}
    for name, content in others.items():
        (folder / name).write_bytes(content)
    async with started(data, setup=False) as client:
        status = await ended(client, run_id)
    removals_ended()
    assert status == "interrupted" and {path.name: path.read_bytes() for path in folder.iterdir()} == others


async def test_a_record_naming_no_folder_the_app_writes_to_removes_nothing_and_its_run_ends_interrupted(
        tmp_path, monkeypatch, caplog):
    data, folder = tmp_path / "data", tmp_path / "chosen"
    folder.mkdir()
    monkeypatch.chdir(tmp_path)  # where a relative folder would be read from
    ids = await left_running(data, "chosen", str(tmp_path / "cho\x00sen"), 7)
    for run_id in ids:
        (folder / f".scholia-{run_id}.zip.tmp").write_bytes(b"partial")
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        async with started(data, setup=False) as client:
            statuses = [await ended(client, run_id) for run_id in ids]
        removals_ended()
    assert statuses == ["interrupted"] * 3 and len(list(folder.iterdir())) == 3  # never failed; nothing removed
    assert caplog.text.count("temporary file was left (ValueError)") == 3 and str(tmp_path) not in caplog.text


async def test_a_removal_that_does_not_answer_holds_neither_its_runs_final_record_nor_other_writes(tmp_path,
                                                                                                   monkeypatch):
    data = tmp_path / "data"
    [run_id] = await left_running(data, str(tmp_path))
    reached, release = threading.Event(), threading.Event()

    def stuck(destination, run_id):  # a share that does not answer
        reached.set()
        release.wait(30)

    monkeypatch.setattr(backups_module, "_remove_temporary", stuck)
    try:
        async with started(data, setup=False) as client:
            assert await asyncio.to_thread(reached.wait, 10)  # its removal began, and does not return
            assert await ended(client, run_id, timeout=5) == "interrupted"  # its final record committed meanwhile
            assert (await client.post("/api/projects", json={"name": "Another"})).status_code == 201  # writes go on
            assert not client.state["backups_lock"].locked() and not release.is_set()
    finally:
        release.set()


async def test_an_unfinished_archive_run_cancelled_before_its_restart_did_anything_still_has_its_file_removed(
        tmp_path, monkeypatch):
    data, folder = tmp_path / "data", tmp_path / "chosen"
    folder.mkdir()
    [run_id] = await left_running(data, str(folder))
    at = folder / f".scholia-{run_id}.zip.tmp"
    at.write_bytes(b"partial")
    reached = asyncio.Event()

    async def held(self, active, *args):  # the restart, before archive runs: a Cancel ends it here
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runs_module.Harness, "_local", held)
    async with started(data, setup=False) as client:
        await asyncio.wait_for(reached.wait(), 10)
        assert (await client.post(f"/api/runs/{run_id}/cancel")).json()["status"] == "cancelled"
    monkeypatch.undo()
    removals_ended()
    async with started(data, setup=False) as client:  # the next launch, its folder there
        status = await ended(client, run_id)
    assert status == "cancelled" and not at.exists()


async def test_a_cancel_finds_the_run_ended_and_a_quit_before_the_unlink_leaves_the_file_for_good(tmp_path,
                                                                                                   monkeypatch):
    data, folder = tmp_path / "data", tmp_path / "chosen"
    folder.mkdir()
    [run_id] = await left_running(data, str(folder))
    at = folder / f".scholia-{run_id}.zip.tmp"
    at.write_bytes(b"partial")
    reached, release, closed, real = threading.Event(), threading.Event(), [], backups_module._remove_temporary

    def held(destination, run_id):  # not done when the app closes: as a quit before the unlink
        reached.set()
        release.wait(30)
        if not closed:
            real(destination, run_id)

    monkeypatch.setattr(backups_module, "_remove_temporary", held)
    try:
        async with started(data, setup=False) as client:
            assert await asyncio.to_thread(reached.wait, 10)
            cancelled = (await client.post(f"/api/runs/{run_id}/cancel")).json()
        closed.append(True)
    finally:
        release.set()
    removals_ended()
    monkeypatch.undo()
    async with started(data, setup=False) as client:
        status = await ended(client, run_id)
    # A known limit: its final record committed as its removal began, so a quit before the unlink leaves the file.
    assert (cancelled["status"], status) == ("interrupted", "interrupted") and at.exists()


async def left_with(data, inputs):
    """Record one full backup run running, its inputs as given (JSON text, or None), as a crash leaves one."""
    run_id = str(uuid.uuid4())
    async with started(data) as client:
        [general] = [p["id"] for p in (await client.get("/api/projects")).json()["projects"] if p["kind"] == "general"]
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "INSERT INTO runs (id, project_id, kind, workflow, inputs) VALUES (?, ?, 'background', 'full_backup', ?)",
            (run_id, general, inputs)))
    return run_id


async def test_a_record_holding_half_a_surrogate_pair_is_read_as_its_writer_read_it_and_its_run_ends(tmp_path,
                                                                                                     monkeypatch):
    data, calls = tmp_path / "data", []
    [run_id] = await left_running(data, "/tmp/ab\udcffcd")  # valid JSON, whose text SQLite cannot give back as UTF-8
    monkeypatch.setattr(backups_module, "_start_removal", lambda *args: calls.append(args))
    async with started(data, setup=False) as client:
        assert await ended(client, run_id) == "interrupted"  # its final record committed
    async with started(data, setup=False) as client:  # the next launch finds it ended: not restarted
        assert await rows(client, "SELECT status, (SELECT count(*) FROM run_events WHERE run_id = ? AND"
                                  " type = 'run_finished') FROM runs WHERE id = ?",
                          run_id, run_id) == [("interrupted", 1)]
    assert calls == [("/tmp/ab\N{REPLACEMENT CHARACTER}cd", run_id)]  # the folder its writer was given, once


async def test_a_record_naming_its_folder_twice_is_read_as_its_writer_read_it(tmp_path):
    data, written, other = tmp_path / "data", tmp_path / "written", tmp_path / "other"
    written.mkdir()
    other.mkdir()
    run_id = await left_with(data, f'{{"destination": "{other}", "destination": "{written}"}}')  # the last counts
    for folder in (written, other):
        (folder / f".scholia-{run_id}.zip.tmp").write_bytes(b"partial")
    async with started(data, setup=False) as client:
        assert await ended(client, run_id) == "interrupted"
    removals_ended()
    assert (list(written.iterdir()), len(list(other.iterdir()))) == ([], 1)  # where it was written, and only there


async def test_a_record_with_no_inputs_opens_nothing_and_its_run_ends_interrupted(tmp_path, monkeypatch, caplog):
    data, opened, real_open = tmp_path / "data", [], os.open
    run_id = await left_with(data, None)

    def opening(path, *args, **kwargs):
        if threading.current_thread().name == "scholia-archive-removal":
            opened.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        async with started(data, setup=False) as client:
            assert await ended(client, run_id) == "interrupted"
        removals_ended()
    assert opened == [] and "temporary file was left (ValueError)" in caplog.text  # no folder: stopped before any


async def test_an_ending_that_meets_any_other_error_lets_its_run_end_as_without_it(tmp_path, monkeypatch, caplog):
    data = tmp_path / "data"
    [run_id] = await left_running(data, str(tmp_path))

    def failing(*args):  # the one other statement it runs
        raise RuntimeError("anything")

    monkeypatch.setattr(backups_module, "_start_removal", failing)
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        async with started(data, setup=False) as client:
            assert await ended(client, run_id) == "interrupted"
    assert "temporary file was left (RuntimeError)" in caplog.text


def copied_runs(backup, at):
    """The runs the database inside a full backup file holds, id: (status, its mark), read from a copy at at."""
    at.write_bytes(read(backup, DB_NAME))
    with contextlib.closing(sqlite3.connect(at)) as conn:
        return {run_id: (status, mark) for run_id, status, mark in conn.execute(
            "SELECT id, status, json_extract(inputs, '$.restored') FROM runs")}


async def general_of(client):
    return [p["id"] for p in (await client.get("/api/projects")).json()["projects"] if p["kind"] == "general"][0]


async def test_a_full_backups_copy_marks_the_archive_runs_waiting_behind_it_and_nothing_else(tmp_path, monkeypatch):
    folder, kept = tmp_path / "chosen", tmp_path / "kept"
    finished, other, empty = (str(uuid.uuid4()) for _ in range(3))
    folder.mkdir()
    kept.mkdir()
    reached, release = held_at(monkeypatch, "_staging")  # the first full backup, holding backups_lock before its copy
    async with started(tmp_path / "data") as client:
        project, general = await new_project(client), await general_of(client)
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.executemany(
            "INSERT INTO runs (id, project_id, kind, workflow, inputs, status, finished_at)"
            " VALUES (?, ?, 'background', ?, ?, ?, ?)",
            [(finished, general, "project_export", json.dumps({"destination": str(folder)}), "interrupted",
              "2026-12-01T00:00:00.000Z"),
             (other, general, "title", "{}", "running", None),
             (empty, general, "full_backup", None, "running", None)]))
        first = asyncio.create_task(archived_run(client, "/api/backups/full", {"destination": str(kept)}))
        assert await asyncio.to_thread(reached.wait, 10)
        export = (await client.post(f"/api/projects/{project}/export", json={"destination": str(folder)})).json()
        second = (await client.post("/api/backups/full", json={"destination": str(folder)})).json()
        release.set()
        backup = await first
        for waiting in (export, second):  # their turn came after it
            assert (await run_finished(client, waiting["run_id"]))["status"] == "succeeded"
        live = dict(await rows(client, "SELECT id, json_extract(inputs, '$.restored') FROM runs"))
    copied = copied_runs(Path(backup.result["file"]), tmp_path / "copy.sqlite3")
    assert copied[export["run_id"]] == copied[second["run_id"]] == ("running", 1)  # waiting behind it: marked
    assert copied[backup.row["run_id"]] == ("succeeded", None)  # its own, ended in the copy
    assert (copied[finished], copied[other], copied[empty]) == (("interrupted", None), ("running", None),
                                                                ("running", None))  # ended; another workflow; no inputs
    assert set(live.values()) == {None}  # the live database is never marked


async def test_a_full_backup_restored_where_it_was_made_ends_its_marked_waiting_export_with_no_removal(
        tmp_path, monkeypatch, caplog):
    folder, kept, calls = tmp_path / "chosen", tmp_path / "kept", []
    folder.mkdir()
    kept.mkdir()
    monkeypatch.setattr(backups_module, "_start_removal", lambda *args: calls.append(args))
    reached, release = held_at(monkeypatch, "_staging")
    async with started(tmp_path / "data") as client:
        project = await new_project(client)
        first = asyncio.create_task(archived_run(client, "/api/backups/full", {"destination": str(kept)}))
        assert await asyncio.to_thread(reached.wait, 10)
        export = (await client.post(f"/api/projects/{project}/export",
                                    json={"destination": str(folder)})).json()["run_id"]
        release.set()
        backup = await first
        published = (await run_finished(client, export))["result"]["file"]  # it ran and published here
        with caplog.at_level(logging.WARNING, logger="backend.backups"):
            assert (await client.post("/api/backups/restore", json={"file": backup.result["file"]})).status_code == 200
            status = await ended(client, export)  # in the copy it was waiting: it comes back running, marked
            [(mark,)] = await rows(client, "SELECT json_extract(inputs, '$.restored') FROM runs WHERE id = ?", export)
    assert (status, mark, calls) == ("interrupted", 1, []) and "was left" not in caplog.text
    assert [path.name for path in folder.iterdir()] == [Path(published).name]  # what it published stays


async def test_a_full_backup_written_with_no_run_marks_its_copy_all_the_same(tmp_path):
    kept, waiting = tmp_path / "kept", str(uuid.uuid4())
    kept.mkdir()
    async with started(tmp_path / "data") as client:
        db, general = client.state["db"], await general_of(client)
        await asyncio.to_thread(db.write, lambda conn: conn.execute(
            "INSERT INTO runs (id, project_id, kind, workflow, inputs)"
            " VALUES (?, ?, 'background', 'project_export', ?)",
            (waiting, general, json.dumps({"destination": str(kept)}))))
        result = await asyncio.to_thread(backups_module._full_backup, db, kept, None, client.state["archives"])
        [(live,)] = await rows(client, "SELECT json_extract(inputs, '$.restored') FROM runs WHERE id = ?", waiting)
    assert copied_runs(Path(result["file"]), tmp_path / "copy.sqlite3")[waiting] == ("running", 1) and live is None


async def test_a_full_backup_whose_copy_cannot_be_marked_fails_and_leaves_nothing_in_the_folder(tmp_path, monkeypatch):
    import errno
    kept = tmp_path / "kept"
    kept.mkdir()

    def unmarkable(path):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(backups_module, "_marked_in_copy", unmarkable)
    async with started(tmp_path / "data") as client:
        run = await archived_run(client, "/api/backups/full", {"destination": str(kept)})
    assert (run.status, run.code) == ("failed", "write_failed") and list(kept.iterdir()) == []


async def test_full_backup_files_are_the_one_copy_of_the_database_the_app_sends_out():
    """Every call of a method named snapshot in the backend, by module and enclosing function: Database.snapshot has one
    caller, _write_full_backup, which marks the copy (_marked_in_copy). A second caller fails this until it marks its
    copies too, or is shown to keep them inside the data folder. It does not see a copy made another way: VACUUM INTO,
    Database._copy (the automatic backups, which stay in backups/), a file copy of the database, or a daily generation
    sent out as it is."""
    import ast
    root, found = Path(backups_module.__file__).resolve().parents[1], []
    for path in sorted((root / "backend").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [f for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "snapshot":
                inside = [f for f in functions if f.lineno <= node.lineno <= f.end_lineno]
                found.append((path.relative_to(root).as_posix(),
                              min(inside, key=lambda f: f.end_lineno - f.lineno).name if inside else None))
    assert found == [("backend/backups.py", "_write_full_backup")]


async def test_a_marked_run_whose_inputs_do_not_decode_ends_saying_nothing_of_a_file(tmp_path, monkeypatch, caplog):
    marked, unmarked, calls = str(uuid.uuid4()), str(uuid.uuid4()), []
    monkeypatch.setattr(backups_module, "_start_removal", lambda *args: calls.append(args))
    async with started(tmp_path / "data") as client:
        db, general = client.state["db"], await general_of(client)
        ending = client.state["harness"].endings["full_backup"]
        await asyncio.to_thread(db.write, lambda conn: conn.executemany(  # valid JSON, its text not UTF-8
            "INSERT INTO runs (id, project_id, kind, workflow, inputs)"
            " VALUES (?, ?, 'background', 'full_backup', CAST(? AS TEXT))",
            [(marked, general, b'{"restored": 1, "destination": "/tmp/ab\xffcd"}'),
             (unmarked, general, b'{"destination": "/tmp/ab\xffcd"}')]))
        with caplog.at_level(logging.WARNING, logger="backend.backups"):
            for run_id in (marked, unmarked):  # each one's ending, as a restarted run's final transaction runs it
                await asyncio.to_thread(db.write, lambda conn, run_id=run_id: ending(
                    conn, runs_module.ActiveRun(run_id, "background", None), general))
    assert calls == [] and caplog.text.count("temporary file was left (OperationalError)") == 1  # the unmarked one


async def test_an_archive_written_in_this_launch_starts_no_removal_however_it_ends(tmp_path, monkeypatch):
    folder, calls = tmp_path / "chosen", []
    folder.mkdir()
    monkeypatch.setattr(backups_module, "_start_removal", lambda *args: calls.append(args))
    async with started(tmp_path / "data") as client:
        project = await new_project(client)
        export = f"/api/projects/{project}/export"
        succeeded = await archived_run(client, export, {"destination": str(folder)})
        reached, go = held_at(monkeypatch, "_free_name")
        run_id = (await client.post(export, json={"destination": str(folder)})).json()["run_id"]
        assert await asyncio.to_thread(reached.wait, 10)
        cancelling = asyncio.create_task(client.post(f"/api/runs/{run_id}/cancel"))
        await asyncio.sleep(0.1)
        go.set()
        await cancelling
        cancelled = await ended(client, run_id)
        folder.chmod(0o500)
        try:
            failed = await archived_run(client, export, {"destination": str(folder)})
        finally:
            folder.chmod(0o700)
    assert (succeeded.status, cancelled, failed.status) == ("succeeded", "cancelled", "failed")
    assert calls == [] and [path.name for path in folder.iterdir()] == [Path(succeeded.result["file"]).name]


async def test_a_restored_copy_never_removes_the_file_a_live_writer_elsewhere_is_writing(tmp_path, monkeypatch):
    first, second, shared, kept = (tmp_path / name for name in ("first", "second", "shared", "kept"))
    shared.mkdir()
    kept.mkdir()
    entered, go, released, real = threading.Event(), threading.Event(), [], backups_module._write_zip

    def writing(destination, prefix, *args, progress=None, **kwargs):
        def progressed(done, total):
            if prefix.startswith("scholia-project") and done == 0:  # the export's file made, nothing in it yet
                entered.set()
                released.append(go.wait(60))
            progress(done, total)
        return real(destination, prefix, *args, progress=progressed, **kwargs)

    monkeypatch.setattr(backups_module, "_write_zip", writing)
    reached, release = held_at(monkeypatch, "_staging")  # a full backup holding backups_lock, before its copy
    try:
        async with started(first) as one:
            project = await new_project(one)
            backup = asyncio.create_task(archived_run(one, "/api/backups/full", {"destination": str(kept)}))
            assert await asyncio.to_thread(reached.wait, 10)
            export = (await one.post(f"/api/projects/{project}/export",
                                     json={"destination": str(shared)})).json()["run_id"]  # recorded, waiting
            release.set()
            copy = await backup  # its copy holds the export running
            assert copy.status == "succeeded" and await asyncio.to_thread(entered.wait, 10)  # the export now writes
            async with started(second) as two:  # another installation, reaching the same shared folder
                restored = await two.post("/api/backups/restore", json={"file": copy.result["file"]})
                assert restored.status_code == 200, restored.text
                assert await ended(two, export) == "interrupted"  # brought in running, ended by the restore's kick
            removals_ended()  # B's ending has run, and any removal it started has ended
            assert (shared / f".scholia-{export}.zip.tmp").exists() and not go.is_set()  # A still writing it
            go.set()
            run = await run_finished(one, export)
        assert released == [True] and run["status"] == "succeeded", run  # its hold ended by the release
        with zipfile.ZipFile(run["result"]["file"]) as archive:
            assert archive.testzip() is None
        assert [path.name for path in shared.iterdir()] == [Path(run["result"]["file"]).name]
    finally:
        release.set()
        go.set()


async def test_an_archive_whose_failure_left_its_temporary_file_keeps_it_after_a_launch(tmp_path, monkeypatch):
    data, folder, real = tmp_path / "data", tmp_path / "chosen", backups_module._write_zip
    folder.mkdir()

    def writing(*args, progress=None, **kwargs):
        def progressed(done, total):
            if done == total - 1:  # from here the folder refuses its name and the removal of its temporary file
                folder.chmod(0o500)
            progress(done, total)
        return real(*args, progress=progressed, **kwargs)

    monkeypatch.setattr(backups_module, "_write_zip", writing)
    try:
        async with started(data) as client:
            run = await archived_run(client, "/api/backups/full", {"destination": str(folder)})
        assert (run.status, run.code) == ("failed", "destination_not_writable")
        async with started(data, setup=False):
            pass
        # A known limit: the run ended failed, so no launch restarts it to remove the file.
        assert [path.name for path in folder.iterdir()] == [f".scholia-{run.row['run_id']}.zip.tmp"]
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("hard_links", [True, False])
async def test_a_file_that_appears_at_a_backups_name_meanwhile_is_never_replaced(tmp_path, monkeypatch, hard_links):
    import errno
    destination, audited, theirs = tmp_path / "Backups", [], b"the researcher's own file"
    destination.mkdir()
    if not hard_links:  # such as an exFAT drive
        def no_links(source, target, **kwargs):
            raise OSError(errno.ENOTSUP, "Operation not supported")
        monkeypatch.setattr(backups_module.os, "link", no_links)

    def stop():  # while it is written, a file appears at the name it was to take
        if not (audited[0]).exists():
            audited[0].write_bytes(theirs)
        return False

    source = tmp_path / "a.txt"
    source.write_bytes(b"x")
    path = await asyncio.to_thread(backups_module._write_zip, destination, "scholia-backup", [("a.txt", source)],
                                   None, stop=stop, audit=audited.append)
    assert audited[0].read_bytes() == theirs and path != audited[0]
    assert audited == [audited[0], path]  # the name it took instead is recorded too
    with zipfile.ZipFile(path) as archive:
        assert archive.read("a.txt") == b"x" and mode(path) == 0o600
    assert sorted(p.name for p in destination.iterdir()) == sorted([audited[0].name, path.name])  # no temporary left


@pytest.mark.parametrize("language", ["en", "zh-CN"])
async def test_an_exported_answer_cut_at_its_output_limit_says_so(language):
    # Harold, 2026-10-20: an answer cut at its output limit is marked cut; the export keeps the mark.
    from backend import i18n
    conversation = {"title": "t", "turns": [{"author": "researcher", "started_at": "2026-10-20T00:00:00Z",
                                             "message": {"text": "q"}, "answer": {"text": "Half an ans", "cut": True},
                                             "status": "succeeded"}]}
    written = backups_module._conversation_markdown(conversation, language).decode()
    assert f"*{i18n.render('export.cut', language)}*" in written


# Failing closed (Harold, 2026-10-15, as simplified): one failed close holds file replacement off for the rest of the
# process (PR 29 findings 47 and 49)


async def test_a_restore_whose_running_database_fails_to_close_puts_nothing_in_place(tmp_path, monkeypatch):
    """The running database's close fails as a restore is about to put the backup in place: nothing is moved, the
    restore says to restart the app, and the app is limited; a second restore is refused the same way."""
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        project = await new_project(client)
        db = client.state["db"]

        def failing():
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(db, "_close_writer", failing)
        real_put, put = backups_module._put_in_place, []

        def put_in_place(*args):
            put.append(args)
            return real_put(*args)
        monkeypatch.setattr(backups_module, "_put_in_place", put_in_place)
        for _ in range(2):
            response = await client.post("/api/backups/restore", json={"generation": backup})
            assert (response.status_code, response.json()["code"]) == (409, "restart_required")
        assert put == [] and (data / "projects" / project / "config.toml").is_file()
        assert not (data / "backups" / backups_module.JOURNAL).exists()
        assert (await client.get("/api/projects")).json()["code"] == "restart_required"  # limited: restart
        assert (await client.get("/api/health")).json()["limited"] == "restart_required"  # the window's restart screen


async def test_a_failed_restore_whose_restored_database_fails_to_close_puts_nothing_back_nor_in_place(tmp_path,
                                                                                                        monkeypatch):
    """Findings 47 and 49: the restored database cannot start, and its close fails. The previous files are not put
    back over it (the journal stays, for the next launch to finish), and a second Restore, though the failed
    database was forgotten (_stop, _forget), is refused before anything moves: the app says to restart."""
    from backend.runs import Harness
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        await new_project(client)
        original = client.state["db"]
        real_recover, recovered = Harness.recover, []

        async def failing_once(self, kick=True):
            recovered.append(self)
            if len(recovered) == 1:
                raise RuntimeError("recovery failed")
            await real_recover(self, kick)
        real_close_writer = Database._close_writer

        def close_writer(self):
            if self is not original:  # the restored database's
                raise sqlite3.OperationalError("disk I/O error")
            return real_close_writer(self)
        moved = []
        real_back, real_put = backups_module._back, backups_module._put_in_place
        monkeypatch.setattr(Harness, "recover", failing_once)
        monkeypatch.setattr(Database, "_close_writer", close_writer)
        monkeypatch.setattr(backups_module, "_back", lambda *args, **kwargs: moved.append("back") or real_back(*args, **kwargs))
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (500, "restore_interrupted")
        assert moved == [] and (data / "backups" / backups_module.JOURNAL).exists()
        # recheck 5, finding 5: the failed close outranks the interrupted restore, so the window says to restart
        assert (await client.get("/api/health")).json()["limited"] == "restart_required"
        monkeypatch.setattr(backups_module, "_put_in_place", lambda *args: moved.append("put") or real_put(*args))
        again = await client.post("/api/backups/restore", json={"generation": backup})
        assert (again.status_code, again.json()["code"]) == (409, "restart_required") and moved == []



async def test_after_a_failed_close_a_restore_is_refused_before_it_stops_anything_and_no_swap_can_run(tmp_path):
    """Review 6, P3-5: once a close in this process failed, a restore is refused at once (nothing stopped, the app
    runs on), and the swap functions themselves refuse before anything moves, whichever caller reaches them."""
    from backend.db import database
    data = tmp_path / "data"
    async with started(data) as client:
        backup = (await client.post("/api/backups")).json()["id"]
        project = await new_project(client)
        database._close_failed.set()  # as a close that failed earlier in this process leaves it
        response = await client.post("/api/backups/restore", json={"generation": backup})
        assert (response.status_code, response.json()["code"]) == (409, "restart_required")
        assert not client.state["harness"].registry.closed  # nothing was stopped
        assert (await client.get("/api/health")).json()["limited"] == "restart_required"  # the window: open it again
        staged = data / "backups" / ".staged-test"
        staged.mkdir(parents=True)
        with pytest.raises(backups_module.ReplacementRefused):
            backups_module._put_in_place(data, staged, data / "backups" / ".aside-test", "id")
        with pytest.raises(backups_module.ReplacementRefused):
            backups_module._back_from_journal(data)
        assert not (data / "backups" / ".aside-test").exists() and not (data / "backups" / backups_module.JOURNAL).exists()


async def test_a_project_export_holds_its_memory_unless_left_out_and_never_personal_records(tmp_path):
    # S1-21a (ticket 31: "Exports include memory unless the researcher leaves it out"; checklist V4)
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    async with started(data) as client:
        project = await new_project(client)
        own = (await client.post("/api/memory", json={"project_id": project, "type": "decision",
                                                       "content": "We use interviews"})).json()
        await client.post("/api/memory", json={"project_id": project, "type": "preference", "scope": "personal",
                                               "content": "I prefer tables"})
        kept = await archived_run(client, f"/api/projects/{project}/export", {"destination": str(destination)})
        left = await archived_run(client, f"/api/projects/{project}/export", {"destination": str(destination),
                                                                             "memory": False})
        assert kept.status == left.status == "succeeded"
    with_memory = destination / kept.result["file"].rsplit("/", 1)[1]
    [record] = json.loads(read(with_memory, "memory.json"))
    assert (record["id"], record["content"], record["status"]) == (own["id"], "We use interviews", "confirmed")
    assert record["sources"] == [{"kind": "researcher", "id": "views"}]
    assert not any(b"I prefer tables" in read(with_memory, name) for name in names(with_memory))
    without = destination / left.result["file"].rsplit("/", 1)[1]
    assert "memory.json" not in names(without) and left.result["memory"] == 0


async def test_a_message_stored_with_half_a_surrogate_pair_exports_with_the_replacement_character(tmp_path):
    # PR 63's Fable recheck (a note outside the PR): a record a build before PR 57 stored with half a pair (the M2
    # audit's note A: a message's JSON holding the escape \ud83d) failed its project's export whole
    destination = tmp_path / "chosen"
    destination.mkdir()
    async with started(tmp_path / "data") as client:
        project = await new_project(client)
        conversation = (await client.post("/api/conversations", json={"project_id": project})).json()["id"]
        await send(client, conversation, "How large a sample do I need?")
        await asyncio.to_thread(client.state["db"].write, lambda conn: conn.execute(
            "UPDATE turns SET user_message = replace(user_message, 'How large', '\\ud83d How large')"))
        exported, markdown = await exported_conversation(client, project, conversation, destination)
    assert "� How large" in json.dumps(exported["turns"][0]["message"], ensure_ascii=False)
    assert "� How large a sample do I need?" in markdown
