"""Backups, restore and project export: the API under Settings, then Advanced.

Automatic backups (backend.db.database) are taken at launch, while the app is idle
(once a day, checked every IDLE_CHECK_SECONDS when no run is at work), and before a
bulk deletion (backup_before_deletion). purge() takes them out of deleted data's way.
Full backups and project exports are zip files in a folder the researcher chose,
written by background runs (`register`): the request checks what it can and answers with the
run's id, and the run's progress, Cancel and result show in the background-run list. Each is
written under a temporary name of its run's and renamed when complete; the launch that finds the run
unfinished removes that name (_remove_temporary). One that holds a Private
or Local only project is AES-encrypted with the researcher's passphrase (pyzipper)
and refused without one; others are plain zip files. Neither holds a stored key, the
logs or the lock file, and every config.toml in them keeps only the settings the app
knows, without comments (settings.known_only), so nothing typed into it by hand leaves.
A restore stops running work, waits out every other request, saves a safety copy, puts
a backup's database and settings files in place, reopens the database and starts the
harness again in the same process, then reports referenced content files that are
missing. Every one of these is audited, a restore finished at launch after a crash too.

Database and file work runs off the event loop.
"""

import asyncio
import collections
import contextlib
import errno
import fcntl
import hashlib
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import stat
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from backend import whole_json as json
from backend.json_answer import WholeJSONResponse
from backend import APP_VERSION, budgets, i18n
from backend.db import (DB_NAME, BackupBusyError, Database, DatabaseCloseError, DatabaseClosedError,
                        DatabaseDamagedError, ForeignDatabaseError, NewerDatabaseError, close_failed, utc_now)
from backend.db.database import KINDS, RESTORING, SETTINGS_FILES, STAGING, _fsync, _generations, _mkdir_private, \
    _open_checked, _restoring, _stamp_of, closing_connection, list_generations
from backend.db.content import IDLE_AFTER
from backend.db.migrations import MIGRATIONS
from backend.runs import RunOutcome, _event, _through
from backend.settings import known_only, write_private

log = logging.getLogger(__name__)

IDLE_CHECK_SECONDS = 600
SENSITIVE = ("private", "local_only")  # a backup or export holding such a project is encrypted
# Under backups/: damaged databases a restore moved aside. Nothing removes one on its own; only the
# researcher's "Delete everywhere including backups" does (purge), as a deletion reaches every copy.
DAMAGED = "damaged"
_CHUNK = 1 << 20
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
# What a backup may hold; anything else in a backup file refuses it.
_BACKUP_ENTRY = re.compile(
    rf"{re.escape(DB_NAME)}|backup\.json|config\.toml|AGENTS\.md|projects/{_UUID}/(config\.toml|AGENTS\.md)"
    r"|content/([0-9a-f]{2})/\2[0-9a-f]{62}")


class BackupError(Exception):
    """A refused or failed request: status, a stable code the interface translates, and an English message."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class _Route(APIRoute):
    """Answers a BackupError as the app answers its own errors: {"code", "message"}."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except BackupError as error:
                return WholeJSONResponse({"code": error.code, "message": error.message}, status_code=error.status)
        return handle


# What a limited app (a damaged database, or a restore neither finished nor undone) and a restore in
# progress leave served (see Gate): health, the backups list and restore.
LIMITED = {("GET", "/api/health"), ("GET", "/api/backups"), ("POST", "/api/backups/restore")}


class Writers:
    """What a restore waits out: every API request but LIMITED is inside it, shared; a restore
    takes it alone. A waiting restore goes first, so new requests queue behind it."""

    def __init__(self):
        self._changed = asyncio.Condition()
        self._shared = 0
        self._alone = False
        self._waiting = 0

    @contextlib.asynccontextmanager
    async def shared(self):
        async with self._changed:
            await self._changed.wait_for(lambda: not self._alone and not self._waiting)
            self._shared += 1
        try:
            yield
        finally:
            self._shared -= 1  # at once, so a cancellation below cannot keep the slot
            if self._waiting:  # only a waiting restore waits for the slots; otherwise a request ends at once
                await asyncio.shield(self._notify())

    async def _notify(self):
        async with self._changed:
            self._changed.notify_all()

    @contextlib.asynccontextmanager
    async def alone(self):
        async with self._changed:
            self._waiting += 1
            try:
                await self._changed.wait_for(lambda: not self._alone and not self._shared)
            finally:
                self._waiting -= 1
                self._changed.notify_all()  # one that leaves without entering (cancelled) lets the queue on
            self._alone = True
        try:
            yield
        finally:
            self._alone = False
            await asyncio.shield(self._notify())


def _limit(state, code, reason):
    """Put the app in the limited state: only LIMITED is served (see Gate), and health says why."""
    state["damaged"], state["damaged_code"] = reason, code


def limited(state):
    """(code, why) when only LIMITED is served, else None: the app was limited (_limit), or the
    database it runs on found itself damaged since it opened (the full check of a backup, at
    launch, while idle or asked for), which stops its writes. A close that failed in this process
    (close_failed) outranks them all: restart_required, until the app is opened again."""
    if close_failed():
        return "restart_required", "A close failed in this process; open Scholia again"
    if "damaged" in state:
        return state.get("damaged_code", "database_damaged"), state["damaged"]
    db = state.get("db")
    if db is not None and db.damaged is not None:
        return "database_damaged", "A check found the database damaged; restore a backup"
    return None


class Gate:
    """Every API request passes it (pure ASGI, so streamed responses pass through untouched).

    Only LIMITED is served while the app is limited (see limited: a database damaged at startup or
    found damaged since, or a restore that could neither be finished nor undone; 503 with its code)
    and while a restore runs (state["restoring"]; 503 restoring): nothing else reads or writes then,
    GET routes that write an audit row and turn admissions included. Every other request runs
    inside state["writers"] shared, so a restore, once it has stopped admissions, waits until none
    is left before it copies or swaps anything; the state is checked again once a request is
    inside, since it may have changed while the request waited."""

    def __init__(self, app, state):
        self.app, self.state = app, state

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or not scope["path"].startswith("/api/")
                or (scope["method"], scope["path"]) in LIMITED):
            return await self.app(scope, receive, send)
        writers = self.state.get("writers")
        if (refused := self._refused()) is not None or writers is None:
            return await (refused or self.app)(scope, receive, send)
        async with writers.shared():
            return await (self._refused() or self.app)(scope, receive, send)

    def _refused(self):
        if (why := limited(self.state)) is not None:
            return WholeJSONResponse({"code": why[0], "message": "Scholia can only restore a backup now"}, status_code=503)
        if self.state.get("restoring"):
            return WholeJSONResponse({"code": "restoring", "message": "A backup is being restored"}, status_code=503)
        return None


class FullBackup(BaseModel):
    destination: str = Field(min_length=1, max_length=4096)  # an absolute path to a folder
    passphrase: str | None = Field(default=None, max_length=1024)


class Restore(BaseModel):
    generation: str | None = Field(default=None, max_length=100)  # an automatic backup's id, as listed
    file: str | None = Field(default=None, min_length=1, max_length=4096)  # or a full backup file
    passphrase: str | None = Field(default=None, max_length=1024)


class Export(BaseModel):
    destination: str = Field(min_length=1, max_length=4096)
    passphrase: str | None = Field(default=None, max_length=1024)
    language: Literal[i18n.LANGUAGES] = "en"  # the interface's, for the headings the export writes
    memory: bool = True  # S1-21a: the project's memory records, unless the researcher leaves them out (T31:102)


@contextlib.asynccontextmanager
async def lifespan(app):
    """Inside the app's own lifespan: clear what a crash left in staging, back up while idle, and
    at closing close the database and harness a restore opened (the app closes the ones it did)."""
    state = app.state.scholia
    state["backups_lock"] = asyncio.Lock()  # one backup, restore or export at a time
    state["restore_lock"] = asyncio.Lock()  # one restore at a time
    state["archives"] = Archives()
    state["writers"] = Writers()  # see Gate
    opened = state.get("db"), state.get("harness")
    if not (await asyncio.to_thread(_replay_pending, state["data_dir"]))[0]:  # else a restore is still to be finished
        await asyncio.to_thread(_empty_staging, state["data_dir"] / "backups")
    idle = asyncio.create_task(_idle_backups(state))
    collector = asyncio.create_task(_collect_content(state))  # S1-19b follow-up (T8)
    try:
        yield
    finally:
        for task in (collector, idle):  # both ended, a pass in a worker thread included, before anything closes
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if (state.get("db"), state.get("harness")) != opened:
            if state.get("harness") is not None:
                await state["harness"].shutdown()
            if state.get("db") is not None:
                try:
                    await asyncio.to_thread(state["db"].close)
                except DatabaseCloseError:  # logged by the close; close_failed() holds, and the next open purges the index
                    pass


router = APIRouter(lifespan=lifespan, route_class=_Route)


COLLECT_SECONDS = IDLE_AFTER.total_seconds()  # how often the content store is collected while the app runs


async def _collect_content(state):
    """Collect the content store at launch and every COLLECT_SECONDS, in a worker thread, not only after a
    deletion: a request body stored before its dispatch and left unlinked (its paper deleted between the store
    and the link, or the attempt never sent; backend/runs.py) goes once idle. What is held is kept however old
    (ContentStore.hold: a file whose record has not committed yet, a file a backup or reading has listed). Inside
    state["writers"], as a request is, so a restore waits for it; skipped while the app is limited or restoring,
    or its database closed. Started and stopped by this module's lifespan, so it has ended before any database
    closes. A failure is logged and the next pass tries again."""
    while True:
        async with state["writers"].shared():
            content = state.get("content")
            if (content is not None and not content.db.closed and not state.get("restoring")
                    and limited(state) is None):
                try:
                    await _to_end(asyncio.to_thread(content.collect_garbage))
                except Exception as error:
                    log.warning("content collection failed (%s)", type(error).__name__)
        await asyncio.sleep(COLLECT_SECONDS)


async def _idle_backups(state):
    """While the app stays open, take the day's backup at a check that finds no run at work. A run
    waiting on its question (a Local only lookup's confirmation) is not at work: it writes nothing
    while it waits, and an unanswered question would otherwise hold the backup off for as long as
    the app stays open."""
    while True:
        await asyncio.sleep(IDLE_CHECK_SECONDS)
        async with state["backups_lock"]:
            db, harness = state.get("db"), state.get("harness")
            if db is None or harness is None:
                continue
            held = set(harness.registry.runs)
            try:
                asking = await asyncio.to_thread(db.read, lambda conn: {run for (run,) in conn.execute(
                    "SELECT id FROM runs WHERE status = 'running' AND waiting = 'ask'")}) if held else set()
            except Exception:  # the next check reads again
                continue
            if held - asking:
                continue
            try:
                await asyncio.to_thread(db.backup_if_due)
            except Exception as error:  # the next check tries again
                log.warning("the idle backup failed (%s)", type(error).__name__)


async def _to_end(awaitable):
    """Await to its end; a cancellation is raised after it (see backend.app._to_end)."""
    result, cancelled = await _through(awaitable)
    if cancelled:
        raise asyncio.CancelledError()
    return result


def _db(state) -> Database:
    db = state.get("db")
    if db is None or db.closed:
        raise BackupError(503, "database_unavailable", "The database is not open")
    return db


# For the deletion endpoints


def backup_before_deletion(db):
    """The automatic backup before a bulk deletion (a project), whatever the day's backup did.
    Raises when it fails, so the deletion does not go ahead without it."""
    return db.backup()


