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
import json
import logging
import shutil
import signal
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

import pytest

import backend.backups as backups_module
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


write_zip, publish, remove, link, rename = (backups._write_zip, backups._publish, backups._remove_temporary, os.link,
                                            os.rename)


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


def removed(*args):  # at the launch after: the file removed, the run's final record not yet written
    remove(*args)
    crash()


backups._write_zip = writing
if scenario == "export_published":
    backups._publish = published
if scenario == "export_unlinked":
    os.link, os.rename = no_link, renaming
if scenario == "restart_removed":
    backups._remove_temporary = removed
if scenario == "restart_blocked":  # a folder that never answers (a share gone)
    backups.REMOVAL_SECONDS = 1
    backups._remove_temporary = lambda *args: threading.Event().wait()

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
                    return  # it ended; the app closes, and the process must end with it
                await asyncio.sleep(0.02)
            sys.exit(4)  # it never ended
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                     headers={"X-Scholia-Client": "local"}) as client:
            project = (await client.post("/api/projects", json={"name": "Night shift interviews"})).json()["id"]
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
        child = subprocess.run([sys.executable, "-c", CHILD, str(data), str(destination), scenario],
                               cwd=ROOT, capture_output=True, timeout=60)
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


async def launched(data):
    """Start the app on data again, wait for the archive's run, if its record is still there, to end, and return its
    id and row (None, None without one) and the file names its audit recorded."""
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
        return run_id, await run_finished(client, run_id), files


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
    run_id, run, [final] = await launched(data)
    temporary = f".scholia-{run_id}.zip.tmp"
    assert left[temporary] == 0 if scenario == "export_first" else left[temporary] > 0  # the kill left it
    assert final.parent == destination and run["status"] == "interrupted"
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
    run_child(data, destination, "restart_removed")
    assert found(destination) == {}  # removed by the launch that was killed, before its run's final record
    _, run, _ = await launched(data)
    assert run["status"] == "interrupted" and found(destination) == {}


async def test_a_restore_of_the_backup_the_launch_took_ends_the_run_again_and_removes_nothing_else(tmp_path,
                                                                                                   monkeypatch, caplog):
    data, destination = killed(tmp_path, "export_writing")
    caplog.set_level(logging.WARNING, logger="backend.backups")
    shutil.rmtree(data / "backups" / "daily")  # the launch's backup is then due: it holds the run as the kill left it
    calls, remove_left = [], backups_module._remove_left

    async def removing(destination, run_id):
        calls.append(run_id)
        await remove_left(destination, run_id)

    monkeypatch.setattr(backups_module, "_remove_left", removing)
    async with started(data, setup=False) as client:
        [(run_id,)] = await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT id FROM runs WHERE workflow = 'project_export'").fetchall())
        await run_finished(client, run_id)
        [backup] = [b["id"] for b in (await client.get("/api/backups")).json()["backups"] if b["kind"] == "daily"]
        restored = await client.post("/api/backups/restore", json={"generation": backup})
        assert restored.status_code == 200, restored.text
        assert (await run_finished(client, run_id))["status"] == "interrupted"
    assert calls == [run_id, run_id] and found(destination) == {}  # restarted once more, by the restored record
    assert "was left" not in caplog.text  # the second time, nothing there: nothing to say


async def test_a_removal_that_never_returns_holds_neither_the_run_nor_the_process(tmp_path):
    data, destination = killed(tmp_path, "export_writing")
    run_child(data, destination, "restart_blocked", code=0)  # the run ended and the process exited, the removal stuck
    run_id, run, _ = await launched(data)
    assert run["status"] == "interrupted" and list(found(destination)) == [f".scholia-{run_id}.zip.tmp"]


# Known limits, as they are: what one launch cannot reach stays.


async def test_a_folder_not_there_at_the_launch_keeps_the_file_after_later_launches(tmp_path, caplog):
    data, destination = killed(tmp_path, "export_writing")
    left = found(destination)
    away = destination.rename(tmp_path / "unplugged")
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        _, run, _ = await launched(data)
    assert run["status"] == "interrupted"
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
