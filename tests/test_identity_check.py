"""The check of a chosen data folder's database at launch (backend/db/database.py check_identity, through
backend/data_folder.py database_problem): what it leaves when the launch is killed inside it, and that it changes
nothing beside the database it reads.

A child process runs the app on a chosen data folder and is killed with SIGKILL once a project is written, so its
write-ahead log stays beside the database, as after any crash. A second child launches on that folder and is killed
inside the check: while it reads the database, or while it copies it. Each child's temporary folder (TMPDIR) is one
this test owns, so the test never looks in the system's own. The test then launches in this process with that same
temporary folder and checks what a researcher's Mac holds: no copy of the database anywhere outside its data folder.
"""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from backend import data_folder, desktop
from backend.db import DB_NAME
from network_guard import allow_subprocess, register_server
from scholia_app import FakeKeyring
from test_data_folder import _window, a_newer_scholia_database_in_its_log, apfs

ROOT = Path(__file__).resolve().parents[1]
MARKER = "Night shift interviews, ward 7"  # a project's name: what a copy of the database would hold

CHILD = r"""
import asyncio, os, shutil, signal, sys, time
import httpx
from backend import data_folder, desktop
from backend.app import create_app
from backend.db import database

default, data, scenario, marker = sys.argv[1:5]
ORIGIN = "http://127.0.0.1:8765"
data_folder.file_system_type = lambda path: "apfs"
transport = httpx.MockTransport(lambda request: httpx.Response(404))  # it calls no model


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


async def written_then_crash():
    app = create_app(data, origin=ORIGIN, keyring_backend=Keyring(), transport=transport)
    inner = app.app
    async with inner.router.lifespan_context(inner):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                     headers={"X-Scholia-Client": "local"}) as client:
            created = await client.post("/api/projects", json={"name": marker})
            if created.status_code != 201:
                sys.exit(2)
        crash()  # the app open, its log beside the database


copyfile = shutil.copyfile


def copying(source, target, **kwargs):  # the database copied, its log not yet
    if str(source).endswith("-wal"):
        crash()
    return copyfile(source, target, **kwargs)


if scenario == "crash":
    asyncio.run(written_then_crash())
else:  # a launch, killed inside the check of the database (before the folder's lock)
    if scenario == "copying":
        shutil.copyfile = copying
    database._usable_state = crash  # reading what it checks: the first read of the database at a launch
    desktop.run(default, lambda url: os._exit(3), keyring_backend=Keyring(), transport=transport)
sys.exit(3)  # 3: not killed, the kill point was never reached
"""


def run_child(default, data, temporary, scenario):
    with allow_subprocess(sys.executable):  # the child opens no connection: it calls no model
        child = subprocess.run([sys.executable, "-c", CHILD, str(default), str(data), scenario, MARKER], cwd=ROOT,
                               env={**os.environ, "TMPDIR": str(temporary)}, capture_output=True, timeout=60)
    assert child.returncode == -signal.SIGKILL, child.stderr.decode()[-3000:]  # killed at the point under test


def tree(folder):
    """Every file under folder, by path under it: its bytes."""
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in sorted(folder.rglob("*"))
            if path.is_file()}


def copies(root, data):
    """The files under root but outside the data folder data that hold its database: an SQLite database file, or one
    holding MARKER (its log, for one). By path under root."""
    return [name for name, content in tree(root).items() if not (root / name).is_relative_to(data)
            and (content.startswith(b"SQLite format 3\0") or MARKER.encode() in content)]


@pytest.mark.xfail(strict=True, reason="check_identity copies the database and its log into the system's "
                   "temporary folder; a kill during the check leaves that copy there, and no launch removes it")
@pytest.mark.parametrize("kill", ["reading", "copying"])  # copying: a copy removed once open still exists while made
def test_a_launch_killed_while_it_checks_a_chosen_folders_database_leaves_no_copy_of_it_outside_that_folder(
        tmp_path, monkeypatch, kill):
    monkeypatch.setattr(data_folder, "file_system_type", apfs)
    default, data, temporary = tmp_path / "default", tmp_path / "Research", tmp_path / "temporary"
    temporary.mkdir()
    data_folder.choose(default, str(data))  # chosen while empty
    run_child(default, data, temporary, "crash")
    assert (data / f"{DB_NAME}-wal").stat().st_size > 0  # the crash left its log beside the database
    before = tree(data)

    run_child(default, data, temporary, kill)  # the next launch, killed inside the check
    assert tree(data) == before  # the check is made before the folder's lock: nothing there is written or removed
    left_by_the_kill = copies(tmp_path, data)

    monkeypatch.setattr(tempfile, "tempdir", str(temporary))  # this process's own temporary folder: the children's
    seen = []
    launched = desktop.run(default, _window(seen, lambda http: seen.append(http.get("/api/projects").json())),
                           keyring_backend=FakeKeyring(), listening=register_server)
    assert launched == 0 and seen[0]["ok"] is True and "data_folder_problem" not in seen[0]  # opened, not refused
    assert MARKER in [project["name"] for project in seen[1]["projects"]]  # what the log held is kept
    # A copy outside the data folder is readable and recorded nowhere until something removes it: none at any time
    assert {"after the kill": left_by_the_kill, "after the next launch": copies(tmp_path, data)} == {
        "after the kill": [], "after the next launch": []}


def a_crash_with_its_shared_memory(folder):
    """A newer Scholia's database with its schema only in the log, and the log's shared-memory index beside it, as a
    crash leaves them."""
    import sqlite3
    from backend.db import Database
    source = folder.parent / "source"
    Database(source).close()
    conn = sqlite3.connect(source / DB_NAME)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute("PRAGMA user_version = 999")
    conn.commit()
    folder.mkdir(parents=True, exist_ok=True)
    for name in (DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-shm"):
        shutil.copyfile(source / name, folder / name)  # copied while it is open
    conn.close()


def a_log_holding_only_its_header(folder):
    """This version's database, beside a log a crash cut short after its header: no frame in it."""
    from backend.db import Database
    Database(folder).close()
    (folder / f"{DB_NAME}-wal").write_bytes(_log_of_another(folder)[:32])


def an_empty_file_beside_a_log(folder):
    """An empty file under the database's name, beside another database's log (SQLite takes such a log for stale)."""
    log = _log_of_another(folder)
    folder.mkdir()
    (folder / DB_NAME).write_bytes(b"")
    (folder / f"{DB_NAME}-wal").write_bytes(log)


def _log_of_another(folder):
    a_newer_scholia_database_in_its_log(folder.parent / "other")
    return (folder.parent / "other" / f"{DB_NAME}-wal").read_bytes()


@pytest.mark.parametrize("left, problem", [
    (a_crash_with_its_shared_memory, "newer"),
    (a_newer_scholia_database_in_its_log, "newer"),  # its shared-memory index lost: copied without it
    (a_log_holding_only_its_header, None),
    (an_empty_file_beside_a_log, None),
])
def test_the_check_reads_a_log_left_beside_the_database_and_changes_nothing_there(tmp_path, monkeypatch, left,
                                                                                    problem):
    # A read-only open of the files in place is not enough: SQLite then writes the log's shared-memory index (or makes
    # one), and removes a log it takes for stale (beside an empty file, or one with no frame) as it opens or closes.
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    folder = tmp_path / "Research"
    left(folder)
    before = tree(folder)
    found = data_folder.database_problem(folder)
    assert (found and found[0]) == problem
    assert tree(folder) == before  # no byte changed, nothing made or removed beside the database
    assert list(temporary.iterdir()) == []