def purge(db, project_id, deleted):
    """"Delete everywhere including backups", after the deletion committed: a fresh automatic backup,
    then no older one, no damaged copy a restore moved aside and nothing left in staging that no
    restore still to be finished needs (see _purge_staging), audited. deleted says what was deleted
    ({"kind", "object_id"}). Returns {"purged_backups": how many backups and copies were deleted},
    with "staging_left": True when something in staging could not be removed. A failed backup
    deletes nothing and raises. The caller orders it with restores (see backups_lock)."""
    generation, removed = db.purge_backups()
    copies = sorted((db.backups_dir / DAMAGED).glob("*")) if (db.backups_dir / DAMAGED).is_dir() else []
    for copy in copies:
        _remove(copy)
    staged, left = _purge_staging(db.data_dir)
    db.write(lambda conn: conn.execute(
        "INSERT INTO audit_log (event, project_id, data) VALUES ('backup_purge', ?, ?)",
        (project_id, json.dumps({**deleted, "kept": f"daily/{generation.name}", "deleted_backups": removed,
                                 "deleted_damaged_copies": len(copies), "deleted_staging": staged,
                                 "staging_left": left}))))
    return {"purged_backups": removed + len(copies) + staged, **({"staging_left": True} if left else {})}


def _purge_staging(data_dir):
    """Remove the staging folders, copies of an earlier state that a failed clean-up left, when no restore is still to
    be replayed or undone. While one is (a journal that is unfinished, or cannot be read), nothing in staging is
    removed: what it and the earlier journals it keeps need is not picked out by the names they give. Returns
    (removed, left): left counts those that could not be removed, or were kept for an unfinished journal."""
    root = data_dir / "backups" / STAGING
    folders = sorted(root.iterdir()) if root.is_dir() else []
    if _replay_pending(data_dir)[0]:
        return 0, len(folders)
    removed = left = 0
    for folder in folders:
        try:
            _remove(folder)
            removed += 1
        except OSError as error:
            log.warning("a purge could not remove a copy in staging (%s)", type(error).__name__)
            left += 1
    return removed, left


# Listing


@router.get("/api/backups")
async def list_backups(request: Request):
    state = request.app.state.scholia
    listed = await asyncio.to_thread(list_generations, state["data_dir"])
    return {"backups": [{
        "id": f"{generation['kind']}/{generation['name']}", "kind": generation["kind"], "time": generation["time"],
        "app_version": generation["app_version"], "schema_version": generation["schema_version"],
        "size": generation["size"],
    } for generation in listed]}


@router.post("/api/backups")
async def back_up_now(request: Request):
    """An automatic backup now ("Back up now"), whatever the day's backup did."""
    state = request.app.state.scholia
    async with state["backups_lock"]:
        db = _db(state)
        with _backup_errors():
            generation = await _to_end(asyncio.to_thread(db.backup))
    return {"ok": True, "id": f"daily/{generation.name}"}


_FULL = (errno.ENOSPC, errno.EDQUOT)


@contextlib.contextmanager
def _file_errors(status, code, message, denied=None):
    """A file system failure as (status, code, message), logged by kind only, never with its path.
    A full disk is disk_full; a refused access is denied, (status, code, message), when given.
    SQLite's own full-disk and I/O errors count too."""
    try:
        yield
    except OSError as error:
        log.warning("a backup, restore or export failed on a file (%s, errno %s)", type(error).__name__, error.errno)
        if error.errno in _FULL:
            raise BackupError(507, "disk_full", "The disk is full") from None
        if denied and error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise BackupError(*denied) from None
        raise BackupError(status, code, message) from None
    except sqlite3.OperationalError as error:
        kind = (error.sqlite_errorcode or 0) & 0xFF
        if kind not in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR):
            raise
        log.warning("a backup, restore or export failed on the database (%s)", error.sqlite_errorname)
        if kind == sqlite3.SQLITE_FULL:
            raise BackupError(507, "disk_full", "The disk is full") from None
        raise BackupError(status, code, message) from None


def _written():
    """The file errors of a full backup or export, which write to the researcher's folder."""
    return _file_errors(500, "write_failed", "The file could not be written",
                        denied=(400, "destination_not_writable", "Scholia cannot write to that folder"))


@contextlib.contextmanager
def _backup_errors():
    """A backup's failures, as the interface reads them."""
    with _file_errors(500, "backup_failed", "The backup could not be written"):
        try:
            yield
        except DatabaseDamagedError:
            raise BackupError(409, "database_damaged", "The database failed its check; restore a backup") from None
        except BackupBusyError:
            raise BackupError(409, "backup_busy", "Settings kept changing during the backup; try again") from None
        except DatabaseClosedError:
            raise BackupError(503, "closing", "The app is closing") from None


class _Stopped(Exception):
    """An archive's write refused: a project it holds is being made stricter."""


class _Archive:
    """One full backup or project export being written without a passphrase (see Archives)."""

    def __init__(self, projects, stopped):
        self.projects, self.stopped, self.lock = projects, stopped, threading.Lock()

    def holds(self, project_id):
        return self.projects is None or project_id in self.projects

    @contextlib.contextmanager
    def writing(self):
        """Hold it for one write to its destination, refused (_Stopped) once it is stopped."""
        with self.lock:
            if self.stopped:
                raise _Stopped()
            yield


class Archives:
    """The full backups and project exports being written without a passphrase. Making a project
    stricter applies at once (ticket 14), and a file holding a Private or Local only project is
    encrypted (ticket 16), so such an archive must write nothing more once a change that makes a
    project it holds stricter, or moves data out of it, has committed.

    The change waits in stricter() until each of them can no longer write: every write one makes
    to its destination (each at most _CHUNK bytes, the file unbuffered, the zip's closing records
    and its naming included) holds its lock and is refused once it is stopped, and stopping takes
    that lock. The wait is in a worker thread, outside any database transaction. Meanwhile the
    change is pending, so an archive registered then starts stopped; one registered after it
    reads what it committed."""

    def __init__(self):
        self._lock, self._writing, self._pending = threading.Lock(), set(), collections.Counter()

    @contextlib.contextmanager
    def watching(self, projects):
        """Register an archive of projects (a set of ids; None: every project) before it reads them."""
        with self._lock:
            pending = any(projects is None or project_id in projects for project_id in self._pending)
            archive = _Archive(projects, stopped=pending)
            self._writing.add(archive)
        try:
            yield archive
        finally:
            with self._lock:
                self._writing.discard(archive)

    @contextlib.asynccontextmanager
    async def stricter(self, project_id):
        """Around the write that makes project_id stricter, or moves data out of it: every archive
        holding it is stopped before the write (once its write in progress, if any, has finished),
        and none is started until the write has ended."""
        with self._lock:
            self._pending[project_id] += 1
            stopping = [archive for archive in self._writing if archive.holds(project_id)]
        try:
            await asyncio.to_thread(_stop_writing, stopping)
            yield
        finally:
            with self._lock:
                self._pending[project_id] -= 1
                if not self._pending[project_id]:
                    del self._pending[project_id]


def _stop_writing(archives):
    for archive in archives:
        with archive.lock:  # after its write in progress
            archive.stopped = True


class _Guarded:
    """An archive's destination file: each write goes out in pieces of at most _CHUNK bytes, each
    one held by the archive and refused once it is stopped. Everything else is the file's own."""

    def __init__(self, raw, archive):
        self._raw, self._archive = raw, archive

    def write(self, data):
        view, done = memoryview(data).cast("B"), 0
        while done < len(view):
            with self._archive.writing():
                done += self._raw.write(view[done:done + _CHUNK])
        return done

    def __getattr__(self, name):
        return getattr(self._raw, name)


@contextlib.contextmanager
def _watched(archives, projects, passphrase):
    """archives.watching(projects) for a file written without a passphrase; else nothing to stop."""
    if passphrase:
        yield None
    else:
        with archives.watching(projects) as archive:
            yield archive


# Full backups


@router.post("/api/backups/full", status_code=202)
async def full_backup(body: FullBackup, request: Request):
    """Start a full backup as a background run of the General project: {"run_id"}. A folder that
    will not do, or no passphrase while a Private or Local only project exists, is refused first."""
    state = request.app.state.scholia
    destination = await asyncio.to_thread(_destination, body.destination, state["data_dir"])
    db = _db(state)
    general, sensitive = await asyncio.to_thread(db.read, lambda conn: conn.execute(
        "SELECT (SELECT id FROM projects WHERE kind = 'general'),"
        f" (SELECT count(*) FROM projects WHERE sensitivity IN {SENSITIVE})").fetchone())
    if sensitive and not body.passphrase:
        raise BackupError(400, "passphrase_required", "A Private or Local only project needs a passphrase")
    run_id = await _to_end(state["harness"].start_local(
        general, "full_backup", {"destination": str(destination), "encrypted": bool(body.passphrase)},
        {"passphrase": body.passphrase or None}))
    return {"run_id": run_id}


def register(harness, state):
    """Full backups and project exports as the harness's local background work. The passphrase is
    held in memory only, so a run a restart left unfinished ends interrupted, and its ending removes the
    temporary file it was writing. A run holds backups_lock while it writes, as every backup, restore and export
    does."""

    async def archive(harness, active, project_id, inputs):
        if active.context is None:
            raise RunOutcome("interrupted")
        passphrase = active.context.get("passphrase")

        def progress(done, total):
            active.progress = {"done": done, "total": total}

        try:
            async with state["backups_lock"]:
                db = _db(state)
                stop = lambda: db.closed or active.cancel_requested.is_set()  # noqa: E731
                destination = Path(inputs["destination"])
                if inputs.get("project_id"):  # an export; else a full backup
                    write = lambda: _export(db, inputs["project_id"], destination, passphrase,  # noqa: E731
                                            inputs.get("language", "en"), state["archives"], stop, progress,
                                            state.get("content"), memory=inputs.get("memory", True),
                                            run_id=active.run_id)
                else:
                    write = lambda: _full_backup(db, destination, passphrase, state["archives"], stop,  # noqa: E731
                                                 progress, state.get("content"), active.run_id)
                result = await harness.work(active, write)
        except BackupError as error:
            raise RunOutcome("failed", error.code) from None
        except DatabaseClosedError:  # the app is closing, or a restore replaced the database
            raise RunOutcome("failed", "closing") from None
        result.pop("ok", None)
        return result, None

    def ending(conn, active, project_id):
        """In the final transaction of a run a restart found unfinished, however it ends (interrupted by archive, or
        cancelled or revoked before that): the removal of the temporary file this process left when it died starts,
        and is not waited for (_start_removal). No live writer of it can be left here by then. One written in this
        launch has its context and removed what it made itself; one a full backup's copy marked (inputs.restored,
        _marked_in_copy) may have a live writer elsewhere: neither starts one. Nothing raises out of it: what it cannot
        read or decide starts no removal, and the final record commits as it would without it."""
        if active.context is not None:
            return
        try:
            [(restored,)] = conn.execute("SELECT json_extract(inputs, '$.restored') FROM runs WHERE id = ?",
                                         (active.run_id,)).fetchall()
            if restored:  # the mark alone first: a marked run's inputs are never decoded
                return
            [(text,)] = conn.execute("SELECT inputs FROM runs WHERE id = ?", (active.run_id,)).fetchall()
            # as the harness decoded them for the writer: both name one folder
            _start_removal(json.loads(text or "{}").get("destination"), active.run_id)
        except Exception as error:  # a record it cannot read (text that does not decode, say): no removal
            log.warning("an interrupted archive's temporary file was left (%s)", type(error).__name__)

    harness.workflows["full_backup"] = archive
    harness.workflows["project_export"] = archive
    harness.endings["full_backup"] = harness.endings["project_export"] = ending


