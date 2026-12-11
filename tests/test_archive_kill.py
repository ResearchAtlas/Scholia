"""A full backup or project export killed while its archive is written, then a launch (backend/backups.py _write_zip,
_remove_temporary).

A child process runs the app on a data folder, starts an archive to a chosen folder and kills itself with SIGKILL at a
point inside the archive's write: before its first entry, with every entry but the last written, once the archive has
its name and before its temporary name is removed, or, on a volume without hard links, between taking the name and the
rename. The kill comes from the archive's own call, so it lands there and nowhere else. The test then starts the app on
the same data folder and checks what a researcher finds: the run interrupted, no archive under a name it never
finished, nothing else of that run's in the folder, and every file it did not write there as it was. The known limits
(a folder not there at that launch, a run whose record is gone, a file left by a build before the fix) are pinned too.
"""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import uuid
import zipfile
from pathlib import Path

import pytest

import backend.backups as backups_module
from backend.db import DB_NAME
from network_guard import allow_subprocess
from scholia_app import run_finished, started

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parents[1]

CHILD = r"""
import asyncio, errno, os, signal, sys, threading, time
import httpx
from backend import backups
from backend.app import create_app
from backend.db import deletion, new_id

data, destination, scenario = sys.argv[1:4]
ORIGIN = "http://127.0.0.1:8765"
PAPER = "".join(f"Participant {i} described the night shift on ward {i % 13}.\n" for i in range(4000)).encode()
held = {}


def crash(*args, **kwargs):
    os.kill(os.getpid(), signal.SIGKILL)
    while True:  # the signal is delivered asynchronously; never return to the next statement
        time.sleep(1)


class Keyring:
    def get_password(self, service, name):
        return None

    def set_password(self, service, name, value):
        pass

    def delete_password(self, service, name):
        pass


write_zip, publish, remove, start, link, rename = (backups._write_zip, backups._publish, backups._remove_temporary,
                                                   backups._start_removal, os.link, os.rename)
removal_done, entered = threading.Event(), threading.Event()


def writing(*args, progress=None, **kwargs):
    def progressed(done, total):
        if scenario == "export_first" and done == 0:  # its file made, nothing written to it yet
            crash()
        if scenario.endswith(("writing", "deleted")) and done == total - 1:  # every entry but the last is written
            if scenario.endswith("deleted"):  # its project deleted meanwhile, its runs with it
                held["db"].write(lambda conn: deletion._delete(conn, "project", held["project"], False))
            crash()
        progress(done, total)
    return write_zip(*args, progress=progressed, **kwargs)


def published(tmp, final):  # named, its temporary name not yet removed
    publish(tmp, final)
    crash()


def no_link(source, target, **kwargs):  # a volume without hard links (exFAT, some shares)
    if str(source).endswith(".zip.tmp"):
        raise OSError(errno.ENOTSUP, "Operation not supported")
    return link(source, target, **kwargs)


def renaming(source, target, **kwargs):  # its name taken, empty, and the file not yet renamed onto it
    if str(source).endswith(".zip.tmp"):
        crash()
    return rename(source, target, **kwargs)


def removing(*args):
    remove(*args)
    removal_done.set()


def started_then_crash(*args):  # at the launch after, inside the run's final transaction: the file removed, uncommitted
    start(*args)
    removal_done.wait(10)
    crash()


def stuck(*args):  # a folder that never answers (a share gone)
    entered.set()
    threading.Event().wait()


replace = os.replace


def swapping(source, target, *args, **kwargs):  # tests/test_restore_kill.py's point: the restored database in place,
    if str(target).endswith("/projects") and "/.staging/" in str(target):  # the live projects folder about to go aside
        crash()
    return replace(source, target, *args, **kwargs)


backups._write_zip = writing
if scenario == "export_published":
    backups._publish = published
if scenario == "export_unlinked":
    os.link, os.rename = no_link, renaming
if scenario == "restart_removed":
    backups._remove_temporary, backups._start_removal = removing, started_then_crash
if scenario == "restart_blocked":
    backups._remove_temporary = stuck
if scenario == "restore_killed":  # destination: a full backup file to restore
    os.replace = swapping

app = create_app(data, origin=ORIGIN, keyring_backend=Keyring(),
                 transport=httpx.MockTransport(lambda request: httpx.Response(404)))  # it calls no model


async def main():
    inner = app.app
    async with inner.router.lifespan_context(inner):
        state = inner.state.scholia
        if scenario.startswith("restart"):  # a launch after the kill, which restarts the archive's run
            for _ in range(500):
                if not await asyncio.to_thread(state["db"].read, lambda conn: conn.execute(
                        "SELECT 1 FROM runs WHERE status = 'running'").fetchone()):
                    if scenario == "restart_blocked" and not entered.wait(5):
                        sys.exit(5)  # its stand-in removal never began
                    return  # it ended; the app closes, and the process must end with it
                await asyncio.sleep(0.02)
            sys.exit(4)  # it never ended
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                     headers={"X-Scholia-Client": "local"}) as client:
            if scenario == "restore_killed":
                await client.post("/api/backups/restore", json={"file": destination})
                return  # not killed
            project =(await client.post("/api/projects", json={"name": "Night shift interviews"})).json()["id"]
            await client.post("/api/conversations", json={"project_id": project, "title": "Participant 7's account"})
            sha256 = await asyncio.to_thread(state["content"].put, PAPER, "text/markdown")  # a paper, stored unread

            def paper(conn):
                material = new_id()
                conn.execute("INSERT INTO materials (id, project_id, title, source) VALUES (?, ?, 'Ward notes', 'upload')",
                             (material, project))
                conn.execute("INSERT INTO material_versions (id, material_id, seq, file_sha256, is_current)"
                             " VALUES (?, ?, 0, ?, 1)", (new_id(), material, sha256))

            await asyncio.to_thread(state["db"].write, paper)
            held.update(db=state["db"], project=project)
            if scenario.startswith("export"):  # without a passphrase
                started = await client.post(f"/api/projects/{project}/export", json={"destination": destination})
            else:  # a full backup, with a passphrase unless plain
                passphrase = {} if scenario.startswith("plain") else {"passphrase": "a test passphrase"}
                started = await client.post("/api/backups/full", json={"destination": destination, **passphrase})
            assert started.status_code == 202, started.text
            await asyncio.sleep(10)  # the archive reaches its kill point meanwhile


asyncio.run(main())
sys.exit(0 if scenario == "restart_blocked" else 3)  # 3: not killed, the kill point was never reached
"""

