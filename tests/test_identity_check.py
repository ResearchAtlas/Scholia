"""The check of a chosen data folder's database (backend/db/database.py check_identity, through
backend/data_folder.py database_problem). It reads a write-ahead log left beside the database in place, through its
own read-only files, and copies nothing.

- A launch killed inside the check leaves no copy of the database anywhere, and the next launch opens the folder.
- The check, run where the first attempted file write kills the process, still answers: it copies nothing by any means.
- For each state a crash or another program can leave beside the database, the check answers as it did when it read a
  copy, within a time limit, and changes nothing it is compared on: no name, kind, byte, mode, link count, or change or
  modification time, and nothing made elsewhere. Access times are not compared: a read may update them.
- A failure inside the read-only files is answered as "could not be checked" or "damaged", never as another error;
  where the check that read a copy refused or could not check, this one does not accept; and a read a running
  instance wrote under is made again on a fresh connection.

Every child's temporary folder (TMPDIR), and this process's in every test here, is one the test owns, so the system's
own temporary folder is never used, even by a check that copied; no child writes bytecode.
"""

import errno
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import apsw
import pytest

from backend import data_folder, desktop
from backend.db import DB_NAME, database
from network_guard import allow_command, allow_subprocess, register_server
from scholia_app import FakeKeyring
from test_data_folder import _window, a_newer_scholia_database_in_its_log, apfs, opens_recorded

ROOT = Path(__file__).resolve().parents[1]
MARKER = "Night shift interviews, ward 7"  # a project's name: what a copy of the database would hold
CHILDREN = {"PYTHONDONTWRITEBYTECODE": "1"}  # with TMPDIR, so that no child writes outside its test's folder


@pytest.fixture(autouse=True)
def _own_temporary_folder(tmp_path, monkeypatch):
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    return temporary

CHILD = r"""
import asyncio, os, signal, sys, time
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


if scenario == "crash":
    asyncio.run(written_then_crash())
else:  # a launch, killed inside the check of the database (before the folder's lock), as it reads it
    database._usable_state = crash
    desktop.run(default, lambda url: os._exit(3), keyring_backend=Keyring(), transport=transport)
sys.exit(3)  # 3: not killed, the kill point was never reached
"""


def run_child(default, data, temporary, scenario):
    with allow_subprocess(sys.executable):  # the child opens no connection: it calls no model
        child = subprocess.run([sys.executable, "-c", CHILD, str(default), str(data), scenario, MARKER], cwd=ROOT,
                               env={**os.environ, **CHILDREN, "TMPDIR": str(temporary)}, capture_output=True,
                               timeout=60)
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


def test_a_launch_killed_while_it_checks_a_chosen_folders_database_leaves_no_copy_of_it_outside_that_folder(
        tmp_path, monkeypatch):
    # One kill point: nothing is copied, so there is no copying to kill (no copy by any means: the sandbox test below)
    monkeypatch.setattr(data_folder, "file_system_type", apfs)
    default, data, temporary = tmp_path / "default", tmp_path / "Research", tmp_path / "temporary"
    data_folder.choose(default, str(data))  # chosen while empty
    run_child(default, data, temporary, "crash")
    assert (data / f"{DB_NAME}-wal").stat().st_size > 0  # the crash left its log beside the database
    before = tree(data)

    run_child(default, data, temporary, "launch")  # the next launch, killed inside the check
    assert tree(data) == before  # the check is made before the folder's lock: nothing there is written or removed
    left_by_the_kill = copies(tmp_path, data)

    seen = []  # this process's temporary folder is the children's
    launched = desktop.run(default, _window(seen, lambda http: seen.append(http.get("/api/projects").json())),
                           keyring_backend=FakeKeyring(), listening=register_server)
    assert launched == 0 and seen[0]["ok"] is True and "data_folder_problem" not in seen[0]  # opened, not refused
    assert MARKER in [project["name"] for project in seen[1]["projects"]]  # what the log held is kept
    # A copy outside the data folder is readable and recorded nowhere until something removes it: none at any time
    assert {"after the kill": left_by_the_kill, "after the next launch": copies(tmp_path, data)} == {
        "after the kill": [], "after the next launch": []}


# What a crash or another program can leave beside the database


def a_crash_with_its_shared_memory(folder):
    """A newer Scholia's database with its schema only in the log, and the log's shared-memory index beside it, as a
    crash leaves them."""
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


def another_apps_schema_only_in_its_log(folder):
    """Another application's database whose one table is only in its log: read without the log, it is a new file."""
    source = folder.parent / "source"
    source.mkdir(parents=True)
    conn = sqlite3.connect(source / DB_NAME)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute("CREATE TABLE notes (text TEXT)")
    conn.commit()
    folder.mkdir(parents=True, exist_ok=True)
    for name in (DB_NAME, f"{DB_NAME}-wal"):
        shutil.copyfile(source / name, folder / name)  # copied while it is open
    conn.close()


def this_versions_database(folder):
    from backend.db import Database
    Database(folder).close()


def a_log_holding_only_its_header(folder):
    """This version's database, beside a log a crash cut short after its header: no frame in it."""
    this_versions_database(folder)
    (folder / f"{DB_NAME}-wal").write_bytes(_log_of_another(folder)[:32])


def an_empty_file_beside_a_log(folder):
    """An empty file under the database's name, beside another database's log (SQLite takes such a log for stale)."""
    log = _log_of_another(folder)
    folder.mkdir()
    (folder / DB_NAME).write_bytes(b"")
    (folder / f"{DB_NAME}-wal").write_bytes(log)


def a_one_byte_file_beside_a_log(folder):
    """The same with one byte in the file: SQLite takes a file of one byte for an empty one."""
    an_empty_file_beside_a_log(folder)
    (folder / DB_NAME).write_bytes(b"\0")


def _log_of_another(folder):
    a_newer_scholia_database_in_its_log(folder.parent / "other")
    return (folder.parent / "other" / f"{DB_NAME}-wal").read_bytes()


def _beside_a_crashs_log(make):
    def left(folder):
        a_newer_scholia_database_in_its_log(folder)
        (folder / DB_NAME).chmod(0o600)  # as the app makes it
        make(folder)
    left.__name__ = make.__name__
    return left


@_beside_a_crashs_log
def an_empty_journal_others_may_read(folder):  # SQLite's own open gives an empty file beside it the database's mode
    (folder / f"{DB_NAME}-journal").write_bytes(b"")
    (folder / f"{DB_NAME}-journal").chmod(0o666)


@_beside_a_crashs_log
def an_empty_shared_memory_file_others_may_read(folder):
    (folder / f"{DB_NAME}-shm").write_bytes(b"")
    (folder / f"{DB_NAME}-shm").chmod(0o666)


@_beside_a_crashs_log
def a_fifo_at_the_journals_name(folder):  # opened by SQLite's own layer, it waits for a writer that never comes
    os.mkfifo(folder / f"{DB_NAME}-journal")


@_beside_a_crashs_log
def a_link_at_the_journals_name(folder):
    (folder.parent / "notes.txt").write_bytes(b"a person's notes")
    os.symlink(folder.parent / "notes.txt", folder / f"{DB_NAME}-journal")