def _full_backup(db, destination, passphrase, archives, stop=None, progress=None, store=None, run_id=None):
    with _written(), _watched(archives, None, passphrase) as archive, contextlib.ExitStack() as held:
        return _write_full_backup(db, destination, passphrase, archive, stop, progress, store, held, run_id)


def _write_full_backup(db, destination, passphrase, archive, stop=None, progress=None, store=None, held=None,
                       run_id=None):
    """store and held: the content store and a stack, which holds the files the backup lists from collection
    until it is written (ContentStore.hold). run_id: the backup's own run, which its copy of the database shows
    ended (_ended_in_copy)."""
    staging = _staging(db.data_dir)
    try:
        with _listing(store, held):  # from the copy until its files are held, collection removes none
            with _backup_errors():
                info = db.snapshot(staging / "copy")
            with closing_connection(sqlite3.connect((staging / "copy" / DB_NAME).as_uri() + "?mode=ro",
                                                    uri=True)) as copy:
                sensitive, projects = copy.execute(
                    f"SELECT count(*) FILTER (WHERE sensitivity IN {SENSITIVE}), count(*) FROM projects").fetchone()
                # Only the files the copy's records refer to: one of a project deleted moments ago, which
                # collection keeps for a while, would leave without the encryption its project needed.
                hashes = [sha256 for sha256, *_ in _referenced_content(copy)]
            if store is not None and held is not None:  # read later: none is collected meanwhile
                held.enter_context(store.hold(hashes))
        if sensitive and not passphrase:
            raise BackupError(400, "passphrase_required", "A Private or Local only project needs a passphrase")
        entries, left_out = [], []
        for path in sorted((staging / "copy").rglob("*")):
            name = path.relative_to(staging / "copy").as_posix()
            if not path.is_file():
                continue
            if path.name == "config.toml":  # only what the app reads: nothing typed in by hand
                raw = known_only(path.read_bytes(), personal=name == "config.toml")
                if raw is None:  # not valid TOML, so it cannot be checked
                    left_out.append(name)
                else:
                    entries.append((name, raw))
            else:
                entries.append((name, path))
        content, missing = db.data_dir / "content", 0
        for sha256 in hashes:  # content files never change; one deleted since the copy is left out
            path = content / sha256[:2] / sha256
            if path.is_file():
                entries.append((f"content/{sha256[:2]}/{sha256}", path))
            else:
                missing += 1
        record = {"encrypted": passphrase is not None, "projects": projects, "content_files": len(hashes) - missing,
                  "missing_files": missing, "settings_left_out": left_out, "schema_version": info["schema_version"]}
        if run_id is not None:
            _ended_in_copy(staging / "copy" / DB_NAME, run_id, record)
        _marked_in_copy(staging / "copy" / DB_NAME)
        path = _write_zip(destination, "scholia-backup", entries, passphrase, stop=stop or (lambda: db.closed),
                          archive=archive, progress=progress, run_id=run_id,
                          audit=lambda file: db.write(lambda conn: conn.execute(  # its destination, never content
                              "INSERT INTO audit_log (event, data) VALUES ('full_backup', ?)",
                              (json.dumps({"file": str(file), **record}),))))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {"ok": True, "file": str(path), **record, "size": path.stat().st_size}


def _daily_names(data_dir):
    return {generation.name for generation in _generations(data_dir / "backups" / "daily")}


def _remove_added(data_dir, listed, generation):
    """After a restore was put back (_back, at once or at a later launch): remove the daily backups it added after
    listed (the backups its migrations took, of the state that was put back), when the backup restored, generation
    (None for a file), still holds that state: a file, or one still in daily or weekly. One a rotation removed leaves
    the added copy as the only backup of its state, which stays. A failure is logged; the backup then stays until
    rotation."""
    if generation is not None and not any(
            (data_dir / "backups" / kind / _generation_folder(data_dir, generation).name).is_dir() for kind in KINDS):
        return
    for generation in _generations(data_dir / "backups" / "daily"):
        if generation.name not in listed:
            try:
                shutil.rmtree(generation)
            except OSError as error:
                log.warning("removing a backup a failed restore took failed (%s)", type(error).__name__)


def _listing(store, held):
    """ContentStore.listing for an archive that holds what it lists (store and held given); else nothing."""
    return store.listing() if store is not None and held is not None else contextlib.nullcontext()


def _ended_in_copy(path, run_id, summary):
    """The full backup's own run ended succeeded in its copy of the database, which was taken while the run ran: a
    restore of it would otherwise find the run running, and recovery would end it interrupted (M2 audit 6 F4). The copy
    leaves the data folder only once the backup is written, which is the run's success; summary is its result but for
    the file's name and size, known only then."""
    with closing_connection(sqlite3.connect(path, autocommit=True)) as copy:
        copy.execute("BEGIN IMMEDIATE")
        if copy.execute("SELECT 1 FROM runs WHERE id = ? AND status = 'running'", (run_id,)).fetchone():
            _event(copy, run_id, "run_finished", {"status": "succeeded"})
            copy.execute("UPDATE runs SET status = 'succeeded', waiting = NULL, finished_at = ?, summary = ?,"
                         " settled_cost_usd = 0 WHERE id = ?", (utc_now(), json.dumps(summary), run_id))
        copy.execute("COMMIT")


def _marked_in_copy(path):
    """The archive runs the full backup's copy of the database holds running (those waiting behind it for
    backups_lock; its own ended in _ended_in_copy) marked (inputs.restored), before the copy leaves the data folder:
    restored on another installation, their writer may be alive here, so their ending removes nothing (register). The
    one way the app sends its database elsewhere is this file (db.snapshot's one caller), so the mark travels with every
    such copy. The live database is never marked."""
    with closing_connection(sqlite3.connect(path, autocommit=True)) as copy:
        copy.execute("UPDATE runs SET inputs = json_set(inputs, '$.restored', 1) WHERE status = 'running'"
                     " AND workflow IN ('full_backup', 'project_export')")


# Restore


@router.post("/api/backups/restore")
async def restore(body: Restore, request: Request):
    if (body.generation is None) == (body.file is None):
        raise BackupError(400, "invalid_request", "Name one automatic backup or one backup file")
    state = request.app.state.scholia
    # Design review AC: health says a restore is under way from here, before anything is awaited, until it has ended
    # however it ends (refused, done, put back), so a window loaded meanwhile reads nothing of a database that is about
    # to be replaced. Counted, since a second request, refused, ends first.
    state["restores"] = state.get("restores", 0) + 1
    try:
        return await _asked(state, body)
    finally:
        state["restores"] = state.get("restores", 1) - 1


async def _asked(state, body):
    if state["restore_lock"].locked():  # nothing awaited from here to taking it: one restore at a time
        raise BackupError(409, "restoring", "A backup is being restored")
    async with state["restore_lock"]:
        # The one read of the journal for this restore: its admission, the rows it carries and the journal it replaces.
        # Under the lock: every write of the journal in a running app is a restore's, under this lock, so nothing in
        # this process changes the journal between this read and the restore's own journal.
        pending, found = await asyncio.to_thread(_replay_pending, state["data_dir"])
        # A journal left by a restore that could be neither finished nor undone: the app is limited,
        # and a new restore, which treats the folder as damaged and writes its own journal, is the way out.
        # A committed one only waits for its audit rows, which the new restore carries with its own.
        if pending and "damaged" not in state:
            raise BackupError(409, "restore_interrupted", "Open Scholia again to finish the last restore")
        if close_failed():  # what that close left may be open: nothing replaces files until a restart
            raise BackupError(409, "restart_required", "Close Scholia and open it again before restoring a backup")
        return await _to_end(_restore(state, body, found))


async def _restore(state, body, found):
    data_dir, staging = state["data_dir"], None
    try:
        purges = await _purges(state)
        # Checked and copied while the app runs on; no rotation meanwhile, and its staging folder is
        # made under the lock a purge of staging takes, so a purge never meets it half made.
        async with state["backups_lock"]:
            with _file_errors(500, "restore_failed", "The backup could not be put in place; nothing was changed"):
                staging = await asyncio.to_thread(_staging, data_dir)
            with _file_errors(400, "backup_unreadable", "The backup could not be read"):
                await asyncio.to_thread(_stage, data_dir, body, staging / RESTORING)
        state["restoring"] = True  # from here only health, the backups list and this restore are served
        return await _replace(state, body, staging, purges, found)
    finally:  # before anything else is served again
        try:
            # A restore still to be replayed or undone keeps it: the next launch needs it
            if staging is not None and not (await asyncio.to_thread(_replay_pending, data_dir))[0]:
                await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
        finally:
            state.pop("restoring", None)