# Files the archive did not write, put in the chosen folder before it starts: a person's, another program's, another
# run's temporary file, one a build before this fix left (a random name nothing records), and earlier finished archives.
BYSTANDERS = {"notes.txt": b"a person's notes", ".other.tmp": b"another program's temporary file",
              f".scholia-{uuid.uuid4()}.zip.tmp": b"another run's unfinished archive",
              ".scholia-backup-20261201T000000Z.zip.0a1b2c3d.tmp": b"a leftover from before the fix",
              "scholia-backup-20261130T120000Z.zip": b"an earlier full backup",
              "scholia-project-0a1b2c3d-20261130T120000Z.zip": b"an earlier export"}


def run_child(data, destination, scenario, code=-signal.SIGKILL):
    with allow_subprocess(sys.executable):  # the child opens no socket: it calls no model
        child = subprocess.run([sys.executable, "-c", CHILD, str(data), str(destination), scenario], cwd=ROOT,
                               capture_output=True, timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert child.returncode == code, child.stderr.decode()[-3000:]


def killed(tmp_path, scenario):
    """A data folder and a chosen folder holding the bystanders, once scenario's child was killed there."""
    data, destination = tmp_path / "data", tmp_path / "chosen"
    destination.mkdir()
    for name, content in BYSTANDERS.items():
        (destination / name).write_bytes(content)
    run_child(data, destination, scenario)
    return data, destination


def found(destination):
    """What the chosen folder holds besides the bystanders, name: size; and that every bystander is as it was."""
    assert {name: (destination / name).read_bytes() for name in BYSTANDERS} == BYSTANDERS
    return {path.name: path.stat().st_size for path in destination.iterdir() if path.name not in BYSTANDERS}


REMOVAL = "scholia-archive-removal"  # the name of the thread backups._start_removal starts


def removals_ended():
    """Wait for the removals a run's ending started (backups._start_removal), which it does not wait for itself: each
    must end within 10 s. It finds them by their thread's name (REMOVAL), which the next test pins to the product."""
    for thread in threading.enumerate():
        if thread.name == REMOVAL:
            thread.join(10)
            assert not thread.is_alive()


async def test_a_removal_runs_in_the_thread_the_wait_for_removals_looks_for(monkeypatch):
    """A removal the product starts runs in a thread named REMOVAL, so a rename fails here instead of leaving
    removals_ended with nothing to wait for."""
    going = threading.Event()
    monkeypatch.setattr(backups_module, "_remove_temporary", lambda *args: going.wait(10))
    backups_module._start_removal("/nowhere", str(uuid.uuid4()))
    try:
        assert REMOVAL in [thread.name for thread in threading.enumerate()]
    finally:
        going.set()
        removals_ended()


def stored(data, run_id):
    """The archive run's status as its record holds it, read from the data folder with the app closed."""
    with contextlib.closing(sqlite3.connect(f"{(data / DB_NAME).as_uri()}?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()[0]


async def launched(data):
    """Start the app on data again, wait for the archive's run, if its record is still there, to end, and for the
    removal its end started; return its id and stored status (None, None without one) and the file names its audit
    recorded."""
    async with started(data, setup=False) as client:
        def read(conn):
            runs = conn.execute("SELECT id FROM runs WHERE workflow IN ('full_backup', 'project_export')").fetchall()
            files = conn.execute("SELECT data FROM audit_log WHERE event IN ('full_backup', 'project_export')"
                                 " ORDER BY seq").fetchall()
            return runs, [Path(json.loads(data)["file"]) for (data,) in files]

        runs, files = await asyncio.to_thread(client.state["db"].read, read)
        if not runs:
            return None, None, files
        [(run_id,)] = runs
        await run_finished(client, run_id)
        [(status,)] = await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT status FROM runs WHERE id = ?", (run_id,)).fetchall())
    removals_ended()
    return run_id, status, files


# export_first: an export without a passphrase, killed before its first entry (an empty file); export_writing: the same,
# killed with every entry but the last written; backup_writing and plain_backup_writing: a full backup with and without
# a passphrase, killed there too; export_published: an export killed once named, its temporary name still there;
# export_unlinked: an export on a volume without hard links, killed with its name taken empty and the file not renamed.
SCENARIOS = ["export_first", "export_writing", "backup_writing", "plain_backup_writing", "export_published",
             "export_unlinked"]


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_a_killed_archive_reads_interrupted_and_leaves_only_what_it_finished(tmp_path, scenario):
    data, destination = killed(tmp_path, scenario)
    left = found(destination)
    run_id, status, [final] = await launched(data)
    temporary = f".scholia-{run_id}.zip.tmp"
    assert left[temporary] == 0 if scenario == "export_first" else left[temporary] > 0  # the kill left it
    assert final.parent == destination and status == "interrupted"
    after = found(destination)
    if scenario == "export_published":  # named only once complete: a whole archive stays
        assert after == {final.name: left[final.name]}
        with zipfile.ZipFile(final) as archive:
            assert archive.testzip() is None and "project.json" in archive.namelist()
    elif scenario == "export_unlinked":  # the empty file that took the name stays (a known limit); the archive goes
        assert after == {final.name: 0}
    else:
        assert after == {}, f"left in the chosen folder after the launch (name: bytes): {after}"


async def test_a_kill_after_the_removal_and_before_the_runs_final_record_leaves_it_to_the_next_launch(tmp_path):
    data, destination = killed(tmp_path, "export_writing")
    [temporary] = found(destination)
    run_child(data, destination, "restart_removed")  # killed inside its run's final transaction, the file removed
    assert found(destination) == {} and stored(data, temporary[len(".scholia-"):-len(".zip.tmp")]) == "running"
    _, status, _ = await launched(data)
    assert status == "interrupted" and found(destination) == {}


async def test_a_restore_of_the_backup_the_launch_took_ends_the_run_again_and_tries_its_removal_again(tmp_path,
                                                                                                      monkeypatch,
                                                                                                      caplog):
    data, destination = killed(tmp_path, "export_writing")
    caplog.set_level(logging.WARNING, logger="backend.backups")
    shutil.rmtree(data / "backups" / "daily")  # the launch's backup is then due: it holds the run as the kill left it
    calls, start_removal = [], backups_module._start_removal

    def starting(destination, run_id):
        calls.append(run_id)
        start_removal(destination, run_id)

    monkeypatch.setattr(backups_module, "_start_removal", starting)
    async with started(data, setup=False) as client:
        [(run_id,)] = await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT id FROM runs WHERE workflow = 'project_export'").fetchall())
        await run_finished(client, run_id)
        removals_ended()
        [backup] = [b["id"] for b in (await client.get("/api/backups")).json()["backups"] if b["kind"] == "daily"]
        restored = await client.post("/api/backups/restore", json={"generation": backup})
        assert restored.status_code == 200, restored.text
        await run_finished(client, run_id)
        [(status, mark)] = await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT status, json_extract(inputs, '$.restored') FROM runs WHERE id = ?", (run_id,)).fetchall())
    # An automatic backup never leaves the data folder, so its runs are this installation's, unmarked: restarted once
    # more by the restored record, the removal is tried again (no writer can be alive: a restore waits for every task)
    assert (status, mark) == ("interrupted", None)
    assert calls == [run_id, run_id] and found(destination) == {}  # nothing else went
    assert "was left" not in caplog.text  # the second time, nothing there: nothing to say


async def test_a_removal_that_never_returns_holds_neither_the_run_nor_the_process(tmp_path):
    data, destination = killed(tmp_path, "export_writing")
    run_child(data, destination, "restart_blocked", code=0)  # its stand-in entered and stuck; the run and process ended
    run_id, status, _ = await launched(data)
    # A known limit: its run ended before its removal could, and a quit then leaves the file for good.
    assert status == "interrupted" and list(found(destination)) == [f".scholia-{run_id}.zip.tmp"]


async def test_a_restore_finished_at_the_launch_after_a_kill_never_removes_a_live_writers_file(tmp_path, monkeypatch):
    from test_backups import archived_run, held_at, new_project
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
    reached, release = held_at(monkeypatch, "_staging")  # A's full backup, holding backups_lock before its copy
    async with started(second) as two:  # installation B, with a project of its own: a live projects folder
        await new_project(two, "B's own")
    try:
        async with started(first) as one:  # installation A
            project = await new_project(one)
            backup = asyncio.create_task(archived_run(one, "/api/backups/full", {"destination": str(kept)}))
            assert await asyncio.to_thread(reached.wait, 10)
            export = (await one.post(f"/api/projects/{project}/export",
                                     json={"destination": str(shared)})).json()["run_id"]  # recorded, waiting
            release.set()
            copy = await backup  # its copy holds the export running
            assert copy.status == "succeeded" and await asyncio.to_thread(entered.wait, 10)  # the export writes now
            # B restores that copy and is killed with the restored database in place, before anything marked it
            await asyncio.to_thread(run_child, second, copy.result["file"], "restore_killed")
            assert (second / "backups" / backups_module.JOURNAL).exists()
            async with started(second, setup=False) as two:  # B's next launch finishes the restore forward
                await run_finished(two, export)
                [(status, mark)] = await asyncio.to_thread(two.state["db"].read, lambda conn: conn.execute(
                    "SELECT status, json_extract(inputs, '$.restored') FROM runs WHERE id = ?", (export,)).fetchall())
            removals_ended()
            assert (status, mark) == ("interrupted", 1)
            assert (shared / f".scholia-{export}.zip.tmp").exists() and not go.is_set()  # A still writing it
            go.set()
            run = await run_finished(one, export)
        assert released == [True] and run["status"] == "succeeded", run  # its hold ended by the release, not a timeout
        with zipfile.ZipFile(run["result"]["file"]) as archive:
            assert archive.testzip() is None
        assert [path.name for path in shared.iterdir()] == [Path(run["result"]["file"]).name]
    finally:
        release.set()
        go.set()


async def test_a_restore_whose_journal_is_lost_and_whose_retry_fails_never_removes_a_live_writers_file(tmp_path,
                                                                                                       monkeypatch):
    from test_backups import archived_run, held_at, new_project
    first, second, shared, kept = (tmp_path / name for name in ("first", "second", "shared", "kept"))
    shared.mkdir()
    kept.mkdir()
    entered, go, released, real = threading.Event(), threading.Event(), [], backups_module._write_zip
    async with started(tmp_path / "third") as three:  # another installation's full backup, for B's second restore
        await new_project(three, "C's own")
        other = (await archived_run(three, "/api/backups/full", {"destination": str(kept)})).result["file"]

    def writing(destination, prefix, *args, progress=None, **kwargs):
        def progressed(done, total):
            if prefix.startswith("scholia-project") and done == 0:  # the export's file made, nothing in it yet
                entered.set()
                released.append(go.wait(60))
            progress(done, total)
        return real(destination, prefix, *args, progress=progressed, **kwargs)

    failed = []

    def failing(*args):  # the second restore fails once its journal is written
        failed.append(True)
        raise OSError("I/O error")

    monkeypatch.setattr(backups_module, "_write_zip", writing)
    reached, release = held_at(monkeypatch, "_staging")
    async with started(second) as two:
        await new_project(two, "B's own")
    try:
        async with started(first) as one:  # installation A: an export waits behind a full backup, then writes
            project = await new_project(one)
            backup = asyncio.create_task(archived_run(one, "/api/backups/full", {"destination": str(kept)}))
            assert await asyncio.to_thread(reached.wait, 10)
            export = (await one.post(f"/api/projects/{project}/export",
                                     json={"destination": str(shared)})).json()["run_id"]
            release.set()
            copy = await backup
            assert copy.status == "succeeded" and await asyncio.to_thread(entered.wait, 10)
            # B restores that copy and is killed with it in place; its journal then cannot be read
            await asyncio.to_thread(run_child, second, copy.result["file"], "restore_killed")

            def in_place():  # the export's record in B's database, read with no app open
                with contextlib.closing(sqlite3.connect(f"{(second / DB_NAME).as_uri()}?mode=ro", uri=True)) as conn:
                    return conn.execute("SELECT status, json_extract(inputs, '$.restored') FROM runs WHERE id = ?",
                                        (export,)).fetchone()
            assert in_place() == ("running", 1)  # marked in the copy it came in, before B ran
            journal, temporary = second / "backups" / backups_module.JOURNAL, shared / f".scholia-{export}.zip.tmp"
            journal.write_text("{ not json")
            with pytest.MonkeyPatch.context() as patch:  # B's launch is limited; a second restore from there fails
                async with started(second, setup=False) as two:
                    before = (await two.get("/api/health")).json()["database_damaged"]
                    patch.setattr(backups_module, "_commit_journal", failing)
                    retried = await two.post("/api/backups/restore", json={"file": other})
                    assert (retried.status_code, retried.json()["code"]) == (500, "restore_failed")
                    assert failed == [True]  # refused at its commit, not by anything before it
            removals_ended()
            assert temporary.exists() and not go.is_set()  # C's restored app started and was stopped: nothing removed
            assert journal.exists() and backups_module._read_journal(second) == {}  # still no whole journal: limited
            assert in_place() == ("running", 1)  # the database put back is the copy, its mark kept
            async with started(second, setup=False) as two:  # the next launch is as limited as before: it starts no run
                assert (await two.get("/api/health")).json()["database_damaged"] == before
                assert (await two.get("/api/projects")).json()["code"] == "restore_interrupted"
                removals_ended()
                assert temporary.exists() and not go.is_set()
                third = await two.post("/api/backups/restore", json={"file": copy.result["file"]})  # the way out
                assert third.status_code == 200, third.text
                await run_finished(two, export)  # B runs on the copy: the export it holds ends there
                [(status, mark)] = await asyncio.to_thread(two.state["db"].read, lambda conn: conn.execute(
                    "SELECT status, json_extract(inputs, '$.restored') FROM runs WHERE id = ?", (export,)).fetchall())
            removals_ended()
            assert (status, mark) == ("interrupted", 1)
            assert temporary.exists() and not go.is_set()  # A still writing it
            async with started(second, setup=False) as two:  # and a launch of B on the copy removes nothing either
                assert (await run_finished(two, export))["status"] == "interrupted"
            removals_ended()
            assert temporary.exists() and not go.is_set()
            go.set()
            run = await run_finished(one, export)
        assert released == [True] and run["status"] == "succeeded", run
        assert [path.name for path in shared.iterdir()] == [Path(run["result"]["file"]).name]
    finally:
        release.set()
        go.set()


# Known limits, as they are: what one launch cannot reach stays.


async def test_a_data_folder_copied_by_other_means_while_an_export_writes_removes_its_file_where_launched(
        tmp_path, monkeypatch):
    from test_backups import new_project
    first, copied, shared = tmp_path / "first", tmp_path / "copied", tmp_path / "shared"
    shared.mkdir()
    entered, go, real = threading.Event(), threading.Event(), backups_module._write_zip

    def writing(destination, prefix, *args, progress=None, **kwargs):
        def progressed(done, total):
            if done == 0:
                entered.set()
                go.wait(60)
            progress(done, total)
        return real(destination, prefix, *args, progress=progressed, **kwargs)

    monkeypatch.setattr(backups_module, "_write_zip", writing)
    try:
        async with started(first) as one:
            project = await new_project(one)
            export = (await one.post(f"/api/projects/{project}/export",
                                     json={"destination": str(shared)})).json()["run_id"]
            assert await asyncio.to_thread(entered.wait, 10)
            shutil.copytree(first, copied)  # as a Time Machine restore or a clone would, while it writes
            async with started(copied, setup=False) as elsewhere:
                await run_finished(elsewhere, export)
            removals_ended()
            # The limit: the mark travels only in full backup files, so the copy takes the run for its own
            assert not (shared / f".scholia-{export}.zip.tmp").exists()
            go.set()
            assert (await run_finished(one, export))["status"] == "failed"
    finally:
        go.set()


async def test_a_folder_not_there_at_the_launch_keeps_the_file_after_later_launches(tmp_path, caplog):
    data, destination = killed(tmp_path, "export_writing")
    left = found(destination)
    away = destination.rename(tmp_path / "unplugged")
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        _, status, _ = await launched(data)
    assert status == "interrupted"
    assert "temporary file was left (FileNotFoundError)" in caplog.text
    assert str(tmp_path) not in caplog.text and ".scholia-" not in caplog.text  # no path, no name
    away.rename(destination)
    await launched(data)
    assert found(destination) == left  # no later launch tries again


async def test_an_export_whose_project_was_deleted_as_it_was_killed_keeps_the_file(tmp_path):
    data, destination = killed(tmp_path, "export_deleted")
    left = found(destination)
    run_id, _, _ = await launched(data)
    assert run_id is None and len(left) == 1 and found(destination) == left  # the run's record went with its project