@_beside_a_crashs_log
def a_hot_journal(folder):
    """A rollback journal of another database's write in progress, as a crash in the middle of it leaves one: SQLite
    would roll it back before reading, which a read-only reader cannot do."""
    other = folder.parent / "journaled.sqlite3"
    conn = sqlite3.connect(other, isolation_level=None)
    conn.execute("PRAGMA cache_size = 1")  # its changes reach the file at once, once their pages are journaled
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 50) "
                  "SELECT randomblob(1000) FROM n")
    conn.execute("BEGIN")
    conn.execute("UPDATE t SET x = randomblob(1000)")
    journal = Path(f"{other}-journal").read_bytes()
    assert journal[:8] == bytes.fromhex("d9d505f920a163d7")  # a rollback journal's header: it is hot
    (folder / f"{DB_NAME}-journal").write_bytes(journal)
    conn.execute("ROLLBACK")
    conn.close()


def an_empty_log_others_may_read(folder):
    this_versions_database(folder)
    (folder / f"{DB_NAME}-wal").write_bytes(b"")
    (folder / f"{DB_NAME}-wal").chmod(0o644)


def a_fifo_at_the_logs_name(folder):
    this_versions_database(folder)
    os.mkfifo(folder / f"{DB_NAME}-wal")


def a_link_at_the_logs_name(folder):
    this_versions_database(folder)
    a_newer_scholia_database_in_its_log(folder.parent / "other")
    os.symlink(folder.parent / "other" / f"{DB_NAME}-wal", folder / f"{DB_NAME}-wal")


def answer(path):
    """What check_identity says of the database file at path, as database_problem reads it: None (it may be opened),
    damaged (it is opened in the damaged-database mode), foreign, newer, or unchecked (an OSError)."""
    try:
        database.check_identity(path)
    except database.ForeignDatabaseError:
        return "foreign"
    except database.NewerDatabaseError:
        return "newer"
    except database.DatabaseDamagedError:
        return "damaged"
    except OSError:
        return "unchecked"
    return None


def in_time(call, seconds=10):
    """call() from a thread that may never end (an open that waits on a FIFO), waited for seconds: its result, or
    the exception it raised."""
    found = []

    def calling():
        try:
            found.append(call())
        except Exception as error:
            found.append(error)

    thread = threading.Thread(target=calling, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"no answer within {seconds} s"
    return found[0]


def snapshot(root):
    """Everything under root, by path under it: its kind, mode, link count and change and modification times, and a
    file's bytes or a link's target. Not its access time, which a read may update."""
    found = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        content = (path.read_bytes() if os.access(path, os.R_OK) else "unreadable") if stat.S_ISREG(info.st_mode) \
            else os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
        found[path.relative_to(root).as_posix()] = (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode),
                                                    info.st_nlink, info.st_ctime_ns, info.st_mtime_ns, content)
    return found


STATES = [  # what is left beside the database, and the answer the check gave when it read a copy of it and its log
    (a_crash_with_its_shared_memory, "newer"),
    (a_newer_scholia_database_in_its_log, "newer"),  # its shared-memory index lost: copied without it
    (a_log_holding_only_its_header, None),
    (another_apps_schema_only_in_its_log, "foreign"),
    (an_empty_file_beside_a_log, None),
    (a_one_byte_file_beside_a_log, None),
    (an_empty_journal_others_may_read, "newer"),
    (an_empty_shared_memory_file_others_may_read, "newer"),
    (an_empty_log_others_may_read, None),
    (a_fifo_at_the_journals_name, "newer"),
    (a_fifo_at_the_logs_name, None),
    (a_link_at_the_journals_name, "newer"),
    (a_link_at_the_logs_name, None),
    (a_hot_journal, "newer"),  # the copy left the journal behind: never read, as now
]


@pytest.mark.parametrize("left, expected", STATES)
def test_the_check_answers_what_is_left_beside_the_database_and_changes_nothing_but_access_times(tmp_path, left,
                                                                                                   expected):
    folder = tmp_path / "Research"
    left(folder)
    before, descriptors = snapshot(tmp_path), _descriptors()
    assert in_time(lambda: answer(folder / DB_NAME)) == expected
    assert snapshot(tmp_path) == before  # nothing there changed, and nothing was made anywhere under the test's folder
    assert _descriptors() == descriptors  # nothing left open


def _descriptors():
    return sorted(os.listdir("/dev/fd"))