async def _replace(state, body, staging, purges, found):
    """Stop the running work and wait out every other request, take the safety copy, then put the
    staged backup in place and run on it; or put everything back. purges is the last purge's
    audit record before the backup was staged; found, what the restore's one read of the journal found."""
    data_dir, db, harness = state["data_dir"], state.get("db"), state.get("harness")
    # A database a failed restore closed, or none at all, is treated as damaged: moved aside, never copied.
    damaged = db is None or db.closed or db.damaged is not None
    if harness is not None:  # admission stops, and running work stops and drains, before anything is copied
        if await harness.shutdown():  # the harness keeps what still runs, and admits again
            async with state["backups_lock"]:  # no backup can find damage while it resumes
                await _resume(db, harness, damaged)
            raise BackupError(409, "work_running", "Some running work did not stop in time; try again")
    async with state["writers"].alone(), state["backups_lock"]:  # no other request is left inside
        safety = None
        try:  # anything that stops the restore before the swap leaves the app running as it was
            if not damaged:  # nor any write: a worker a cancelled task left running included, until the swap
                await asyncio.to_thread(db.hold_writes)
                if await _purges(state) != purges:  # Delete everywhere purged the backups meanwhile: not this one
                    raise BackupError(404, "not_found", "No such backup")
                try:  # first a safety copy of the current database, as an automatic backup (which rotates nothing
                    # while a restore is in progress: database._rotate)
                    safety = await asyncio.to_thread(db.backup)
                except DatabaseDamagedError:
                    damaged = True
                except BackupBusyError:
                    raise BackupError(409, "backup_busy", "Settings kept changing during the safety copy; try again") \
                        from None
                except Exception as error:
                    raise BackupError(500, "safety_copy_failed",
                                      "The current database could not be backed up first; nothing was changed") from error
            earlier = _rows(found)  # an earlier restore's, carried on
        except BaseException as error:
            await _resume(db, harness, damaged)
            if isinstance(error, Exception) and not isinstance(error, BackupError):
                raise BackupError(500, "restore_failed", "The backup could not be put in place; nothing was changed") \
                    from error
            raise
        if db is not None:
            with contextlib.suppress(DatabaseCloseError):  # logged by the close; close_failed() then holds
                await asyncio.to_thread(db.close)
        if close_failed():  # nothing is replaced after a close that failed: the app stops here until a restart
            _limit(state, "restart_required", "Close Scholia and open it again; nothing was changed")
            raise BackupError(409, "restart_required", "Close Scholia and open it again before restoring a backup")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        aside = data_dir / "backups" / DAMAGED / stamp if damaged else staging / "replaced"
        restored = None
        # The restore is done once committed: it is never reported as failed from there. What could not
        # be recorded is said (not_recorded) and logged; the journal, kept until the audit rows are
        # written, lets the next launch write them and end the journal (_finish_journal).
        not_recorded = []

        async def recorded(name, fn, *args):
            try:
                return await asyncio.to_thread(fn, *args)
            except Exception as error:
                log.warning("after a restore, %s could not be recorded (%s)", name, type(error).__name__)
                not_recorded.append(name)
                return None

        restore_id = str(uuid.uuid4())  # its journal's: only that journal is ever undone for it
        try:
            # The daily backups so far, the safety copy included, in its journal: a restore put back removes what it
            # adds after them (the backups its migrations take), as nothing else takes a backup meanwhile (design
            # review H, R4), at once or at a later launch
            listed = await asyncio.to_thread(_daily_names, data_dir)
            journal = await asyncio.to_thread(_put_in_place, data_dir, staging / RESTORING, aside, restore_id, earlier,
                                              listed, body.generation, found=found)
            # as a launch opens it: a backup before its first migration, which rotates nothing under a week old (R3)
            restored = await asyncio.to_thread(Database, data_dir)  # its checks and migrations
            await state["start"](restored, kick=False)  # recovered; nothing is served or runs on its own yet
            missing = await recorded("missing_files", _missing_files, restored)
            record = {
                "id": journal["id"],
                "source": "automatic" if body.generation else "full",
                "backup": body.generation or str(Path(body.file)),
                "safety_copy": f"daily/{safety.name}" if safety else None,
                "damaged_copy": f"{DAMAGED}/{stamp}" if damaged else None,
                "missing_files": None if missing is None else len(missing),
            }
            audits = [*earlier, record]
            # Committed, before anything is served: from here no launch puts the previous state back
            await asyncio.to_thread(_commit_journal, data_dir, journal, audits)
            await start_background(state)  # its background runs start now: none ran on a database that could yet be put back
        except Exception as error:
            log.warning("a restore failed (%s); the previous state is put back", type(error).__name__)
            if restored is not None and state.get("db") is restored:  # it started: stopped before it served anything
                await _stop(state, restored)
            rolled_back = await _roll_back(state, restored, damaged, restore_id)  # its put back removes what it added
            await asyncio.to_thread(_remove_if_empty, aside)  # made before its journal: none, if it failed before
            if not rolled_back:
                _limit(state, "restore_interrupted", "A restore could neither be finished nor undone; restore a backup")
                _forget(state)
                raise BackupError(500, "restore_interrupted",
                                  "The restore could not be finished or undone; open Scholia again to finish it") from error
            raise BackupError(500, "restore_failed", "The backup could not be put in place; nothing was changed") \
                from error
        try:  # a committed restore never needs what staging holds, and purges never reach it
            await asyncio.to_thread(_clear_staging, data_dir, staging)
        except Exception as error:  # the next launch empties staging
            log.warning("removing the previous state after a restore failed (%s)", type(error).__name__)
        await recorded("audit", restored.write, lambda conn: [_audit_restore(conn, audit) for audit in audits])
        if "audit" not in not_recorded:
            await recorded("journal", end_journal, data_dir)
        version = await recorded("schema_version", restored.read, lambda conn: conn.execute(
            "PRAGMA user_version").fetchone()[0])
        return {"ok": True, **record, "schema_version": version, "missing_files": missing,
                "not_recorded": not_recorded}


async def _resume(db, harness, damaged):
    """A restore that stopped before it changed anything: the app runs on as it was, its writes
    admitted again and its harness, which keeps any work still running, admitting again. A failure
    to restart background work is logged; the restore's own answer stands. A damaged database runs
    nothing: the app is limited to restoring, so its harness stays stopped."""
    def sound():  # as it is now: a backup may have found damage meanwhile
        return not (damaged or db is None or db.closed or db.damaged is not None)

    if not sound():
        return
    await asyncio.to_thread(db.release_writes)
    if harness is not None and sound():
        try:
            await harness.resume()
        except Exception as error:
            log.warning("restarting background work after a refused restore failed (%s)", type(error).__name__)


async def start_background(state):
    """Start the app's background runs (start ran with kick false): after a restore commits, and at
    launch once the launch backup has checked the database. A failure is logged: the app runs on,
    and they start at the next launch."""
    from backend import materials  # S1-20: papers read only by an earlier extractor version are read again

    try:
        await materials.read_outdated(state["harness"])
    except Exception as error:
        log.warning("reading papers again for a newer extractor failed (%s)", type(error).__name__)
    try:
        await state["harness"].kick_background()
    except Exception as error:
        log.warning("starting background runs after a restore failed (%s)", type(error).__name__)


async def _stop(state, db):
    """Stop the app started on db, before it served anything: its harness, then the database. A
    failure is logged (a failed close holds file replacement off: close_failed)."""
    try:
        if state.get("db") is db and state.get("harness") is not None:
            await state["harness"].shutdown()
    except Exception as error:
        log.warning("stopping the harness of a restore that was not committed failed (%s)", type(error).__name__)
    try:
        await asyncio.to_thread(db.close)
    except Exception as error:
        log.warning("closing the database of a restore that was not committed failed (%s)", type(error).__name__)
    _forget(state)


def _forget(state):
    """No database runs: the closed one is not kept in state, so a later restore treats the folder as damaged."""
    for key in ("db", "content", "gate", "harness"):
        state.pop(key, None)


async def _purges(state):
    """The last purge's audit record, to tell a purge apart from rotation; None without a database."""
    db = state.get("db")
    if db is None or db.closed or db.damaged is not None:
        return None
    return await asyncio.to_thread(db.read, lambda conn: conn.execute(
        "SELECT max(seq) FROM audit_log WHERE event = 'backup_purge'").fetchone()[0])


async def _roll_back(state, restored, damaged, restore_id):
    """After a failed restore: close what it opened, put the previous files back as its journal
    says (however far the swap got; nothing moved if its journal, restore_id's, was never written,
    and an earlier restore's journal is left as it is), and run on the previous database again
    unless it was damaged, or the put back left an earlier unfinished journal in place (the launch then
    limits the app, so the app is limited now). Returns False when the files could not be put back (a close
    in this process failed, close_failed, included): then nothing is started on them, the journal says what
    remains, and the next launch finishes putting it back."""
    data_dir = state["data_dir"]
    if restored is not None:
        try:
            await asyncio.to_thread(restored.close)
        except Exception as error:
            log.warning("closing a restored database that failed to start failed (%s)", type(error).__name__)
    earlier = None
    try:
        journal = await asyncio.to_thread(_read_journal, data_dir)
        if journal == {}:  # there but unreadable: what this restore moved cannot be told
            raise OSError("the restore journal cannot be read")
        if journal is not None and journal.get("id") == restore_id:  # the journal it checked is the one put back
            earlier = await asyncio.to_thread(_back_from_journal, data_dir, False, journal)
    except Exception as error:
        log.error("putting the previous state back after a failed restore failed (%s); the next launch finishes it",
                  type(error).__name__)
        return False
    if earlier is not None and earlier.get("direction") != "done":  # as the next launch is
        _limit(state, "restore_interrupted", "A restore interrupted by a crash could not be finished; restore a backup")
    elif not damaged:
        previous = None
        try:
            previous = await asyncio.to_thread(Database, data_dir)
            await state["start"](previous)
        except Exception as error:
            log.error("the previous database could not be started again after a failed restore (%s)",
                      type(error).__name__)
            if previous is not None:
                try:
                    await asyncio.to_thread(previous.close)
                except DatabaseCloseError:  # logged by the close; the app is limited all the same
                    pass
            damaged_now = isinstance(error, DatabaseDamagedError)
            _limit(state, "database_damaged" if damaged_now else "database_unavailable",
                   "The database could not be opened again after a failed restore; restore a backup")
            _forget(state)
    elif "damaged" not in state:  # the restored app had started and ran no more: limited again, as before
        _limit(state, "database_damaged", "The database is damaged; restore a backup")
    return True


class ReplacementRefused(RuntimeError):
    """A close in this process failed (close_failed): no file is replaced until the app restarts."""


def _refuse_after_a_failed_close():
    if close_failed():
        raise ReplacementRefused("a close failed in this process; restart the app before files are replaced")


def _back_from_journal(data_dir, audit=False, journal=None):
    """Put the previous state back as journal says, the journal its caller read (_read_journal); audit as for _back.
    Refused after a failed close, and for no journal or one that is not whole, before anything is written."""
    _refuse_after_a_failed_close()
    if not _whole(journal):
        raise RuntimeError("the restore journal cannot be read, or is not a whole journal")
    return _back(data_dir, journal, audit)


def _stage(data_dir, body, staging):
    """Copy the backup's files into staging (owner-only) and check its database: it must be this
    app's, pass integrity_check and not be newer than this version. Nothing live is changed."""
    _mkdir_private(staging)
    if body.generation is not None:
        _stage_generation(data_dir, body.generation, staging)
    else:
        _stage_file(Path(body.file), body.passphrase or None, staging)
    try:
        check = _open_checked(staging / DB_NAME, "integrity_check", latest=len(MIGRATIONS))
    except NewerDatabaseError as error:
        raise BackupError(409, "newer_schema", str(error)) from None
    except (ForeignDatabaseError, DatabaseDamagedError, sqlite3.DatabaseError):
        raise BackupError(400, "backup_damaged", "The backup's database is damaged or not Scholia's") from None
    with closing_connection(check):
        if check.execute("SELECT NOT EXISTS (SELECT 1 FROM sqlite_schema)").fetchone()[0]:
            raise BackupError(400, "backup_damaged", "The backup's database is empty")


def _generation_folder(data_dir, generation):
    """An automatic backup's folder by its listed id ("daily/<stamp>" or "weekly/<stamp>"), or
    BackupError not_found for anything else."""
    kind, _, name = generation.partition("/")
    if kind not in KINDS or name != Path(name).name or not _stamp_of(Path(name)):
        raise BackupError(404, "not_found", "No such backup")
    return data_dir / "backups" / kind / name


def _stage_generation(data_dir, generation, staging):
    folder = _generation_folder(data_dir, generation)
    if folder.is_symlink() or not folder.is_dir():
        raise BackupError(404, "not_found", "No such backup")
    for path in sorted(folder.rglob("*")):
        relative = path.relative_to(folder).as_posix()
        if _BACKUP_ENTRY.fullmatch(relative) and not path.is_symlink() and path.is_file():
            with open(path, "rb") as source:
                _write_staged(staging, relative, source)
    if not (staging / DB_NAME).is_file():
        raise BackupError(400, "backup_damaged", "The backup holds no database")


def _stage_file(path, passphrase, staging):
    if not path.is_absolute():
        raise BackupError(400, "invalid_request", "Choose the backup file by its full path")
    pyzipper = _pyzipper()
    try:
        archive = pyzipper.AESZipFile(path)
    except FileNotFoundError:
        raise BackupError(404, "not_found", "No such backup file") from None
    except (OSError, pyzipper.BadZipFile):
        raise BackupError(400, "not_a_backup", "The file is not a Scholia backup") from None
    with archive:
        if passphrase:
            archive.setpassword(passphrase.encode("utf-8"))
        members = [info for info in archive.infolist() if not info.is_dir()]
        if not any(info.filename == DB_NAME for info in members) or not all(
                _BACKUP_ENTRY.fullmatch(info.filename) for info in members):
            raise BackupError(400, "not_a_backup", "The file is not a Scholia backup")
        if any(info.flag_bits & 1 for info in members) and not passphrase:
            raise BackupError(400, "passphrase_required", "The backup is encrypted; enter its passphrase")
        for info in members:
            try:
                with archive.open(info) as source:
                    digest = _write_staged(staging, info.filename, source)
            except RuntimeError as error:  # pyzipper: a wrong password
                raise BackupError(400, "wrong_passphrase", "The passphrase does not open this backup") from error
            except (pyzipper.BadZipFile, EOFError) as error:  # an OSError, such as a full disk, is not its fault
                raise BackupError(400, "backup_damaged", "The backup file is damaged") from error
            if info.filename.startswith("content/") and digest != info.filename.rsplit("/", 1)[1]:
                raise BackupError(400, "backup_damaged", "A file in the backup is damaged")


