"""The check of a chosen data folder's database (backend/db/database.py check_identity, through
backend/data_folder.py database_problem). It reads a write-ahead log left beside the database in place, through its
own read-only files, and copies nothing.

- A launch killed inside the check leaves no copy of the database anywhere, and the next launch opens the folder.
- The check, run where the first attempted file write kills the process, still answers: it copies nothing by any means.
- For each state a crash or another program can leave beside the database, the check answers as it did when it read a
  copy, within a time limit, and changes nothing: no name, byte, mode, link count or time, and nothing made elsewhere.
- A failure inside the read-only files is answered as "could not be checked" or "damaged", never as another error, and
  a read a running instance wrote under is made again on a fresh connection.

Every child's temporary folder (TMPDIR), and this process's where the check runs here, is one the test owns, so the
system's own temporary folder is never used.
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
from test_data_folder import _window, a_newer_scholia_database_in_its_log, apfs

ROOT = Path(__file__).resolve().parents[1]
MARKER = "Night shift interviews, ward 7"  # a project's name: what a copy of the database would hold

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


def test_a_launch_killed_while_it_checks_a_chosen_folders_database_leaves_no_copy_of_it_outside_that_folder(
        tmp_path, monkeypatch):
    # One kill point: nothing is copied, so there is no copying to kill (no copy by any means: the sandbox test below)
    monkeypatch.setattr(data_folder, "file_system_type", apfs)
    default, data, temporary = tmp_path / "default", tmp_path / "Research", tmp_path / "temporary"
    temporary.mkdir()
    data_folder.choose(default, str(data))  # chosen while empty
    run_child(default, data, temporary, "crash")
    assert (data / f"{DB_NAME}-wal").stat().st_size > 0  # the crash left its log beside the database
    before = tree(data)

    run_child(default, data, temporary, "launch")  # the next launch, killed inside the check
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
    file's bytes or a link's target."""
    found = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        content = path.read_bytes() if stat.S_ISREG(info.st_mode) else \
            os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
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
def test_the_check_answers_what_is_left_beside_the_database_and_changes_nothing_anywhere(tmp_path, monkeypatch,
                                                                                         left, expected):
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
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
    layer, asked = database._READ_ONLY_FILES, apsw.SQLITE_OPEN_READWRITE | apsw.SQLITE_OPEN_CREATE
    before, descriptors = snapshot(tmp_path), _descriptors()

    there = {name: layer.xAccess(str(folder / name), apsw.SQLITE_ACCESS_EXISTS)
             for name in (DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-journal", "fifo", "inside", "link", "missing")}
    assert there == {DB_NAME: True, f"{DB_NAME}-wal": False, f"{DB_NAME}-journal": False, "fifo": False,
                     "inside": False, "link": False, "missing": False}  # only a regular file with bytes, no journal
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

    refused = [(None, apsw.SQLITE_OPEN_MAIN_DB), (str(folder / "temp"), apsw.SQLITE_OPEN_TEMP_DB),
               (str(folder / DB_NAME), apsw.SQLITE_OPEN_MAIN_DB | apsw.SQLITE_OPEN_DELETEONCLOSE),
               (str(folder / f"{DB_NAME}-journal"), apsw.SQLITE_OPEN_MAIN_JOURNAL),  # never read: as the copy was
               (str(folder / "missing-wal"), apsw.SQLITE_OPEN_WAL),  # never made
               (str(folder / "fifo"), apsw.SQLITE_OPEN_WAL),  # never waited on
               (str(folder / "inside"), apsw.SQLITE_OPEN_WAL), (str(folder / "link"), apsw.SQLITE_OPEN_MAIN_DB)]
    for name, kind in refused:
        assert isinstance(in_time(lambda: layer.xOpen(name, [kind | asked, 0])), apsw.CantOpenError), name
    with pytest.raises(apsw.ReadOnlyError):
        layer.xDelete(str(log), False)
    assert snapshot(tmp_path) == before and _descriptors() == descriptors  # changed nothing, left nothing open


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
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(folder.parent)})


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


@pytest.mark.parametrize("read, problem, logged", [
    ("raises", "unchecked", "OSError, errno 6"),  # an error of the file's own call keeps its type and errno
    ("returns_text", "unchecked", "OSError, errno 5"),  # a wrong return type: TypeError
    ("returns_zeros", None, None),  # damage: accepted, and the app offers a restore there
])
def test_a_failure_inside_the_check_s_own_files_is_answered_and_never_raised(tmp_path, monkeypatch, caplog, read,
                                                                             problem, logged):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)

    def reading(self, amount, offset):
        if read == "raises":
            raise OSError(errno.ENXIO, "Device not configured")
        return "text" if read == "returns_text" else bytes(amount)

    monkeypatch.setattr(database._ReadOnlyFile, "xRead", reading)
    caplog.set_level("WARNING", logger=data_folder.log.name)
    found = data_folder.database_problem(folder)
    assert (found and found[0]) == problem
    assert _logged(caplog) == ([f"the database in a chosen data folder could not be checked ({logged})"]
                               if logged else [])
    assert str(tmp_path) not in caplog.text