def test_the_check_s_own_files_open_only_a_regular_file_read_only_and_change_nothing(tmp_path):
    folder = tmp_path / "Research"
    this_versions_database(folder)
    (folder / DB_NAME).chmod(0o600)
    log = folder / f"{DB_NAME}-wal"
    log.write_bytes(b"")
    log.chmod(0o644)  # SQLite's own open gives an empty log the database's mode, through its read-only descriptor
    os.mkfifo(folder / "fifo")
    (folder / "inside").mkdir()
    os.symlink(folder / DB_NAME, folder / "link")
    (folder / f"{DB_NAME}-journal").write_bytes(bytes.fromhex("d9d505f920a163d7"))  # a rollback journal's header
    (folder / "one").write_bytes(b"\0")
    layer, asked = database._READ_ONLY_FILES, apsw.SQLITE_OPEN_READWRITE | apsw.SQLITE_OPEN_CREATE
    before, descriptors = snapshot(tmp_path), _descriptors()

    there = {name: layer.xAccess(str(folder / name), apsw.SQLITE_ACCESS_EXISTS)
             for name in (DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-journal", "fifo", "inside", "link", "missing")}
    assert there == {DB_NAME: True, f"{DB_NAME}-wal": False, f"{DB_NAME}-journal": False, "fifo": False,
                     "inside": False, "link": False, "missing": False}  # only a regular file with bytes, no journal
    with pytest.raises(FileNotFoundError):  # the check uses this layer only once it found a log: one gone since
        layer.xAccess(str(folder / f"gone{DB_NAME}-wal"), apsw.SQLITE_ACCESS_EXISTS)
    with pytest.raises(NotADirectoryError):  # only "not found" is absence: a part of the path that is not a folder
        layer.xAccess(str(folder / "one" / "under-a-file"), apsw.SQLITE_ACCESS_EXISTS)
    flags = [apsw.SQLITE_OPEN_WAL | asked, 0]  # a log emptied by a running instance after the check found it
    opened = layer.xOpen(str(log), flags)
    assert stat.S_IMODE(log.stat().st_mode) == 0o644  # its mode as it was
    assert (opened.xRead(100, 0), opened.xFileSize()) == (b"", 0)
    assert flags[1] & apsw.SQLITE_OPEN_READONLY and not flags[1] & asked  # SQLite is told it is read-only
    with pytest.raises(apsw.ReadOnlyError):
        opened.xWrite(b"x", 0)
    with pytest.raises(apsw.ReadOnlyError):
        opened.xTruncate(0)
    opened.xClose()
    one = layer.xOpen(str(folder / "one"), [apsw.SQLITE_OPEN_MAIN_DB | asked, 0])
    assert one.xFileSize() == 0  # as SQLite's own layer measures a file of one byte
    one.xClose()

    refused = [(None, apsw.SQLITE_OPEN_MAIN_DB, apsw.CantOpenError),
               (str(folder / "temp"), apsw.SQLITE_OPEN_TEMP_DB, apsw.CantOpenError),
               (str(folder / DB_NAME), apsw.SQLITE_OPEN_MAIN_DB | apsw.SQLITE_OPEN_DELETEONCLOSE, apsw.CantOpenError),
               (str(folder / f"{DB_NAME}-journal"), apsw.SQLITE_OPEN_MAIN_JOURNAL, apsw.CantOpenError),  # never read
               (str(folder / "missing-wal"), apsw.SQLITE_OPEN_WAL, FileNotFoundError),  # never made
               (str(folder / "fifo"), apsw.SQLITE_OPEN_WAL, OSError),  # never waited on
               (str(folder / "inside"), apsw.SQLITE_OPEN_WAL, OSError),
               (str(folder / "link"), apsw.SQLITE_OPEN_MAIN_DB, OSError)]  # never followed
    for name, kind, refusal in refused:
        assert isinstance(in_time(lambda: layer.xOpen(name, [kind | asked, 0])), refusal), name
    with pytest.raises(apsw.ReadOnlyError):
        layer.xDelete(str(log), False)
    assert snapshot(tmp_path) == before and _descriptors() == descriptors  # changed nothing, left nothing open


def test_a_file_of_the_check_s_that_fails_while_it_is_made_leaves_no_descriptor(tmp_path):
    folder = tmp_path / "Research"
    this_versions_database(folder)
    descriptors = _descriptors()

    class Failing(list):  # SQLite's flags, whose answer cannot be written: as any failure while the file is made
        def __setitem__(self, index, value):
            raise MemoryError

    with pytest.raises(MemoryError):
        database._READ_ONLY_FILES.xOpen(str(folder / DB_NAME), Failing([apsw.SQLITE_OPEN_MAIN_DB, 0]))
    assert _descriptors() == descriptors


# No copy by any means: the check run where any file write kills the process

SANDBOX = "/usr/bin/sandbox-exec"
# The first attempted file write anywhere is fatal (SIGKILL), so a check that tries to copy cannot fall back to reading
# in place. Writes to /dev/null and dyld's /dev/dtracehelper are let through. No network is reachable.
FATAL_WRITE = ('(version 1)(allow default)(deny network*)(deny file-write* (with send-signal SIGKILL))'
               '(allow file-write-data (literal "/dev/null") (literal "/dev/dtracehelper"))')
CHECK = r"""
import sys
from pathlib import Path
from backend import data_folder

if sys.argv[1] == "write":  # the control: one file written, which must kill this process
    Path(sys.argv[2], "copy").write_bytes(b"a copy")
problem = data_folder.database_problem(sys.argv[2])
print(problem[0] if problem else "opened")
"""


def checked_where_a_write_kills(folder, mode="check"):
    command = [SANDBOX, "-p", FATAL_WRITE, sys.executable, "-c", CHECK, mode, str(folder)]
    with allow_command(*command):  # it fails, and is never skipped, where the sandbox cannot start
        return subprocess.run(command, cwd=ROOT, capture_output=True, timeout=60,
                              env={**os.environ, **CHILDREN, "TMPDIR": str(folder.parent)})


@pytest.mark.parametrize("left, expected", [(a_crash_with_its_shared_memory, "newer"),
                                            (a_newer_scholia_database_in_its_log, "newer"),
                                            (a_log_holding_only_its_header, "opened"),
                                            (another_apps_schema_only_in_its_log, "foreign")])
def test_the_check_answers_where_any_file_write_kills_the_process(tmp_path, left, expected):
    folder = tmp_path / "Research"
    left(folder)
    control = checked_where_a_write_kills(folder, "write")
    assert control.returncode == -signal.SIGKILL, control.stderr.decode()[-2000:]  # the sandbox kills a writer
    assert not (folder / "copy").exists()
    checked = checked_where_a_write_kills(folder)
    assert (checked.returncode, checked.stdout.decode().strip()) == (0, expected), checked.stderr.decode()[-2000:]


# Failures inside the read-only files, and a read made again


def _logged(caplog):
    return [record.getMessage() for record in caplog.records if record.name == data_folder.log.name]


@pytest.mark.parametrize("read, answered, logged", [
    ("raises", "unchecked", "OSError, errno 6"),  # an error of the file's own call keeps its type and errno
    ("returns_text", "unchecked", "OSError, errno 5"),  # a wrong return type: TypeError
    ("returns_zeros", "damaged", None),  # damage: accepted, and the app offers a restore there
])
def test_a_failure_inside_the_check_s_own_files_is_answered_and_never_raised(tmp_path, monkeypatch, caplog, read,
                                                                             answered, logged):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)

    def reading(self, amount, offset):
        if read == "raises":
            raise OSError(errno.ENXIO, "Device not configured")
        return "text" if read == "returns_text" else bytes(amount)

    monkeypatch.setattr(database._ReadOnlyFile, "xRead", reading)
    assert answer(folder / DB_NAME) == answered  # damaged told from sound inside the check
    caplog.set_level("WARNING", logger=data_folder.log.name)
    found = data_folder.database_problem(folder)
    assert (found and found[0]) == ("unchecked" if answered == "unchecked" else None)
    assert _logged(caplog) == ([f"the database in a chosen data folder could not be checked ({logged})"]
                               if logged else [])
    assert str(tmp_path) not in caplog.text


@pytest.mark.parametrize("raised, reads, answered", [
    ([apsw.CorruptError], 2, "newer"),  # mixed once by a running instance, then read whole
    ([apsw.IOError], 2, "newer"),
    ([apsw.CorruptError] * 3, 3, "damaged"),  # damaged at each of three reads: accepted as damaged
    ([apsw.IOError] * 3, 3, "unchecked"),
    ([apsw.IOError, apsw.IOError, apsw.CorruptError], 3, "unchecked"),  # damage only if every read was damaged
    ([apsw.CorruptError, apsw.CorruptError, apsw.IOError], 3, "unchecked"),
])
def test_a_read_a_running_instance_wrote_under_is_made_again_on_a_fresh_connection(tmp_path, monkeypatch, raised,
                                                                                   reads, answered):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    real, connections = database._usable_state, []

    def mixed(conn, latest):
        connections.append(conn)
        if raised:
            raise raised.pop(0)("as a read a checkpoint wrote under gives")
        return real(conn, latest)

    monkeypatch.setattr(database, "_usable_state", mixed)
    assert answer(folder / DB_NAME) == answered
    assert len(connections) == reads and len(set(map(id, connections))) == reads  # a new connection for each read


def test_a_close_of_the_check_s_own_connection_that_fails_does_not_hold_the_process_s_file_replacement_off(
        tmp_path, monkeypatch):
    # Nothing was written or locked through it, so it is not one of the closes that mark the process (close_failed)
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    real, failed = database._ReadOnlyFile.xClose, []

    def closing(self):
        real(self)
        if not failed:
            failed.append(True)
            raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(database._ReadOnlyFile, "xClose", closing)
    assert answer(folder / DB_NAME) == "unchecked" and failed  # a close that fails outranks the answer it follows
    assert not database.close_failed()


def test_no_connection_hook_runs_before_the_check_s_exclusive_locking_and_no_sqlite_log_callback_is_installed():
    # APSW runs its connection hooks inside the connection's constructor, before the check can make its reads keep the
    # log's index in memory; a hook installed in the app would refuse every check (and change the search index's).
    # SQLite's notice of a log it recovered names the log's path, which a log callback would receive: none is installed.
    import re
    import backend.app  # noqa: F401
    assert apsw.connection_hooks == []
    sources = {path: path.read_text() for path in (ROOT / "backend").rglob("*.py")}
    assert [path for path, text in sources.items() if re.search(r"SQLITE_CONFIG_LOG|log_sqlite", text)] == []


RELOADED = r"""
import importlib, sys
import apsw
from backend.db import database

held = apsw.Connection(sys.argv[1], flags=apsw.SQLITE_OPEN_READONLY, vfs=database.READ_ONLY_VFS)  # open meanwhile
importlib.reload(database)
importlib.reload(database)
print(apsw.vfs_names().count(database.READ_ONLY_VFS))
"""


def test_the_check_s_file_layer_is_registered_once_per_process_also_when_its_module_is_imported_again(tmp_path):
    # Only the registration: the app never reloads the module, and after a reload callers would hold the old error
    # classes. Made in a child, where a reload cannot reach this process's modules.
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    with allow_subprocess(sys.executable):
        child = subprocess.run([sys.executable, "-c", RELOADED, str(folder / DB_NAME)], cwd=ROOT, capture_output=True,
                               timeout=60, env={**os.environ, **CHILDREN, "TMPDIR": str(tmp_path)})
    assert (child.returncode, child.stdout.decode().split()) == (0, ["1"]), child.stderr.decode()[-2000:]
    assert apsw.vfs_names().count(database.READ_ONLY_VFS) == 1


def test_two_checks_at_once_both_answer(tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    together, real = threading.Barrier(2, timeout=10), database._usable_state

    def both_reading(conn, latest):
        together.wait()  # each thread is inside its own read, its connection open, when the other reads
        return real(conn, latest)

    monkeypatch.setattr(database, "_usable_state", both_reading)
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(answer(folder / DB_NAME))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert answers == ["newer", "newer"]


def opened_by_the_check(monkeypatch, folder):
    """What the check opens, recorded: every open this process makes from Python while it runs (path and flags, by
    the audit hook test_data_folder installs), and, while it reads, the descriptors this process has on files in
    folder (name and access mode), which also shows an open SQLite makes in C. Returns (opens, descriptors)."""
    from test_data_folder import opens_recorded, read_only_descriptors_while_reading
    return opens_recorded(monkeypatch), read_only_descriptors_while_reading(monkeypatch, folder)


HOLDER = r"""
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA wal_autocheckpoint = 0")
conn.execute("CREATE TABLE notes (text TEXT)")  # committed: this version's database with a log beside it
conn.execute("BEGIN IMMEDIATE")  # a write in progress: its locks held, in the database and its shared-memory index
conn.execute("PRAGMA user_version = 999")
print("held", flush=True)
sys.stdin.readline()
conn.execute("COMMIT")
print(conn.execute("PRAGMA integrity_check").fetchone()[0], flush=True)
"""


def test_a_database_another_process_holds_mid_write_is_read_without_its_shm_and_the_writer_commits_after(
        tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    this_versions_database(folder)
    with allow_subprocess(sys.executable):  # the writer opens no connection but its database
        holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(folder / DB_NAME)], cwd=ROOT,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  env={**os.environ, **CHILDREN, "TMPDIR": str(tmp_path)})
    try:
        assert in_time(holder.stdout.readline) == b"held\n"
        assert (folder / f"{DB_NAME}-shm").exists() and (folder / f"{DB_NAME}-wal").stat().st_size
        opens, descriptors = opened_by_the_check(monkeypatch, folder)
        assert in_time(lambda: answer(folder / DB_NAME)) is None  # this version, as committed; the 999 not yet
        # Its own files only, read-only: the index the writer uses is neither opened nor locked by the check
        assert sorted(descriptors) == [(DB_NAME, os.O_RDONLY), (f"{DB_NAME}-wal", os.O_RDONLY)]
        assert {Path(path).name for path, flags in opens} == {DB_NAME, f"{DB_NAME}-wal"}
        assert all(flags & (os.O_ACCMODE | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK) == os.O_RDONLY | os.O_NOFOLLOW
                   | os.O_NONBLOCK for path, flags in opens)
        holder.stdin.write(b"commit\n")
        holder.stdin.flush()
        assert in_time(holder.stdout.readline) == b"ok\n"  # the writer was not disturbed
    finally:
        holder.kill()
        holder.wait(10)


def test_the_check_asks_sqlite_for_a_read_only_connection(tmp_path, monkeypatch):
    # Each file also tells SQLite it is read-only (see the file layer's own test); this pins the connection's request
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    asked, real = [], database._ReadOnlyFile

    class Asked(real):
        def __init__(self, name, flags):
            asked.append(flags[0])
            super().__init__(name, flags)

    monkeypatch.setattr(database, "_ReadOnlyFile", Asked)
    assert answer(folder / DB_NAME) == "newer"
    main = [flags for flags in asked if flags & apsw.SQLITE_OPEN_MAIN_DB]
    assert main and all(flags & apsw.SQLITE_OPEN_READONLY
                        and not flags & (apsw.SQLITE_OPEN_READWRITE | apsw.SQLITE_OPEN_CREATE) for flags in main)


def test_a_file_the_check_opened_but_could_not_measure_is_closed(tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    descriptors = _descriptors()

    def failing(fd):
        raise OSError(errno.ENOMEM, "Cannot allocate memory")

    with monkeypatch.context() as patched:
        patched.setattr(database.os, "fstat", failing)
        found = answer(folder / DB_NAME)
    assert found == "unchecked" and _descriptors() == descriptors  # nothing left open


# Where the check that read a copy refused or could not check, this one does not accept


def a_rollback_mode_database_whose_newer_version_is_only_in_its_log(folder):
    """As a_newer_scholia_database_in_its_log, but the file's header says rollback mode: SQLite reads its log only
    when it is told the log is there, and reads the file alone otherwise."""
    a_newer_scholia_database_in_its_log(folder)
    with open(folder / DB_NAME, "r+b") as file:
        file.seek(18)
        file.write(b"\x01\x01")  # the file format's read and write versions: 1, rollback; 2 is write-ahead log


def _log_line(caplog):
    return [record.getMessage() for record in caplog.records if record.name == data_folder.log.name]


@pytest.mark.skipif(os.getuid() == 0, reason="root reads any file")
@pytest.mark.parametrize("size", [0, 1])
def test_a_log_the_account_cannot_read_beside_a_database_of_one_byte_or_less_is_not_checked(tmp_path, caplog, size):
    # SQLite takes such a log for stale, and the launch's own open would remove it: it is not taken for stale unread
    folder = tmp_path / "Research"
    an_empty_file_beside_a_log(folder)
    (folder / DB_NAME).write_bytes(b"\0" * size)
    (folder / f"{DB_NAME}-wal").chmod(0)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    before = snapshot(tmp_path)
    found = data_folder.database_problem(folder)
    assert (found and found[0]) == "unchecked"
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (PermissionError, errno 13)"]
    assert snapshot(tmp_path) == before


def _lstat_failing(monkeypatch, where):
    """os.lstat (and os.stat) of a log, made to fail with an I/O error where the check looks: at the check's first
    look, or in its file layer's existence check."""
    import sys as interpreter
    real_lstat, real_stat = os.lstat, os.stat

    def looking(real):
        def look(path, *args, **kwargs):
            caller = interpreter._getframe(1).f_code.co_name
            if str(path).endswith("-wal") and (where == "first look") != (caller == "xAccess"):
                raise OSError(errno.EIO, "Input/output error")
            return real(path, *args, **kwargs)
        return look

    monkeypatch.setattr(os, "lstat", looking(real_lstat))
    if where == "first look":
        monkeypatch.setattr(os, "stat", looking(real_stat))


@pytest.mark.parametrize("left, where", [(a_newer_scholia_database_in_its_log, "first look"),
                                         (a_rollback_mode_database_whose_newer_version_is_only_in_its_log, "layer")])
def test_an_error_looking_at_the_log_is_not_taken_for_no_log(tmp_path, monkeypatch, left, where):
    folder = tmp_path / "Research"
    left(folder)
    assert answer(folder / DB_NAME) == "newer"  # with nothing failing: its log is read
    _lstat_failing(monkeypatch, where)
    with pytest.raises(OSError) as raised:
        database.check_identity(folder / DB_NAME)
    assert raised.value.errno == errno.EIO


def test_a_log_gone_between_the_check_s_first_look_and_its_read_is_not_taken_for_no_log(tmp_path, monkeypatch):
    # The check that read a copy failed to copy it (FileNotFoundError): it could not be checked, and is not now
    folder = tmp_path / "Research"
    a_rollback_mode_database_whose_newer_version_is_only_in_its_log(folder)
    real = database._read_with_log

    def gone_first(path, latest):
        Path(f"{path}-wal").unlink(missing_ok=True)
        return real(path, latest)

    monkeypatch.setattr(database, "_read_with_log", gone_first)
    with pytest.raises(FileNotFoundError):
        database.check_identity(folder / DB_NAME)


@pytest.mark.parametrize("replaced", ["fifo", "link"])
def test_the_database_file_replaced_after_the_caller_s_look_is_neither_waited_on_nor_followed(tmp_path, replaced):
    # database_problem refuses a FIFO or a link at the database's name before the check: here one put there since
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    elsewhere = tmp_path / "elsewhere"
    this_versions_database(elsewhere)
    (folder / DB_NAME).unlink()
    if replaced == "fifo":
        os.mkfifo(folder / DB_NAME)
    else:
        os.symlink(elsewhere / DB_NAME, folder / DB_NAME)
    found = in_time(lambda: database.check_identity(folder / DB_NAME))
    assert isinstance(found, OSError) and found.errno == (errno.EFTYPE if replaced == "fifo" else errno.ELOOP)


def _open_failing(monkeypatch, error, times):
    """os.open of a log failing with error, the first times times (every time with None)."""
    real, calls = os.open, []

    def opening(path, flags, *args, **kwargs):
        if str(path).endswith("-wal"):
            calls.append(path)
            if times is None or len(calls) <= times:
                raise OSError(error, os.strerror(error))
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    return calls


def test_an_io_error_opening_the_log_is_not_read_again_and_is_logged_as_it_is(tmp_path, monkeypatch, caplog):
    # An error from the system leaves at once: only SQLite's own verdicts (damage, a short read) are read again
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    calls = _open_failing(monkeypatch, errno.EIO, 1)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    assert data_folder.database_problem(folder)[0] == "unchecked" and len(calls) == 1
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (OSError, errno 5)"]


def test_a_permission_error_opening_the_log_is_logged_as_it_is_and_not_read_again(tmp_path, monkeypatch, caplog):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    calls = _open_failing(monkeypatch, errno.EACCES, None)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    assert data_folder.database_problem(folder)[0] == "unchecked" and len(calls) == 1
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (PermissionError, errno 13)"]


@pytest.mark.parametrize("size", [0, 1])
def test_a_database_that_shrinks_to_one_byte_or_less_while_it_is_checked_is_not_read_by_its_stale_log(
        tmp_path, monkeypatch, size):
    # SQLite measures the file again as it opens it; a file of one byte measures as empty, as SQLite's own layer has it
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    real = database._read_with_log

    def shrunk_first(path, latest):
        os.truncate(path, size)
        return real(path, latest)

    monkeypatch.setattr(database, "_read_with_log", shrunk_first)
    assert answer(folder / DB_NAME) == "unchecked"  # SQLite asks to remove the stale log, which the check refuses


def _folder_for_a_database_path_of(root, length):
    """A new folder under root in which the database's path is length bytes long, whatever root's own length."""
    rest = length - len(os.fsencode(root.resolve())) - len(f"/{DB_NAME}")
    assert rest >= 3, "the test's folder is too deep for this length"
    parts = []
    while rest:
        part = min(200, rest - 1)
        if rest - part - 1 in (1, 2):
            part -= 2  # never leave less than a name and its slash
        parts.append("d" * part)
        rest -= part + 1
    folder = root.resolve().joinpath(*parts)
    folder.mkdir(parents=True)
    assert len(os.fsencode(folder / DB_NAME)) == length
    return folder


def test_a_database_path_of_512_bytes_or_more_beside_a_log_is_not_checked_and_a_launch_cannot_open_it_either(
        tmp_path):
    # A known limit: SQLite's file layers take paths shorter than 512 bytes. The check that read a copy read it at a
    # short path in the temporary folder, so such a database was accepted; Python's sqlite3, which the app opens it
    # with, cannot open it, so no launch could.
    made = tmp_path / "made"
    a_newer_scholia_database_in_its_log(made)
    answers = {}
    for length in (511, 512):
        folder = _folder_for_a_database_path_of(tmp_path / f"at{length}", length)
        for name in (DB_NAME, f"{DB_NAME}-wal"):
            shutil.copyfile(made / name, folder / name)
        answers[length] = answer(folder / DB_NAME)
    assert answers == {511: "newer", 512: "unchecked"}
    with pytest.raises(sqlite3.OperationalError, match="unable to open database file"):
        sqlite3.connect((folder / DB_NAME).as_uri() + "?mode=ro", uri=True).execute("SELECT 1 FROM sqlite_schema")


def test_a_database_name_apsw_cannot_encode_is_not_checked(tmp_path, monkeypatch):
    # A name that is not valid text (a surrogate-escaped byte) cannot be made on APFS (EILSEQ); one that reached the
    # check would be refused by APSW's own encoding, here by a stand-in that hands APSW such a name
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    real = apsw.Connection
    monkeypatch.setattr(database.apsw, "Connection", lambda filename, **options: real(filename + "\udcff", **options))
    with pytest.raises(OSError) as raised:
        database.check_identity(folder / DB_NAME)
    assert isinstance(raised.value.__cause__, UnicodeEncodeError)


# An error from the system: one failing call of the check's own, and what leaves


def _failing_where(monkeypatch, function, failing):
    """os.<function> made to raise the OSError failing(path_or_descriptor, caller) returns, where it returns one."""
    import sys as interpreter
    real = getattr(os, function)

    def call(target, *args, **kwargs):
        error = failing(target, interpreter._getframe(1))
        if error is not None:
            raise OSError(error, os.strerror(error))
        return real(target, *args, **kwargs)

    monkeypatch.setattr(os, function, call)


@pytest.mark.parametrize("name", [DB_NAME, f"{DB_NAME}-wal"])
@pytest.mark.parametrize("error, logged", [(errno.EIO, "OSError, errno 5"), (errno.EACCES, "PermissionError, errno 13")])
def test_an_error_at_the_caller_s_look_at_the_database_s_or_the_log_s_name_is_could_not_be_checked(
        tmp_path, monkeypatch, caplog, name, error, logged):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    _failing_where(monkeypatch, "lstat", lambda target, caller: error if str(target).endswith(f"/{name}")
                   and caller.f_code.co_name == "database_problem" else None)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    assert data_folder.database_problem(folder)[0] == "unchecked"
    assert _log_line(caplog) == [f"the database in a chosen data folder could not be checked ({logged})"]


def test_a_link_at_the_log_s_name_is_unsafe_also_with_no_database(tmp_path):
    folder = tmp_path / "Research"
    folder.mkdir()
    (tmp_path / "elsewhere").write_bytes(b"a log of something else")
    os.symlink(tmp_path / "elsewhere", folder / f"{DB_NAME}-wal")
    with pytest.raises(desktop.UnsafeDataFolderError):
        data_folder.database_problem(folder)


def test_an_error_looking_at_the_database_s_name_as_its_path_is_resolved_is_raised(tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    _failing_where(monkeypatch, "lstat", lambda target, caller: errno.EIO if str(target).endswith(f"/{DB_NAME}")
                   and caller.f_globals.get("__name__") == "posixpath" else None)
    with pytest.raises(OSError) as raised:
        database.check_identity(folder / DB_NAME)
    assert raised.value.errno == errno.EIO


@pytest.mark.parametrize("size", [0, 1])
def test_a_log_that_opens_but_cannot_be_read_beside_a_database_of_one_byte_or_less_is_not_checked(
        tmp_path, monkeypatch, caplog, size):
    folder = tmp_path / "Research"
    an_empty_file_beside_a_log(folder)
    (folder / DB_NAME).write_bytes(b"\0" * size)
    real, read = os.pread, []

    def reading(fd, amount, offset):
        read.append((amount, offset))
        if len(read) == 2:  # the second read of the log fails
            raise OSError(errno.EIO, "Input/output error")
        return real(fd, 4096, offset)  # in pieces, so that there is a second read

    monkeypatch.setattr(os, "pread", reading)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    assert data_folder.database_problem(folder)[0] == "unchecked"
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (OSError, errno 5)"]


def test_every_byte_of_a_log_beside_a_database_of_one_byte_or_less_is_read_before_it_is_taken_for_stale(
        tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    an_empty_file_beside_a_log(folder)
    real, read = os.pread, []

    def reading(fd, amount, offset):
        found = real(fd, amount, offset)
        read.append((offset, len(found)))
        return found

    monkeypatch.setattr(os, "pread", reading)
    assert answer(folder / DB_NAME) is None
    assert sum(length for offset, length in read) == (folder / f"{DB_NAME}-wal").stat().st_size


def test_the_first_error_from_the_system_is_the_one_that_leaves_not_a_later_close_s(tmp_path, monkeypatch, caplog):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    calls = _open_failing(monkeypatch, errno.EACCES, None)
    real = database._ReadOnlyFile.xClose

    def closing(self):  # the database's close, as the connection ends, fails too
        real(self)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(database._ReadOnlyFile, "xClose", closing)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    assert data_folder.database_problem(folder)[0] == "unchecked" and len(calls) == 1
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (PermissionError, errno 13)"]
    assert not database.close_failed()


@pytest.mark.parametrize("first", ["pread", "fstat"])
def test_a_close_that_fails_after_an_earlier_error_from_the_system_does_not_replace_it(tmp_path, monkeypatch, caplog,
                                                                                       first):
    # Two failures in one check, on the log beside a file of one byte or less: its read (or its measure as it is
    # opened) fails, then its close fails too, having released its descriptor
    import fcntl
    folder = tmp_path / "Research"
    an_empty_file_beside_a_log(folder)
    real, real_close = getattr(os, first), os.close

    def the_log(fd):
        return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0].endswith(b"-wal")

    def failing(fd, *args):
        if the_log(fd):
            raise OSError(errno.EIO, "Input/output error")
        return real(fd, *args)

    def closing(fd):
        log = the_log(fd)
        real_close(fd)
        if log:
            raise OSError(errno.ENXIO, "Device not configured")

    descriptors = _descriptors()
    monkeypatch.setattr(os, first, failing)
    monkeypatch.setattr(os, "close", closing)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    assert data_folder.database_problem(folder)[0] == "unchecked"
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (OSError, errno 5)"]
    monkeypatch.undo()
    assert _descriptors() == descriptors


@pytest.mark.parametrize("order", ["the database's first read, then its close", "the log's close, then the database's"])
def test_the_first_error_from_the_system_leaves_also_inside_the_connection_s_making_or_its_closing(
        tmp_path, monkeypatch, caplog, order):
    # SQLite reads the database's header while the connection is being made, and closes both files in one close: the
    # later error arrives with the earlier one as its context
    import fcntl
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    real_pread, real_close, read = os.pread, os.close, []

    def named(fd):
        return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0]

    def reading(fd, amount, offset):
        if order.startswith("the database's") and named(fd).endswith(b".sqlite3") and not read:
            read.append(fd)
            raise OSError(errno.EIO, "Input/output error")
        return real_pread(fd, amount, offset)

    def closing(fd):  # the connection's closes only: its files' (xClose)
        name, connection = named(fd), sys._getframe(1).f_code.co_name == "xClose"
        real_close(fd)
        if connection and name.endswith(b"-wal"):
            raise OSError(errno.EIO, "Input/output error")
        if connection and name.endswith(b".sqlite3") and (read or order.startswith("the log's")):
            raise OSError(errno.ENXIO, "Device not configured")

    descriptors = _descriptors()
    monkeypatch.setattr(os, "pread", reading)
    with monkeypatch.context() as patched:
        patched.setattr(os, "close", closing)
        caplog.set_level("WARNING", logger=data_folder.log.name)
        assert data_folder.database_problem(folder)[0] == "unchecked"
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (OSError, errno 5)"]
    assert _descriptors() == descriptors


def test_a_link_at_the_database_s_name_is_unsafe_whatever_the_look_at_the_log_s_name_does(tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    this_versions_database(tmp_path / "elsewhere")
    folder.mkdir()
    os.symlink(tmp_path / "elsewhere" / DB_NAME, folder / DB_NAME)
    _failing_where(monkeypatch, "lstat", lambda target, caller: errno.EIO if str(target).endswith("-wal") else None)
    with pytest.raises(desktop.UnsafeDataFolderError):
        data_folder.database_problem(folder)


def test_a_fifo_at_the_database_s_name_is_answered_from_the_look_and_never_opened(tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    folder.mkdir()
    os.mkfifo(folder / DB_NAME)
    opened = opens_recorded(monkeypatch)
    found = in_time(lambda: data_folder.database_problem(folder))
    assert found == ("unchecked", "something that is not a database file has its name")
    assert [path for path, flags in opened if str(path).endswith(DB_NAME)] == []


def test_a_close_that_fails_after_sqlite_s_verdict_of_damage_is_could_not_be_checked(tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    real = database._ReadOnlyFile.xClose

    def closing(self):
        real(self)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(database._ReadOnlyFile, "xRead", lambda self, amount, offset: bytes(amount))  # damage
    monkeypatch.setattr(database._ReadOnlyFile, "xClose", closing)
    assert answer(folder / DB_NAME) == "unchecked"


# The sweep: every system call the check's own code makes on the two names and their descriptors, failed in turn


SWEPT = ("open", "lstat", "stat", "fstat", "pread", "close")
DECIDING = {("database_problem", DB_NAME), ("database_problem", f"{DB_NAME}-wal"), ("check_identity", f"{DB_NAME}-wal")}


class _Calls:
    """The calls (os.<SWEPT>) made on folder's database and log names and the descriptors opened from them,
    recorded as (function, name, the calling function), and whether each was made inside the read with a log
    (_read_with_log); the call numbered fail made to fail with error, an errno or an exception's type, and then, if
    then_a_close is an exception, the next close made to fail with it. A close made to fail releases its descriptor
    first, as Darwin's close does."""

    def __init__(self, folder, fail=None, error=None, then_a_close=None):
        self.names = {os.path.join(folder, DB_NAME): DB_NAME, os.path.join(folder, f"{DB_NAME}-wal"): f"{DB_NAME}-wal"}
        self.fail, self.error, self.made, self.inside, self.fds = fail, error, [], [], {}
        self.then_a_close, self.closes_failed = then_a_close, []

    def install(self, monkeypatch):
        import sys as interpreter
        for function in SWEPT:
            real = getattr(os, function)

            def call(target, *args, _function=function, _real=real, **kwargs):
                name = self.fds.get(target) if isinstance(target, int) else \
                    self.names.get(os.path.normpath(os.fspath(target)))
                if name is None:
                    return _real(target, *args, **kwargs)
                self.made.append((_function, name, interpreter._getframe(1).f_code.co_name))
                frame, inside = interpreter._getframe(1), False
                while frame is not None and not inside:
                    inside, frame = frame.f_code.co_name == "_read_with_log", frame.f_back
                self.inside.append(inside)
                if len(self.made) - 1 == self.fail:
                    if _function == "close":
                        _real(target)
                        del self.fds[target]
                    if isinstance(self.error, int):
                        raise OSError(self.error, os.strerror(self.error))
                    raise self.error
                if _function == "close" and self.then_a_close is not None and self.fail is not None \
                        and len(self.made) - 1 > self.fail and not self.closes_failed:
                    _real(target)
                    del self.fds[target]
                    self.closes_failed.append(name)
                    raise self.then_a_close
                found = _real(target, *args, **kwargs)
                if _function == "open":
                    self.fds[found] = name
                elif _function == "close":
                    del self.fds[target]
                return found

            monkeypatch.setattr(os, function, call)


def current_version_with_a_write_in_its_log(folder):
    made = folder.parent / "made"
    this_versions_database(made)
    writer = sqlite3.connect((made / DB_NAME).as_uri() + "?psow=1", uri=True)  # as a_newer_scholia_database_in_its_log
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("CREATE TABLE notes (text TEXT)")
    writer.commit()
    folder.mkdir(parents=True)
    for name in (DB_NAME, f"{DB_NAME}-wal"):
        shutil.copyfile(made / name, folder / name)  # copied while it is open, as a crash leaves them
    writer.close()


def a_file_that_is_not_a_database(folder):
    folder.mkdir(parents=True)
    (folder / DB_NAME).write_bytes(b"not a database " * 600)


SWEPT_STATES = [current_version_with_a_write_in_its_log, a_newer_scholia_database_in_its_log, this_versions_database,
                a_file_that_is_not_a_database, a_fifo_at_the_logs_name, an_empty_file_beside_a_log]


_READ = {("lstat", "", "database_problem"), ("lstat", "-wal", "database_problem"), ("lstat", "", "realpath"),
         ("open", "", "_open_read_only"), ("fstat", "", "_open_read_only"), ("close", "", "check_identity"),
         ("lstat", "-wal", "check_identity")}  # every check's: the caller's looks, the resolve, the first open, the log's
_WITH_THE_LOG = _READ | {("stat", "", "stat"), ("lstat", "-wal", "xAccess"), ("open", "-wal", "_open_read_only"),
                         ("fstat", "-wal", "_open_read_only"), ("open", "", "_open_read_only")} | {
    (call, name, caller) for name in ("", "-wal") for call, caller in (("fstat", "xFileSize"), ("pread", "xRead"),
                                                                      ("close", "xClose"))}
# What the sweep must record for each state: the number of calls, and each (call, the name after scholia.sqlite3,
# the calling function); so that a call that stops being recorded fails the test, not only shrinks the sweep
SWEPT_CALLS = {
    "current_version_with_a_write_in_its_log": (34, _WITH_THE_LOG),
    "a_newer_scholia_database_in_its_log": (32, _WITH_THE_LOG),
    "this_versions_database": (7, _READ),
    "a_file_that_is_not_a_database": (7, _READ),
    "a_fifo_at_the_logs_name": (7, _READ),
    "an_empty_file_beside_a_log": (13, _READ | {("stat", "", "stat"), ("open", "-wal", "_open_read_only"),
                                                ("fstat", "-wal", "_open_read_only"), ("pread", "-wal", "check_identity"),
                                                ("close", "-wal", "check_identity")}),
}
SWEPT_ERRORS = (errno.EIO, errno.EACCES, errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


def _problem(folder):
    found = data_folder.database_problem(folder)
    return found and found[0]


@pytest.mark.parametrize("left", SWEPT_STATES)
def test_one_failing_call_of_the_check_s_own_is_could_not_be_checked_with_that_call_s_error(tmp_path, monkeypatch,
                                                                                              caplog, left):
    folder = tmp_path / "Research"
    left(folder)
    alone = tmp_path / "alone"  # the database file without its log: what "no log" answers
    alone.mkdir()
    if (folder / DB_NAME).is_file():
        shutil.copyfile(folder / DB_NAME, alone / DB_NAME)
    baseline = _problem(folder)
    with monkeypatch.context() as patched:
        counted = _Calls(folder)
        counted.install(patched)
        assert _problem(folder) == baseline
    recorded = {(call, name[len(DB_NAME):], caller) for call, name, caller in counted.made}
    assert (len(counted.made), recorded) == SWEPT_CALLS[left.__name__]
    caplog.set_level("WARNING", logger=data_folder.log.name)
    wrong, cases = [], 0
    for fail in range(len(counted.made)):
        for error in SWEPT_ERRORS:
            cases += 1
            caplog.clear()
            descriptors = _descriptors()
            with monkeypatch.context() as patched:
                calls = _Calls(folder, fail, error)
                calls.install(patched)
                found = _problem(folder)
            function, name, caller = calls.made[fail]
            after = [made for made in calls.made[fail + 1:] if made[0] != "close"]
            if function == "lstat" and (caller, name) in DECIDING and error == errno.ENOENT:  # "not found" decides
                expected = None if (caller, name) == ("database_problem", DB_NAME) else \
                    baseline if caller == "database_problem" else _problem(alone)
                if found != expected:
                    wrong.append((calls.made[fail], error, found, expected))
                continue
            kind = type(OSError(error, "")).__name__
            line = [f"the database in a chosen data folder could not be checked ({kind}, errno {error})"]
            if found != "unchecked" or _log_line(caplog) != line or after or _descriptors() != descriptors \
                    or str(tmp_path) in caplog.text:
                wrong.append((calls.made[fail], error, found, _log_line(caplog), after))
    assert (cases, wrong) == (SWEPT_CALLS[left.__name__][0] * len(SWEPT_ERRORS), [])


# An error that is not the system's, and a check called while another error is handled


@pytest.mark.parametrize("left, function", [(an_empty_file_beside_a_log, "pread"),
                                            (a_one_byte_file_beside_a_log, "pread"),
                                            (this_versions_database, "fstat"), (this_versions_database, "lstat"),
                                            (a_newer_scholia_database_in_its_log, "pread")])
def test_an_error_that_is_not_the_system_s_is_could_not_be_checked_and_never_raised(tmp_path, monkeypatch, caplog,
                                                                                    left, function):
    import fcntl
    folder = tmp_path / "Research"
    left(folder)
    real, descriptors = getattr(os, function), _descriptors()

    def failing(target, *args, **kwargs):
        named = fcntl.fcntl(target, fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0].decode() \
            if isinstance(target, int) else os.fspath(target)
        if os.path.basename(named).startswith(DB_NAME):
            raise MemoryError
        return real(target, *args, **kwargs)

    caplog.set_level("WARNING", logger=data_folder.log.name)
    with monkeypatch.context() as patched:
        patched.setattr(os, function, failing)
        assert _problem(folder) == "unchecked"
    inside_the_read_with_a_log = left is a_newer_scholia_database_in_its_log  # there the check itself answers it
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (" + (
        "OSError, errno 5" if inside_the_read_with_a_log else "MemoryError, errno None") + ")"]
    assert _descriptors() == descriptors and str(tmp_path) not in caplog.text


@pytest.mark.parametrize("left", SWEPT_STATES)
def test_an_error_that_is_not_the_system_s_at_any_call_of_the_check_s_own_is_could_not_be_checked(tmp_path,
                                                                                                   monkeypatch, caplog,
                                                                                                   left):
    # MemoryError at each call of the sweep in turn: outside the read with a log it is answered at database_problem,
    # logged by its type; inside it the check answers it itself, as an error of its own code (OSError, errno 5)
    folder = tmp_path / "Research"
    left(folder)
    with monkeypatch.context() as patched:
        counted = _Calls(folder)
        counted.install(patched)
        _problem(folder)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    wrong = []
    for fail in range(len(counted.made)):
        caplog.clear()
        descriptors = _descriptors()
        with monkeypatch.context() as patched:
            calls = _Calls(folder, fail, MemoryError)
            calls.install(patched)
            found = _problem(folder)
        logged = "OSError, errno 5" if calls.inside[fail] else "MemoryError, errno None"
        after = [made for made in calls.made[fail + 1:] if made[0] != "close"]
        if found != "unchecked" or _log_line(caplog) != [
                f"the database in a chosen data folder could not be checked ({logged})"] or after \
                or _descriptors() != descriptors:
            wrong.append((calls.made[fail], found, _log_line(caplog), after))
    assert (len(counted.made), wrong) == (SWEPT_CALLS[left.__name__][0], [])


def test_what_is_not_an_error_passes_through_the_check(tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    this_versions_database(folder)
    descriptors = _descriptors()
    with monkeypatch.context() as patched:
        calls = _Calls(folder, 3, KeyboardInterrupt)  # the first open's measure
        calls.install(patched)
        with pytest.raises(KeyboardInterrupt):
            data_folder.database_problem(folder)
    assert calls.made[3][:2] == ("fstat", DB_NAME) and _descriptors() == descriptors


@pytest.mark.parametrize("then_a_close", [False, True])
def test_an_error_the_caller_is_handling_is_never_taken_for_the_check_s_own(tmp_path, monkeypatch, caplog,
                                                                            then_a_close):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    real_open, real_close, opened, closed = os.open, os.close, [], []

    def opening(path, *args, **kwargs):
        if os.fspath(path).endswith(DB_NAME):
            opened.append(path)
            if len(opened) == 2:  # the second open of the database: the read-only files', inside the connection
                raise OSError(errno.EACCES, os.strerror(errno.EACCES))
        return real_open(path, *args, **kwargs)

    def closing(fd):
        real_close(fd)
        if then_a_close and len(opened) >= 2 and not closed:
            closed.append(fd)
            raise OSError(errno.EIO, os.strerror(errno.EIO))

    caplog.set_level("WARNING", logger=data_folder.log.name)
    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "close", closing)
    try:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    except OSError:  # as a caller that checks a folder while it handles an error of its own
        assert _problem(folder) == "unchecked"
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (PermissionError, errno 13)"]


def _checked_while_handling(handling, folder):
    """_problem(folder), called inside the handlers that handling names: an OSError, an OSError inside the handler of
    another, or an error that is not an OSError."""
    try:
        raise ValueError("a caller's own") if handling == "a ValueError" else OSError(errno.ENOSPC, "No space")
    except (OSError, ValueError):
        if handling != "nested OSErrors":
            return _problem(folder)
        try:
            raise OSError(errno.ENXIO, "Device not configured")
        except OSError:
            return _problem(folder)


@pytest.mark.parametrize("handling", ["an OSError", "nested OSErrors", "a ValueError"])
@pytest.mark.parametrize("then_a_close", [False, True])
def test_a_failure_of_the_check_s_own_is_the_one_logged_whatever_the_caller_is_handling(tmp_path, monkeypatch, caplog,
                                                                                        handling, then_a_close):
    # The log's open refused inside the read with a log; then, or not, the database's close fails as well
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    calls = _open_failing(monkeypatch, errno.EACCES, None)
    if then_a_close:
        real = database._ReadOnlyFile.xClose

        def closing(self):
            real(self)
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(database._ReadOnlyFile, "xClose", closing)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    descriptors = _descriptors()
    assert _checked_while_handling(handling, folder) == "unchecked" and len(calls) == 1
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (PermissionError, errno 13)"]
    assert _descriptors() == descriptors


# What is not an error leaves, also when a clean-up fails after it


@pytest.mark.parametrize("leaving", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("clean_up", [ValueError("a clean-up's own"), OSError(errno.EIO, "Input/output error")])
def test_an_interrupt_or_an_exit_leaves_also_when_the_clean_up_after_it_fails(tmp_path, monkeypatch, leaving,
                                                                               clean_up):
    # At the first measure of the database's descriptor; the close that cleans it up then fails, having released it
    folder = tmp_path / "Research"
    this_versions_database(folder)
    descriptors = _descriptors()
    with monkeypatch.context() as patched:
        calls = _Calls(folder, 3, leaving, clean_up)
        calls.install(patched)
        with pytest.raises(leaving):
            data_folder.database_problem(folder)
    assert calls.made[3][:2] == ("fstat", DB_NAME) and calls.closes_failed == [DB_NAME]
    assert _descriptors() == descriptors


@pytest.mark.parametrize("left", SWEPT_STATES)
def test_an_interrupt_at_any_call_of_the_check_s_own_leaves_also_when_the_clean_up_after_it_fails(tmp_path,
                                                                                                   monkeypatch, left):
    folder = tmp_path / "Research"
    left(folder)
    with monkeypatch.context() as patched:
        counted = _Calls(folder)
        counted.install(patched)
        _problem(folder)
    wrong, failed_closes = [], 0
    for fail in range(len(counted.made)):
        for clean_up in (OSError(errno.EIO, "Input/output error"), ValueError("a clean-up's own")):
            descriptors = _descriptors()
            with monkeypatch.context() as patched:
                calls = _Calls(folder, fail, KeyboardInterrupt, clean_up)
                calls.install(patched)
                try:
                    found = _problem(folder)
                except KeyboardInterrupt:
                    found = "the interrupt"
                except BaseException as error:
                    found = repr(error)
            failed_closes += len(calls.closes_failed)
            if found != "the interrupt" or _descriptors() != descriptors:
                wrong.append((counted.made[fail], repr(clean_up), found))
    assert (len(counted.made), wrong) == (SWEPT_CALLS[left.__name__][0], [])
    assert failed_closes  # in every state a close follows some of its calls, and failed there


@pytest.mark.parametrize("clean_up", [ValueError("a clean-up's own"), OSError(errno.EIO, "Input/output error")])
def test_an_interrupt_in_the_read_with_no_log_leaves_also_when_its_close_fails(tmp_path, monkeypatch, clean_up):
    # The standard library's read, with no log: its connection is closed through close_connection
    folder = tmp_path / "Research"
    this_versions_database(folder)
    real = database.close_connection

    def interrupted(conn, latest):
        raise KeyboardInterrupt

    def closing(conn):
        real(conn)
        raise clean_up

    monkeypatch.setattr(database, "_usable_state", interrupted)
    monkeypatch.setattr(database, "close_connection", closing)
    with pytest.raises(KeyboardInterrupt):
        data_folder.database_problem(folder)


def test_an_exit_the_caller_is_handling_is_never_taken_for_one_of_the_check_s_own(tmp_path, monkeypatch, caplog):
    # A check called while its caller handles an exit: a failure inside the read with a log is answered, and the
    # caller's exit is not raised from the check
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    _open_failing(monkeypatch, errno.EACCES, None)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    try:
        raise SystemExit(0)
    except SystemExit:
        try:
            found = _problem(folder)
        except BaseException as error:
            found = repr(error)
    assert found == "unchecked"
    assert _log_line(caplog) == ["the database in a chosen data folder could not be checked (PermissionError, errno 13)"]