def _write_staged(staging, relative, source):
    """Write a file of a backup from source into staging at relative, owner-only. Returns its SHA-256."""
    target = staging / relative
    for parent in reversed(PurePosixPath(relative).parents[:-1]):
        _mkdir_private(staging / parent)
    digest = hashlib.sha256()
    with open(target, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        while chunk := source.read(_CHUNK):
            digest.update(chunk)
            file.write(chunk)
    return digest.hexdigest()


SWAPPED = (*SETTINGS_FILES, "projects")  # what a restore replaces besides the database
SIDECARS = (f"{DB_NAME}-wal", f"{DB_NAME}-shm")
JOURNAL = "restore.json"  # under backups/: a restore putting a backup in place, until it has ended
_READ = object()  # _put_in_place's found when no read was passed (tests call it so): it reads the journal itself


def _put_in_place(data_dir, staged, aside, restore_id, audits=(), listed=None, generation=None, found=_READ):
    """Put the staged backup's database, settings files and content files in place of the live ones.

    The live database keeps its name until the staged one replaces it in one rename, so a crash
    never leaves the folder without one; aside (made here) keeps a link to it, its WAL files and
    the live settings files. Content files are added, never removed. Before anything moves, the
    staged files and every folder involved are synced, then a journal (JOURNAL, synced) records the
    plan; each move is synced as it is made, and every step can be taken again, so a launch after a
    crash or a power loss finishes what was begun (finish_interrupted_restore). After a failure,
    _back puts back what was moved, from the journal. restore_id names the journal; audits are
    an earlier restore's rows still to write, which it carries; listed, the daily backups before it, and generation, the
    automatic backup restored, let a put back remove what it added (_remove_added). Returns the journal: the caller
    commits it (_commit_journal) once the restored app has started, and ends it once its audit
    rows are written. found is what the restore's one read of the journal found (_journal_file); read here when not
    given. Refused after a failed close in this process (close_failed), before anything moves.
    """
    _refuse_after_a_failed_close()
    _mkdir_private(aside.parent)
    _mkdir_private(aside)
    # An earlier restore's journal, neither finished nor undone, which this one's replaces, is kept inside this one, so
    # a put back of this restore leaves it in place for a launch to finish (design review R's observation). Its list
    # is this one's, with the backup this restore restores from (the amendment to rider T): one list for as long as a
    # journal is unfinished, changed only by the one write below, so whichever restore is put back, at once or at a
    # launch, removes what any of them added and never a backup one of them restores from (design review Y). Until
    # that write this restore has changed nothing, the earlier journal included. One that cannot be read ({}) is kept
    # as well: whatever it was doing is not known, so a put back writes {} back with the audit rows, which every reader
    # takes as not a whole journal, and the app stays limited until a restore commits.
    replaced = _read_journal(data_dir) if found is _READ else _shaped(found)
    replaced = None if replaced is None or replaced.get("direction") == "done" else replaced
    if replaced is not None and "listed" in replaced:
        listed = {*replaced["listed"], *([_generation_folder(data_dir, generation).name] if generation else [])}
    _sync_tree(staged)
    for folder in (aside, aside.parent, staged.parent, staged.parent.parent, data_dir / "backups"):
        _fsync(folder)
    journal = {
        "id": restore_id,  # in the restore's audit row, which is written once
        "audits": list(audits),
        "direction": "forward",
        "staged": staged.relative_to(data_dir).as_posix(),
        "aside": aside.relative_to(data_dir).as_posix(),
        "live_database": (data_dir / DB_NAME).exists(),
        "live": [name for name in SWAPPED if _exists(data_dir / name)],
        "backup": [name for name in SWAPPED if _exists(staged / name)],
        **({"listed": sorted(listed), "generation": generation} if listed is not None else {}),
        **({"replaced": replaced} if replaced is not None else {}),
    }
    write_private(data_dir / "backups" / JOURNAL, json.dumps(journal).encode())
    _forward(data_dir, journal)
    return journal


def _commit_journal(data_dir, journal, audits):
    """The restore is committed (direction "done"), synced, before its app serves anything: a launch
    never replays or undoes it any more, and its staging goes; the launch only writes audits (the
    audit rows still to write) and ends the journal (_finish_journal)."""
    committed = {**journal, "direction": "done", "audits": audits}
    write_private(data_dir / "backups" / JOURNAL, json.dumps(committed).encode())


def _journal_file(data_dir):
    """What is at the restore journal's path, parsed: None only when the read and a look at the path itself (os.lstat)
    both find nothing there (a part of the path not a folder included); {} when what is there cannot be read or parsed
    (a link to nothing, a directory, a file that cannot be read, bytes the parser gives up on, deep nesting, JSON null),
    or the look fails. The one place the journal is read."""
    path = Path(data_dir) / "backups" / JOURNAL
    try:
        found = json.loads(path.read_bytes())
    except (FileNotFoundError, NotADirectoryError):
        try:
            os.lstat(path)  # not Path.is_symlink, which passes over some errors (a loop, a bad descriptor)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:  # what is there cannot be told
            pass
        return {}
    except (OSError, ValueError, RecursionError):
        return {}
    return {} if found is None else found


def _read_journal(data_dir):
    """The restore journal; None when nothing is at its path, {} when what is there is not a whole journal (_whole)."""
    return _shaped(_journal_file(data_dir))


def _shaped(found):
    """What a read found (_journal_file), as a journal: None, a whole journal, or {}."""
    return found if found is None or _whole(found) else {}


_PLACES = {  # where a restore's two folders are, as every build has written them (_staging, _replace); None: any name
    "staged": (("backups", STAGING, None, RESTORING),),
    "aside": (("backups", STAGING, None, "replaced"), ("backups", DAMAGED, None)),
}


def _whole(journal):
    """A whole journal: an object such as the writers write (_put_in_place, _commit_journal, _back), in every field a
    replay, a put back, a purge or the audit relies on. Its direction is forward, back or done; its id is a string;
    staged is a restore's folder in staging and aside its set-aside folder there or a damaged copy, read as a path reads
    them (a doubled or closing slash and . parts count for nothing, as every earlier build read them), with no .. and
    no NUL; live_database is true or false; live and backup are lists; listed, when there, is a list of names; replaced,
    when there, is an object (an earlier journal, checked here when a put back writes it back, _back, or the {} of one
    that could not be read). Anything else at the path is unreadable, for every caller. The audit rows are _rows's."""
    if not isinstance(journal, dict) or journal.get("direction") not in ("forward", "back", "done"):
        return False
    if not isinstance(journal.get("id"), str) or not isinstance(journal.get("live_database"), bool):
        return False
    if not isinstance(journal.get("live"), list) or not isinstance(journal.get("backup"), list):
        return False
    listed = journal.get("listed", [])
    if not isinstance(listed, list) or not all(isinstance(name, str) for name in listed):
        return False
    if not isinstance(journal.get("replaced", {}), dict):
        return False
    for key, places in _PLACES.items():
        folder = journal.get(key)
        if not isinstance(folder, str) or "\0" in folder:
            return False
        parts = PurePosixPath(folder).parts
        if ".." in parts or not any(len(parts) == len(place) and all(
                wanted in (None, part) for wanted, part in zip(place, parts)) for place in places):
            return False
    return True


def _empty_staging(backups):
    """At launch, clear what a crash left in staging. A restore's folder that stays pauses retention (design R's
    limit), which is said once here, with no path or file name (PR 63's Fable recheck, F2)."""
    shutil.rmtree(backups / STAGING, ignore_errors=True)
    try:
        paused = _restoring(backups)
    except OSError:  # cannot be listed: retention logs its own failure at each check, and rotates nothing
        paused = True
    if paused:
        log.warning("A restore's staging folder could not be removed at launch: automatic backup retention is paused"
                    " until it can be")


def _replay_pending(data_dir):
    """Whether a journal a launch must still replay or undo is there (one that cannot be read included), and what the
    one read found (_journal_file): (pending, found)."""
    found = _journal_file(data_dir)
    journal = _shaped(found)
    return journal is not None and journal.get("direction") != "done", found


def _audits_to_write(data_dir):
    """The audit rows the journal there carries and has not written yet (_rows)."""
    return _rows(_journal_file(data_dir))


def _rows(found):
    """The audit rows in what a read found (_journal_file): a whole journal's, or those a put back left with the {} of
    a journal that could not be read (_back), so the restore that commits writes them. Only rows _audit_restore writes
    once, as every row the app makes is: objects whose id is a string."""
    rows = found.get("audits") if isinstance(found, dict) else None
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)] \
        if isinstance(rows, list) else []


def _audit_restore(conn, record):
    """The restore's audit row, once: record["id"] is its journal's."""
    conn.execute("INSERT INTO audit_log (event, data) SELECT 'restore', ? WHERE NOT EXISTS ("
                 "SELECT 1 FROM audit_log WHERE event = 'restore' AND json_extract(data, '$.id') = ?)",
                 (json.dumps(record), record["id"]))