@pytest.mark.parametrize("raised, reads, problem", [
    ([apsw.CorruptError], 2, "newer"),  # mixed once by a running instance, then read whole
    ([apsw.CorruptError] * 3, 3, None),  # damaged at each of three reads: accepted as damaged
    ([apsw.IOError] * 3, 3, "unchecked"),
])
def test_a_read_a_running_instance_wrote_under_is_made_again_on_a_fresh_connection(tmp_path, monkeypatch, raised,
                                                                                   reads, problem):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    real, connections = database._usable_state, []

    def mixed(conn, latest):
        connections.append(conn)
        if raised:
            raise raised.pop(0)("as a read a checkpoint wrote under gives")
        return real(conn, latest)

    monkeypatch.setattr(database, "_usable_state", mixed)
    found = data_folder.database_problem(folder)
    assert (found and found[0]) == problem
    assert len(connections) == reads and len(set(map(id, connections))) == reads  # a new connection for each read


def test_no_connection_hook_runs_before_the_check_s_exclusive_locking():
    # APSW runs its connection hooks inside the connection's constructor, before the check can make its reads keep the
    # log's index in memory; a hook installed in the app would refuse every check (and change the search index's)
    import backend.app  # noqa: F401
    assert apsw.connection_hooks == []


RELOADED = r"""
import importlib, sys
import apsw
from backend.db import database

held = apsw.Connection(sys.argv[1], flags=apsw.SQLITE_OPEN_READONLY, vfs=database.READ_ONLY_VFS)  # open meanwhile
importlib.reload(database)
importlib.reload(database)
try:
    database.check_identity(sys.argv[1])
except database.NewerDatabaseError:
    print(apsw.vfs_names().count(database.READ_ONLY_VFS), "newer")
"""


def test_the_check_s_file_layer_is_registered_once_and_serves_checks_at_once(tmp_path, monkeypatch):
    folder = tmp_path / "Research"
    a_newer_scholia_database_in_its_log(folder)
    with allow_subprocess(sys.executable):  # a reload is made in a child: here it would replace the error classes
        child = subprocess.run([sys.executable, "-c", RELOADED, str(folder / DB_NAME)], cwd=ROOT, capture_output=True,
                               timeout=60, env={**os.environ, "TMPDIR": str(tmp_path)})
    assert child.stdout.decode().split() == ["1", "newer"], child.stderr.decode()[-2000:]
    assert apsw.vfs_names().count(database.READ_ONLY_VFS) == 1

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


def _read_only_files_opened_while_reading(monkeypatch, folder):
    """Record, while the check reads, the descriptors this process has open on files in folder: (name, access mode)."""
    import fcntl
    real, opened = database._usable_state, []

    def reading(conn, latest):
        try:
            return real(conn, latest)
        finally:  # the log is opened by the read
            for fd in os.listdir("/dev/fd"):
                try:
                    named = fcntl.fcntl(int(fd), fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0].decode()
                    access = fcntl.fcntl(int(fd), fcntl.F_GETFL) & os.O_ACCMODE
                except OSError:  # the listing's own descriptor, closed by now
                    continue
                if Path(named).is_relative_to(os.path.realpath(folder)):
                    opened.append((Path(named).name, access))

    monkeypatch.setattr(database, "_usable_state", reading)
    return opened


HOLDER = r"""
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA wal_autocheckpoint = 0")
conn.execute("PRAGMA user_version = 999")
conn.execute("BEGIN IMMEDIATE")  # a write in progress: its locks held, in the database and its shared-memory index
conn.execute("PRAGMA user_version = 1000")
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
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={**os.environ, "TMPDIR": str(tmp_path)})
    try:
        assert holder.stdout.readline() == b"held\n"
        assert (folder / f"{DB_NAME}-shm").exists()  # the writer's shared-memory index, in use
        opened = _read_only_files_opened_while_reading(monkeypatch, folder)
        assert in_time(lambda: answer(folder / DB_NAME)) == "newer"  # its committed 999; the write in progress unseen
        # Its own files only, read-only: the index the writer uses is neither opened nor locked by the check
        assert sorted(opened) == [(DB_NAME, os.O_RDONLY), (f"{DB_NAME}-wal", os.O_RDONLY)]
        holder.stdin.write(b"commit\n")
        holder.stdin.flush()
        assert holder.stdout.readline() == b"ok\n"  # the writer was not disturbed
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
    assert found == "unchecked" and _descriptors() == descriptors  # at each of the three reads, nothing left open


def test_a_database_path_over_512_bytes_beside_a_log_is_not_checked_and_a_launch_cannot_open_it_either(tmp_path):
    # A known limit: SQLite's file layers take paths of up to 512 bytes. The copy the check once read had a short path
    # in the temporary folder, so such a database was accepted; Python's sqlite3, which the app opens it with, refuses
    # it as well, so no launch could open it.
    source, folder = tmp_path / "source", tmp_path / ("a" * 200) / ("b" * 200)
    this_versions_database(source)
    writer = sqlite3.connect(source / DB_NAME)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("CREATE TABLE notes (text TEXT)")  # this version's database, with a write left in its log
    writer.commit()
    folder.mkdir(parents=True)
    for name in (DB_NAME, f"{DB_NAME}-wal"):
        shutil.copyfile(source / name, folder / name)  # copied while it is open, as a crash leaves them
    writer.close()
    path = (folder / DB_NAME).resolve()
    assert len(os.fsencode(path)) > 512
    before = snapshot(tmp_path)
    assert answer(path) == "unchecked"
    assert snapshot(tmp_path) == before
    with pytest.raises(sqlite3.OperationalError, match="unable to open database file"):
        sqlite3.connect(path).execute("SELECT 1 FROM sqlite_schema").fetchall()