def _keep_aside(live, target):
    """A second name for the live database, which stays in place until the backup's is moved over
    it: a hard link, or where the file system has none (exFAT), an owner-only copy made complete
    under another name before it takes target's, so a replay never finds half a copy there."""
    try:
        os.link(live, target)
        return
    except OSError as error:
        if error.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.EXDEV, errno.EMLINK):
            raise
    part = target.with_name(target.name + ".part")
    part.unlink(missing_ok=True)  # one an interrupted attempt left
    with open(live, "rb") as source, open(part, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as copy:
        shutil.copyfileobj(source, copy, _CHUNK)
    _fsync(part)
    os.rename(part, target)


def _forward(data_dir, journal):
    """Put the backup in place, from wherever an earlier attempt stopped."""
    staged, aside, live = data_dir / journal["staged"], data_dir / journal["aside"], data_dir / DB_NAME
    if not aside.is_dir():  # an empty one a failed attempt removed: made again, as at the start
        _mkdir_private(aside.parent)
        _mkdir_private(aside)
        _fsync(aside.parent)
    if (staged / DB_NAME).exists():  # the backup's database is not in place yet
        if "replaced" in journal:  # so it took no backup of its own yet: what the restore it replaces added goes, as
            _remove_what_it_added(data_dir, journal)  # nothing would remove it once this one commits (rider T)
        if live.exists() and not (aside / DB_NAME).exists():
            _keep_aside(live, aside / DB_NAME)
            _fsync(aside)
        for sidecar in SIDECARS:  # a damaged database's WAL holds committed work: it goes with it
            if (data_dir / sidecar).exists():
                _move(data_dir / sidecar, aside / sidecar)
        if (staged / "content").is_dir():
            _add_content(staged / "content", data_dir / "content")
        _move(staged / DB_NAME, live)
    for name in SWAPPED:  # the live one aside first, so one found in place with none aside is the live one
        if name in journal["live"] and not _exists(aside / name) and _exists(data_dir / name):
            _move(data_dir / name, aside / name)
        if name in journal["backup"] and _exists(staged / name):
            _move(staged / name, data_dir / name)


def _back(data_dir, journal, audit=False):
    """Put back what _forward moved, from wherever it stopped, and end the journal. Recorded as
    the journal's direction first, so a crash meanwhile is finished backwards too. With audit (at
    launch), or audit rows it carries, the journal is committed instead, holding the rows to write
    once the database runs (its own at launch), and returned."""
    journal = {**journal, "direction": "back"}
    write_private(data_dir / "backups" / JOURNAL, json.dumps(journal).encode())
    staged, aside, live = data_dir / journal["staged"], data_dir / journal["aside"], data_dir / DB_NAME
    for name in reversed(SWAPPED):
        if _exists(aside / name):
            _remove(data_dir / name)
            _move(aside / name, data_dir / name)
        elif name not in journal["live"]:  # there was none: one in place came from the backup
            _remove(data_dir / name)
    if not (staged / DB_NAME).exists():  # the backup's database went in
        if (aside / DB_NAME).exists():  # and is still there: its own sidecars go, then the previous one is back
            for sidecar in SIDECARS:
                _remove(data_dir / sidecar)
            _move(aside / DB_NAME, live)
        elif not journal["live_database"]:  # there was none before
            for sidecar in SIDECARS:
                _remove(data_dir / sidecar)
            live.unlink(missing_ok=True)
    else:
        (aside / DB_NAME).unlink(missing_ok=True)  # only a second link to the live one
    for sidecar in SIDECARS:
        if (aside / sidecar).exists():
            _move(aside / sidecar, data_dir / sidecar)
    _fsync(data_dir)
    _remove_if_empty(aside)  # empty now; one that is not is kept
    _remove_what_it_added(data_dir, journal)  # however it is put back (design review H, R4)
    own = [{"id": journal.get("id"), "interrupted": True, "finished": "back"}] if audit else []
    if "replaced" in journal:  # the folder is the earlier restore's again: its journal back in place, for a launch to
        # finish or undo it with its audit row (its own rows carried, then those this one carried from a later restore
        # put back onto it, then this one's: recheck r4, pass 2, finding 2), each once
        carried, seen = [], set()
        for audit in [*_rows(journal["replaced"]), *_rows(journal), *own]:
            if audit.get("id") not in seen:  # this one's journal began with the earlier one's rows
                seen.add(audit.get("id"))
                carried.append(audit)
        # The one place an earlier journal comes back: it passes the reader's check as it was kept, and is unfinished (a
        # restore keeps no other), or only the record of its rows goes back, as for one that could not be read, which no
        # reader takes as a whole journal, so every caller leaves the app limited
        kept = _shaped(journal["replaced"])
        earlier = {**(kept if kept and kept["direction"] != "done" else {}), "audits": carried}
        if "listed" in earlier and "listed" in journal:  # the one list goes back with it
            earlier["listed"] = journal["listed"]
        write_private(data_dir / "backups" / JOURNAL, json.dumps(earlier).encode())
        return earlier
    audits = [*_rows(journal), *own]
    if audits:  # rows still to write, its own at launch or an earlier restore's it carried: kept for them
        _commit_journal(data_dir, journal, audits)
        return {**journal, "direction": "done", "audits": audits}
    end_journal(data_dir)
    return None


def _remove_what_it_added(data_dir, journal):
    """_remove_added for a restore's journal that is put back, or that replaces an unfinished one. One written
    without the list removes nothing; a failure is logged, and an added backup then stays until rotation."""
    if "listed" in journal:
        try:
            _remove_added(data_dir, set(journal["listed"]), journal.get("generation"))
        except Exception as error:  # the files are back: an added backup then stays until rotation
            log.warning("removing the backups a failed restore took failed (%s)", type(error).__name__)


def _move(source, target):
    """Rename source to target and sync both folders, so the move outlives a power loss."""
    os.replace(source, target)
    _fsync(target.parent)
    if source.parent != target.parent:
        _fsync(source.parent)


def _sync_tree(root):
    """Sync every file and folder under root, and root: what a journal will point at is on disk."""
    for path in sorted(root.rglob("*"), key=lambda p: -len(p.parts)):  # files before their folders
        if not path.is_symlink():
            _fsync(path)
    _fsync(root)


def end_journal(data_dir):
    """The restore has ended: its journal goes, synced."""
    (data_dir / "backups" / JOURNAL).unlink(missing_ok=True)
    _fsync(data_dir / "backups")


def finish_interrupted_restore(data_dir) -> dict | None:
    """Replay a restore a crash interrupted while it put a backup in place, or put the previous
    state back: forward or back as its journal says. Run at launch, before the database opens and
    before staging is emptied (see open_at_launch). Returns the journal as it then is, or None when
    there was none. Forward keeps it: it is committed only once the restored database runs, and is
    what puts the previous state back if it cannot. Back commits it, with the audit row still to
    write. A committed one ("done": its restore's app ran) is never replayed or undone: it is
    returned as it is. Anything at its path that is not a whole journal (_read_journal) is left with
    staging as they are, and raises."""
    data_dir = Path(data_dir)
    journal = _read_journal(data_dir)
    if journal is None:
        return None
    _refuse_after_a_failed_close()  # it runs first in a new process, where none has failed: said, not assumed
    if journal == {}:
        raise RuntimeError("the restore journal cannot be read, or is not a whole journal")
    if journal["direction"] == "done":
        return journal
    if journal["direction"] == "forward":
        _forward(data_dir, journal)
        log.warning("a restore interrupted by a crash was replayed at launch")
        return journal
    journal = _back(data_dir, journal, audit=True)
    log.warning("a restore interrupted by a crash was undone at launch")
    if journal is not None and journal.get("direction") != "done":  # an earlier restore's, back in place: finished now
        return finish_interrupted_restore(data_dir)
    return journal


async def open_at_launch(state, maintenance):
    """Open the data folder's database and run the app on it (state["start"]), first replaying a
    restore a crash interrupted. The replay and the opening run inside maintenance() (the desktop
    entry's start deadline does not count them); starting the harness does not. A restore replayed
    forward keeps its journal until the restored database is open and its harness has recovered,
    then commits it before anything is served; if any of that fails, the previous state is put back
    from the journal and opened instead. A committed restore is never put back: its database is
    opened as it is. Returns the database, or None when the app stays limited (state["damaged"]
    says why): a damaged database, a restore that could neither be finished nor undone, or, after
    a restore, a database that cannot run. A finished restore's audit row is written, then its
    journal ends (_finish_journal)."""
    data_dir = state["data_dir"]
    try:
        with maintenance():
            journal = await asyncio.to_thread(finish_interrupted_restore, data_dir)
    except Exception as error:
        log.error("a restore interrupted by a crash could not be replayed (%s)", type(error).__name__)
        _limit(state, "restore_interrupted", "A restore interrupted by a crash could not be finished; restore a backup")
        return None
    if journal is None:  # background runs start once the launch backup has checked it (app.py)
        return await _open(state, maintenance, kick=False)
    if journal["direction"] == "forward":
        db = None
        try:
            db = await _open(state, maintenance, kick=False)  # nothing runs on its own until it commits
            if db is None:
                raise DatabaseDamagedError("the restored database failed its check")
            audits = [*_rows(journal), {"id": journal.get("id"), "interrupted": True, "finished": "forward"}]
            await asyncio.to_thread(_commit_journal, data_dir, journal, audits)  # before anything is served
        except Exception as error:
            log.warning("the restored database could not run (%s); the previous state is put back",
                        type(error).__name__)
            if db is not None and not db.closed:
                await _stop(state, db)
            state.pop("damaged", None)
            state.pop("damaged_code", None)
            try:
                with maintenance():
                    journal = await asyncio.to_thread(_back_from_journal, data_dir, True, journal)
            except Exception as failure:
                log.error("putting the previous state back failed (%s)", type(failure).__name__)
                _limit(state, "restore_interrupted", "A restore interrupted by a crash could not be undone; restore a backup")
                return None
            if journal is not None and journal.get("direction") != "done":  # an earlier restore's, back in place: the
                # next launch finishes it (finish_interrupted_restore); nothing runs on its half state meanwhile
                _limit(state, "restore_interrupted", "A restore interrupted by a crash could not be finished; restore a backup")
                return None
        else:  # its background runs start with the launch's, once the launch backup has checked it (app.py)
            await _finish_journal(db, audits)
            return db
    try:  # committed, or put back: opened as it is, and limited, offering a restore, if it cannot run
        db = await _open(state, maintenance, kick=False)
    except Exception as error:
        log.error("the database could not run after a restore was finished at launch (%s)", type(error).__name__)
        _limit(state, "database_unavailable", "The database could not be opened; restore a backup")
        return None
    if db is not None:
        await _finish_journal(db, _rows(journal))
    return db


async def _open(state, maintenance, kick=True):
    """The database opened and the app started on it (its background runs started unless kick is
    false), or None when it is damaged (the app is then limited). Any other failure closes what
    was opened and is raised."""
    db = None
    try:
        with maintenance():
            db = await asyncio.to_thread(Database, state["data_dir"])
        await state["start"](db, kick=kick)
        return db
    except DatabaseDamagedError as error:
        log.error("the database failed its check at startup; only a restore is offered")
        _limit(state, "database_damaged", str(error))
        return None
    except BaseException:
        if db is not None:
            await asyncio.to_thread(db.close)
        raise


async def _finish_journal(db, audits):
    """Write a finished restore's audit rows (each once), then end its journal. A failure leaves the
    app running and the committed journal in place, so the next launch tries again; it is logged."""
    try:
        if audits:
            await asyncio.to_thread(db.write, lambda conn: [_audit_restore(conn, audit) for audit in audits])
        await asyncio.to_thread(end_journal, db.data_dir)
    except Exception as error:
        log.warning("recording a finished restore failed (%s); the next launch tries again", type(error).__name__)


def _exists(path):
    return path.exists() or path.is_symlink()


def _remove_if_empty(folder):
    with contextlib.suppress(OSError):
        folder.rmdir()


def _clear_staging(data_dir, current):
    """After a restore committed: the previous state it set aside in current, and whatever earlier
    restores or backups left in staging. current's other contents go when the restore ends. Each
    is tried; the first failure is raised after the others."""
    failures = []
    for folder in (current / "replaced", *((data_dir / "backups" / STAGING).iterdir())):
        try:
            if folder != current and _exists(folder):
                _remove(folder)
        except OSError as error:
            failures.append(error)
    if failures:
        raise failures[0]


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _add_content(staged, root):
    _mkdir_private(root)
    for path in sorted(staged.glob("*/*")):
        folder = root / path.parent.name
        _mkdir_private(folder)
        os.replace(path, folder / path.name)  # same bytes as any copy there, by their hash
        _fsync(folder)
    _fsync(root)


def _missing_files(db):
    """The content files the database's records refer to that are not in the content store ("file missing")."""
    rows = db.read(_referenced_content)
    root = db.data_dir / "content"
    return [{"sha256": sha256, "size": size, "media_type": media_type} for sha256, size, media_type in rows
            if not (root / sha256[:2] / sha256).is_file()]


def _referenced_content(conn):
    """(sha256, size, media_type) of every content file a record refers to, through any foreign key
    into content_files. A row nothing refers to any more (its records deleted, the file not yet
    collected) is left out."""
    references = conn.execute(
        'SELECT m.name, f."from" FROM sqlite_schema m, pragma_foreign_key_list(m.name) f'
        " WHERE m.type = 'table' AND f.\"table\" = 'content_files'").fetchall()
    referenced = " UNION ".join(f'SELECT "{column}" FROM "{table}"' for table, column in references)
    return conn.execute(f"SELECT sha256, size, media_type FROM content_files WHERE sha256 IN ({referenced})"
                        " ORDER BY sha256").fetchall()


# Project export


@router.post("/api/projects/{project_id}/export", status_code=202)
async def export_project(project_id: str, body: Export, request: Request):
    """Start a project export as a background run of the project: {"run_id"}. An unknown project,
    a folder that will not do, or no passphrase for a Private or Local only project is refused first."""
    state = request.app.state.scholia
    destination = await asyncio.to_thread(_destination, body.destination, state["data_dir"])
    db = _db(state)
    row = await asyncio.to_thread(db.read, lambda conn: conn.execute(
        "SELECT sensitivity FROM projects WHERE id = ?", (project_id,)).fetchone())
    if row is None:
        raise BackupError(404, "not_found", "No such project")
    if row[0] in SENSITIVE and not body.passphrase:
        raise BackupError(400, "passphrase_required", "A Private or Local only project needs a passphrase")
    run_id = await _to_end(state["harness"].start_local(
        project_id, "project_export", {"project_id": project_id, "destination": str(destination),
                                       "encrypted": bool(body.passphrase), "language": body.language,
                                       **({} if body.memory else {"memory": False})},
        {"passphrase": body.passphrase or None}))
    return {"run_id": run_id}


def _export(db, project_id, destination, passphrase, language, archives, stop=None, progress=None, store=None,
            memory=True, run_id=None):
    with _written(), _watched(archives, {project_id}, passphrase) as archive, contextlib.ExitStack() as held:
        return _write_export(db, project_id, destination, passphrase, language, archive, stop, progress, store, held,
                             memory=memory, run_id=run_id)


def _write_export(db, project_id, destination, passphrase, language, archive, stop=None, progress=None, store=None,
                  held=None, memory=True, run_id=None):
    """store and held: as for _write_full_backup. memory: the project's memory records go in memory.json (its personal
    records never do). run_id: the export's own run, whose temporary file it writes."""
    with _listing(store, held):  # from the read until its files are held, collection removes none
        data = db.read(lambda conn: _project_records(conn, project_id, memory))
        if data is None:
            raise BackupError(404, "not_found", "No such project")
        if store is not None and held is not None:  # the papers' files, read later: none is collected meanwhile
            held.enter_context(store.hold([v["file_sha256"] for m in data["materials"] for v in m["versions"]
                                             if v["file_sha256"]]))
    if data["project"]["sensitivity"] in SENSITIVE and not passphrase:
        raise BackupError(400, "passphrase_required", "A Private or Local only project needs a passphrase")
    entries = [("project.json", _json({"format": "scholia-project-export", "version": 1, "app_version": APP_VERSION,
                                       "exported_at": utc_now(), "project": data["project"]})),
               ("conversations.json", _json(data["conversations"]))]
    # Names in a zip are readable without its passphrase, so files are named by id, never by title.
    titles = {material["id"]: material["title"] for material in data["materials"]}  # this project's papers only
    for conversation in data["conversations"]:
        entries.append((f"conversations/{conversation['id']}.md", _conversation_markdown(conversation, language,
                                                                                          titles)))
    if data["artifacts"]:
        entries.append(("artifacts.json", _json(data["artifacts"])))
        for artifact in data["artifacts"]:
            entries.append((f"artifacts/{artifact['id']}.md", _artifact_markdown(artifact)))
    content = db.data_dir / "content"
    if data["materials"]:
        for material in data["materials"]:
            for version in material["versions"]:
                path = content / version["file_sha256"][:2] / version["file_sha256"] if version["file_sha256"] else None
                if path is not None and path.is_file():
                    extension = mimetypes.guess_extension(version["media_type"] or "") or ""
                    version["file"] = f"materials/{material['id']}/v{version['seq']}{extension}"
                    entries.append((version["file"], path))
                else:
                    version["file"] = None  # metadata only, or the file is missing
        entries.append(("materials.json", _json(data["materials"])))
    if data.get("memory"):
        entries.append(("memory.json", _json(data["memory"])))
    folder = db.data_dir / "projects" / project_id
    for name in SETTINGS_FILES:
        path = folder / name
        if path.is_file() and not path.is_symlink():
            raw = path.read_bytes()
            raw = known_only(raw) if name == "config.toml" else raw  # only what the app reads: nothing typed in by hand
            if raw is not None:
                entries.append((f"settings/{name}", raw))
    record = {"encrypted": passphrase is not None, "conversations": len(data["conversations"]),
              "turns": sum(len(c["turns"]) for c in data["conversations"]), "artifacts": len(data["artifacts"]),
              "materials": len(data["materials"]), "memory": len(data.get("memory") or [])}
    path = _write_zip(destination, f"scholia-project-{project_id[:8]}", entries, passphrase,
                      stop=stop or (lambda: db.closed), archive=archive, progress=progress, run_id=run_id,
                      audit=lambda file: db.write(lambda conn: conn.execute(  # its destination, never content
                          "INSERT INTO audit_log (event, project_id, data) VALUES ('project_export', ?, ?)",
                          (project_id, json.dumps({"file": str(file), **record})))))
    # The settings files were read while the project existed only if it still does: it is deleted record first.
    try:
        exists = db.read(lambda conn: conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone())
    except BaseException:  # the app closing, say: not a finished export
        path.unlink(missing_ok=True)
        raise
    if not exists:
        path.unlink(missing_ok=True)
        raise BackupError(404, "not_found", "No such project")
    return {"ok": True, "file": str(path), **record, "size": path.stat().st_size}


def _project_records(conn, project_id, memory=True):
    """Everything an export holds from the database, read in one transaction, or None. memory: the project's own memory
    records, every version, with their sources (S1-21a)."""
    def rows(sql, *args):
        cursor = conn.execute(sql, args)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    projects = rows("SELECT id, name, kind, sensitivity, review_lock, review_venue, target_venue, created_at,"
                    " updated_at FROM projects WHERE id = ?", project_id)
    if not projects:
        return None
    conversations = rows("SELECT id, title, title_source, created_at, updated_at FROM conversations"
                         " WHERE project_id = ? ORDER BY created_at, id", project_id)
    for conversation in conversations:
        # run_id: what a memory record's turn source names (M2 audit 6 F3)
        conversation["turns"] = rows(
            "SELECT t.run_id, t.seq, t.author, t.user_message AS message, t.answer, r.status, r.cancel_reason,"
            " t.reason_code, r.settled_cost_usd AS cost_usd, t.accounting, r.started_at, r.finished_at,"
            " t.retry_of_run_id AS continues FROM turns t JOIN runs r ON r.id = t.run_id"
            " WHERE t.conversation_id = ? ORDER BY t.seq", conversation["id"])
        for turn in conversation["turns"]:
            for key in ("message", "answer", "accounting"):
                turn[key] = json.loads(turn[key]) if turn[key] else None
            _turn_records(conn, turn, rows, project_id)
        conversation["queued"] = budgets.queued(conn, conversation["id"])  # the researcher's messages waiting to send
    materials = rows("SELECT id, title, csl, source, source_key, evidence_type, proposed_by, resolved_at, checked_at,"
                     " checked_by, retraction, created_at, updated_at FROM materials WHERE project_id = ?"
                     " ORDER BY created_at, id", project_id)
    for material in materials:
        material["csl"] = json.loads(material["csl"]) if material["csl"] else None
        material["versions"] = rows(
            "SELECT v.seq, v.file_sha256, v.is_current, coalesce(v.media_type, c.media_type) AS media_type, v.created_at"
            " FROM material_versions v"
            " LEFT JOIN content_files c ON c.sha256 = v.file_sha256 WHERE v.material_id = ? ORDER BY v.seq",
            material["id"])
    artifacts = rows("SELECT id, kind, title, language, citation_style, template_id, authors, venue, doc, doc_rev,"
                     " created_at, updated_at FROM artifacts WHERE project_id = ? ORDER BY created_at, id", project_id)
    for artifact in artifacts:
        artifact["authors"], artifact["doc"] = json.loads(artifact["authors"]), json.loads(artifact["doc"])
    records = rows("SELECT id, type, content, structured, status, valid_from, valid_to, version, supersedes_id,"
                   " created_at, updated_at FROM memory_records WHERE scope = 'project' AND project_id = ?"
                   " ORDER BY created_at, id", project_id) if memory else []
    for record in records:
        record["structured"] = json.loads(record["structured"]) if record["structured"] else None
        record["sources"] = rows("SELECT source_kind AS kind, source_id AS id FROM memory_sources WHERE memory_id = ?"
                                 " ORDER BY source_kind, source_id", record["id"])
    return {"project": projects[0], "conversations": conversations, "materials": materials, "artifacts": artifacts,
            "memory": records}


def _turn_records(conn, turn, rows, project_id):
    """What else a turn's record holds that its export needs (M2 audit 6 F3; ticket 16: readable without the app). The
    steering notes, the researcher's own words in the turn: each read by a step, or, while the record has the turn
    running, not read yet (pending); one its turn ended without reading is queued by that end in the same transaction,
    so it is a waiting message instead, and never both (budgets.queue_unread_notes; PR 59 batch 1). Its asks
    and their answers: an agent's own question and option labels are model text kept only while its run runs, so an
    ask of a finished turn names its options by number. Its answer's citations, as its chips read them now (one
    removed since is removed), so each marker resolves to its paper (materials.json, by id), version, passage, quote and
    page, with its existence and support checks; of
    another project's paper (a conversation moved here may cite one) only its id and the checks, as the export carries
    nothing of another project's."""
    run_id, carried = turn["run_id"], budgets.carried_notes(conn, turn["run_id"])
    turn["steering"], turn["asks"], asks = [], [], {}
    for seq, at, kind, data in conn.execute(
            "SELECT seq, at, type, data FROM run_events WHERE run_id = ?"
            " AND type IN ('steering_note', 'ask', 'ask_answered') ORDER BY seq", (run_id,)):
        data = json.loads(data)
        if kind == "steering_note":
            state = "read" if seq in carried else "pending" if turn["status"] == "running" else None
            if state and data.get("text"):
                turn["steering"].append({"text": data["text"], "state": state, "at": at})
        elif "options" in data:  # the ask; else its answer (asks.asked)
            asks[data["ask_id"]] = {"kind": data["kind"], "options": data["options"],
                                    "params": data.get("params") or {}, "asked_at": at, "answer": None}
            turn["asks"].append(asks[data["ask_id"]])
        elif data.get("ask_id") in asks:
            answer = {k: data[k] for k in ("by", "option", "text", "withdrawn") if k in data}
            asks[data["ask_id"]]["answer"] = {**answer, "at": at}
    # what is drawn from the paper itself: of this project's papers, and kept by one whose paper was deleted
    own = "CASE WHEN c.material_id IS NULL OR m.project_id = ?1 THEN {} END"
    turn["citations"] = rows(
        "SELECT c.id, json_extract(c.context, '$.marker') AS marker, json_extract(c.context, '$.sentence') AS sentence,"
        f" c.material_id, {own.format('v.seq')} AS material_version, {own.format('c.passage_id')} AS passage_id,"
        f" {own.format('p.ordinal')} AS passage, {own.format('c.quote')} AS quote, {own.format('c.page')} AS page,"
        f" {own.format('c.evidence_type')} AS evidence_type, c.existence, c.support, c.checked_at FROM citations c"
        " LEFT JOIN materials m ON m.id = c.material_id"
        " LEFT JOIN material_versions v ON v.id = c.material_version_id LEFT JOIN passages p ON p.id = c.passage_id"
        " WHERE c.owner_kind = 'answer' AND c.owner_id = ?2 ORDER BY c.rowid", project_id, run_id)
    # as its chip reads now (the conversation read's overlay, T7): one removed since is removed, with no verdict, quote
    # or passage shown as current (PR 63's phase B internal review)
    from backend import answers  # it imports what imports this module
    now = answers.resolve_now(conn, [c["id"] for c in turn["citations"]])
    for c in turn["citations"]:
        if c["existence"] == "ok" and now.get(c["id"]) == "source_removed":
            c.update(existence="source_removed", support="unchecked", quote=None, passage_id=None, passage=None)


def _conversation_markdown(conversation, language="en", titles=None):
    """A conversation as Markdown, its headings in language (section 12)."""
    def text(key, **params):
        return i18n.render(f"export.{key}", language, **params)

    lines = [f"# {conversation['title'] or text('untitled')}", ""]
    for turn in conversation["turns"]:
        author = text("researcher" if turn["author"] == "researcher" else "other_conversation")
        lines += [f"## {author} ({turn['started_at']})", "", (turn["message"] or {}).get("text", ""), ""]
        # the notes and asks in the order they were said, before the answer they shaped
        said = []
        for note in turn.get("steering", []):
            key = "note_pending" if note.get("state") == "pending" else "note"
            said.append((note["at"], f"*{text(key, text=note['text'])}*"))
        for ask in turn.get("asks", []):
            answer = ask["answer"] or {}
            reply = answer.get("text") or answer.get("option")
            said.append((ask["asked_at"], f"*{text('asked', kind=ask['kind'], answer=reply)}*" if reply
                         else f"*{text('asked_unanswered', kind=ask['kind'])}*"))
        for _, line in sorted(said, key=lambda item: item[0]):
            lines += [line, ""]
        if turn["answer"]:
            lines += ["## Scholia", "", turn["answer"].get("text", ""), ""]
            if turn["answer"].get("cut"):  # stopped at the model's output limit
                lines += [f"*{text('cut')}*", ""]
            cited = [c for c in turn.get("citations", []) if c["marker"]]
            if cited:  # each marker with its paper, page and quote, so the answer reads without the app
                lines += [f"### {text('sources')}", ""]
                for c in cited:
                    where = ", ".join(part for part in ((titles or {}).get(c["material_id"]),
                                                        text("page", page=c["page"]) if c["page"] is not None else None)
                                      if part)
                    quote = f": “{c['quote']}”" if c["quote"] else ""
                    lines.append(f"- {c['marker']}" + (f" {where}" if where else "") + quote)
                lines.append("")
        elif turn["status"] != "running":
            status = text(f"status.{turn['status']}")
            lines += [f"*{text('no_answer', status=status)}*", ""]
    if conversation.get("queued"):
        lines += [f"## {text('waiting')}", ""]
        for queued in conversation["queued"]:
            lines += [queued["text"], ""]
    return _utf8("\n".join(lines))


def _artifact_markdown(artifact):
    """ponytail: an artifact's text, paragraph by paragraph, until S1-23's document model brings
    its own Markdown export (headings, lists, citations)."""
    blocks, stack = [], [artifact["doc"]]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if isinstance(node.get("text"), str):
                blocks.append(node["text"])
            stack.extend(reversed(node.get("content") or []))
        elif isinstance(node, list):
            stack.extend(reversed(node))
    return _utf8("\n\n".join([f"# {artifact['title']}", *blocks])) + b"\n"


def _json(value):
    return _utf8(json.dumps(value, ensure_ascii=False, indent=2))


def _utf8(text):
    """An export's text as UTF-8, each half of a surrogate pair the replacement character: a record a build before PR
    57 stored with one (its JSON's escape) failed its project's export whole (PR 63's Fable recheck)."""
    return re.sub("[\ud800-\udfff]", "\ufffd", text).encode("utf-8")


# Files


def _pyzipper():
    """pyzipper, imported when a zip file is first written or read rather than at launch: as it
    loads, pycryptodomex runs file(1) once to learn the interpreter's word size."""
    import pyzipper
    return pyzipper


def _destination(text, data_dir):
    """The folder a full backup or export goes to: absolute, existing, and outside the data folder."""
    path = Path(text)
    if not path.is_absolute():
        raise BackupError(400, "invalid_destination", "Choose a folder by its full path")
    if not path.is_dir():
        raise BackupError(400, "destination_not_found", "The destination folder does not exist")
    resolved = path.resolve()
    if resolved.is_relative_to(Path(data_dir).resolve()):
        raise BackupError(400, "destination_in_data_folder", "Choose a folder outside Scholia's data folder")
    return resolved


def _staging(data_dir):
    """A new owner-only folder under backups/STAGING, on the data folder's disk, for one restore or backup."""
    backups = Path(data_dir) / "backups"
    _mkdir_private(backups)
    _mkdir_private(backups / STAGING)
    folder = backups / STAGING / uuid.uuid4().hex
    os.mkdir(folder, 0o700)
    return folder


def _free_name(destination, prefix, stamp):
    name, n = f"{prefix}-{stamp}.zip", 1
    while _exists(destination / name) or _exists(destination / f".{name}.tmp"):
        n += 1
        name = f"{prefix}-{stamp}-{n}.zip"
    return destination / name


def _publish(tmp, final):
    """Give the written file tmp the name final too, or raise FileExistsError when something is
    there, leaving nothing of its own at final when it raises: a hard link; on a file system
    without them (exFAT, some shares), final is taken first, exclusively, then replaced by tmp."""
    try:
        os.link(tmp, final)
    except FileExistsError:
        raise
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK):
            raise
        os.close(os.open(final, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        try:
            os.rename(tmp, final)
        except BaseException:
            final.unlink(missing_ok=True)  # its own empty file
            raise


def _temporary_name(run_id):
    """The hidden name archive run run_id writes its file under until it is complete; None for an id not of the
    form the app gives runs, so no other name can be built from a record."""
    return f".scholia-{run_id}.zip.tmp" if isinstance(run_id, str) and re.fullmatch(_UUID, run_id) else None


def _remove_temporary(destination, run_id):
    """Remove the temporary file archive run run_id left unfinished in destination (an absolute path, as text): that
    one name, only if it is a regular file, checked and removed through the folder's handle without following a link,
    and the folder synced after. The file is never opened, the folder never listed. Raises no Exception: any failure
    leaves it, logged without a path (a BaseException still passes, the folder's handle closed)."""
    try:
        name = _temporary_name(run_id)
        if name is None or not isinstance(destination, str) or not os.path.isabs(destination):
            raise ValueError("not a run or folder the app records")
        folder = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with contextlib.suppress(FileNotFoundError):  # never made, or removed already
                if stat.S_ISREG(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=folder)
                    with contextlib.suppress(OSError):  # best effort, so the name stays gone after a power loss
                        if hasattr(fcntl, "F_FULLFSYNC"):
                            fcntl.fcntl(folder, fcntl.F_FULLFSYNC)  # as _fsync does: the drive's cache too
                        else:
                            os.fsync(folder)
        finally:
            with contextlib.suppress(OSError):  # after its removal, or a failure said below: never a file left
                os.close(folder)
    except Exception as error:  # its folder not there (a disk not plugged in), the removal refused, a bad record
        log.warning("an interrupted archive's temporary file was left (%s)", type(error).__name__)


def _start_removal(destination, run_id):
    """_remove_temporary in a daemon thread, not waited for: a folder that does not answer (a share gone) holds neither
    the caller, a run's final transaction on the database's one writer, nor the process's exit, which never waits for
    such a thread. Raises no Exception."""
    try:
        threading.Thread(target=_remove_temporary, args=(destination, run_id), name="scholia-archive-removal",
                         daemon=True).start()
    except Exception as error:  # a thread that could not start
        log.warning("an interrupted archive's temporary file was left (%s)", type(error).__name__)


def _write_zip(destination, prefix, entries, passphrase, *, stop, audit, archive=None, progress=None, run_id=None):
    """Write entries [(name, bytes or a file's path)] to a new zip file in destination, owner-only:
    AES-encrypted with passphrase when given. audit(path) records it first, before anything is
    written there, so no file ever leaves the data folder unrecorded; a failure afterwards leaves
    the record of an attempt. It is written under a temporary name (_temporary_name of run_id, the run
    writing it; of a fresh id when it gives none) and given its name when complete and synced, never
    replacing a file that appeared there meanwhile (it takes the next free name, recorded too); on any
    failure, what was written there is removed. stop() is checked before each
    entry and chunk, and before the file is named; when true (the app is closing, or the run was
    cancelled), it stops with 503 closing. progress(done, total), if given, counts entries. archive (see
    Archives) is given when it is written without a passphrase: the file is made, written and named
    only through it, unbuffered, and once it is stopped it writes nothing more and its file is
    removed, with 400 passphrase_required. Returns the file's path."""
    def go_on():
        if stop():
            raise DatabaseClosedError("the app is closing; the file was not finished")

    held = archive.writing if archive is not None else contextlib.nullcontext

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    final = _free_name(destination, prefix, stamp)
    # A temporary name of its own, removed on failure only once this call has made it.
    tmp, made, published = destination / (_temporary_name(run_id) or _temporary_name(str(uuid.uuid4()))), False, False
    audit(final)
    pyzipper = _pyzipper()
    options = {"encryption": pyzipper.WZ_AES} if passphrase else {}
    try:
        go_on()
        with held():
            raw = open(tmp, "xb", buffering=0 if archive is not None else -1,
                       opener=lambda path, flags: os.open(path, flags, 0o600))
        with raw:
            made = True
            out = _Guarded(raw, archive) if archive is not None else raw
            zipped = pyzipper.AESZipFile(out, "w", compression=pyzipper.ZIP_DEFLATED, **options)
            try:
                with zipped:
                    if passphrase:
                        zipped.setpassword(passphrase.encode("utf-8"))
                    for done, (entry_name, source) in enumerate(entries):
                        if progress is not None:
                            progress(done, len(entries))
                        go_on()
                        info = zipped.zipinfo_cls(entry_name, date_time=datetime.now().timetuple()[:6])
                        info.external_attr = 0o600 << 16
                        info.compress_type = pyzipper.ZIP_DEFLATED
                        info.file_size = len(source) if isinstance(source, bytes) else source.stat().st_size
                        with zipped.open(info, "w") as target:
                            if isinstance(source, bytes):
                                target.write(source)
                                continue
                            with open(source, "rb") as file:
                                while chunk := file.read(_CHUNK):
                                    go_on()
                                    target.write(chunk)
                        go_on()
            except BaseException:
                zipped.fp = None  # failed: its file is removed, and nothing is written to it, even when collected
                raise
        _fsync(tmp)
        go_on()
        while True:
            try:
                with held():  # once named, it is complete: a change waiting for it comes after
                    _publish(tmp, final)
                published = True
                tmp.unlink(missing_ok=True)  # its other name, when linked
                break
            except FileExistsError:  # a file someone put there meanwhile: never replaced
                final = _free_name(destination, prefix, stamp)
                audit(final)
        _fsync(destination)
    except BaseException as error:
        if made:
            with contextlib.suppress(OSError):  # a failed removal never takes the error's place nor skips the next
                tmp.unlink(missing_ok=True)
        if published:  # but its folder could not be synced: not a backup
            final.unlink(missing_ok=True)
        if isinstance(error, DatabaseClosedError):
            raise BackupError(503, "closing", "The app is closing") from None
        if archive is not None and archive.stopped:  # whatever unwinding raised once its writes were refused
            raise BackupError(400, "passphrase_required", "A project in it was made Private or Local only") from None
        raise
    return final
