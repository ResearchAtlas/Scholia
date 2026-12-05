"""The desktop app: one window over the backend, served on a loopback port.

Order matters. The data folder's lock is taken first, before the log is opened
or anything else touches the folder, so a second instance stops without writing
there; the operating system releases the lock when the process ends, however it
ends, and nothing reads a process id from the file. Then the log, then the
server on a port of this machine only, then the window. Closing the window or
quitting while work runs asks first (quit_question). Closing the window stops
admissions, cancels what is running with a bounded wait, and stops the server.

Launching the server directly (uvicorn) against a data folder the app also uses
is not supported: only this entry takes the lock.
"""

import asyncio
import contextlib
import ctypes
import errno
import fcntl
import functools
import logging
import os
import secrets
import socket
import stat
import sys
import threading
import time
from pathlib import Path

from backend import whole_json as json

APP_NAME = "Scholia"
LOCK_FILE = "scholia.lock"
SESSION_FILE = "session.json"  # owner-only: this launch's origin and session, for this account's native clients
START_SECONDS = 30
STOP_SECONDS = 15
ALREADY_OPEN = (
    "<!doctype html><meta charset=utf-8><title>Scholia</title>"
    "<body style='font:15px -apple-system,sans-serif;padding:24px'>"
    "<p>Scholia is already open.</p><p>Scholia 已经打开。</p>"
)
# What the app asks before quitting while work runs (slice-1 spec F11), in each interface language. A line's two
# forms are for one and for several; no line says anything of a run's content, a project or a paper.
QUIT_QUESTION = {
    "en": {
        "heading": "Quit Scholia?",
        "turns": ("An answer being written will be cut off. You can continue it later.",
                  "{count} answers being written will be cut off. You can continue them later."),
        "again": ("A background run will stop and start again the next time Scholia opens.",
                  "{count} background runs will stop and start again the next time Scholia opens."),
        "archives": ("A backup or export being written will stop and will not be finished.",
                     "{count} backups or exports being written will stop and will not be finished."),
        "unfinished": ("A background run will stop and will not be finished.",
                       "{count} background runs will stop and will not be finished."),
        "quit": "Quit",
        "cancel": "Cancel",
    },
    "zh-CN": {
        "heading": "要退出 Scholia 吗？",
        "turns": ("正在生成的回答会被中断，之后可以继续。",
                  "{count} 个正在生成的回答会被中断，之后可以继续。"),
        "again": ("一项后台任务会停止，下次打开 Scholia 时重新开始。",
                  "{count} 项后台任务会停止，下次打开 Scholia 时重新开始。"),
        "archives": ("正在写入的备份或导出会停止，不会完成。",
                     "{count} 个正在写入的备份或导出会停止，不会完成。"),
        "unfinished": ("一项后台任务会停止，不会完成。",
                       "{count} 项后台任务会停止，不会完成。"),
        "quit": "退出",
        "cancel": "取消",
    },
}
# Their passphrase is held in memory only: the next launch ends them interrupted (backups.register).
ARCHIVES = ("full_backup", "project_export")

log = logging.getLogger(__name__)
_open_app = {}  # the state of the app whose window is open (_run_app), which the window's quit question reads


class UnsafeDataFolderError(RuntimeError):
    """The data folder holds something Scholia will not open, such as a link."""


def data_folder() -> Path:
    """~/Library/Application Support/Scholia on macOS."""
    import platformdirs

    return Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))


def take_lock(data_dir) -> int | None:
    """Take the data folder's lock. Returns its file descriptor, to keep open while
    the app runs, or None when another instance holds it. The folder is checked first
    (no other account can replace what it holds), and the lock file is opened without
    following a link; one that is not a regular file of this account's, or carries an
    access rule letting others in, is refused (UnsafeDataFolderError); so is one another
    account could open, left as it is so every launch refuses it, since such an account
    could hold the lock: Scholia keeps its lock file owner-only, so it is never another
    Scholia's. Removing it lets the next launch make a new one."""
    data_dir = Path(data_dir)
    if ".." in data_dir.parts:  # checked as written, so walked as written: no parts that go back
        raise UnsafeDataFolderError("Scholia will not open its data folder: its path goes back up (..)")
    _check_ancestors(data_dir)  # before anything is made
    data_dir.parent.mkdir(parents=True, exist_ok=True)
    _check_ancestors(data_dir)  # and the folders just made
    try:
        os.mkdir(data_dir, 0o700)
    except FileExistsError:
        pass
    if os.path.islink(data_dir):  # its target could be swapped after the check: never used
        raise UnsafeDataFolderError("Scholia will not open its data folder: the folder itself is a link")
    _check_folder(data_dir, os.getuid())
    try:
        fd = os.open(data_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as error:
        problem = _LINK if error.errno == errno.ELOOP else "its lock file cannot be opened"
        raise UnsafeDataFolderError(f"Scholia will not open its data folder: {problem}") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or _acl_problem(data_dir / LOCK_FILE):
        os.close(fd)
        raise UnsafeDataFolderError("Scholia will not open its data folder: its lock file is not its own")
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.close(fd)
        raise UnsafeDataFolderError(
            f"Scholia will not open its data folder: other accounts could open its lock file; remove {LOCK_FILE}")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def _check_ancestors(data_dir) -> None:
    """Refuse a data folder another account could move or swap. The path above it is
    resolved one part at a time, as the system does, and every folder and link met on the
    way (those a link leads through included) must be this account's or the system's; every
    folder must be writable by no other account unless sticky (as /tmp is: others cannot
    move what is not theirs), with no access rule letting others in. Then the path keeps
    naming the folder that was checked. Parts that do not exist yet are not checked; they
    are made by this account under a checked folder."""
    _resolve_checked(Path(os.path.abspath(data_dir)).parent, os.getuid(), [0])


def _resolve_checked(path, uid, links):
    current = Path(path.anchor)
    _check_folder(current, uid)
    for part in path.parts[1:]:
        candidate = current / part
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            return None  # made later, by this account, under current
        if info.st_uid not in (uid, 0):
            raise UnsafeDataFolderError("Scholia will not open its data folder: a folder above it is another account's")
        if stat.S_ISLNK(info.st_mode):
            links[0] += 1
            if links[0] > 32:
                raise UnsafeDataFolderError("Scholia will not open its data folder: too many links above it")
            target = Path(os.readlink(candidate))
            current = _resolve_checked(target if target.is_absolute() else current / target, uid, links)
            if current is None:
                return None
            continue
        _check_folder(candidate, uid)
        current = candidate
    return current


def _check_folder(folder, uid) -> None:
    info = os.lstat(folder)
    if info.st_uid not in (uid, 0):
        raise UnsafeDataFolderError("Scholia will not open its data folder: a folder above it is another account's")
    if stat.S_IMODE(info.st_mode) & 0o022 and not info.st_mode & stat.S_ISVTX:
        raise UnsafeDataFolderError("Scholia will not open its data folder: other accounts could move it")
    if _acl_problem(folder):
        raise UnsafeDataFolderError("Scholia will not open its data folder: an access rule above it lets others in")


def narrow_tree(data_dir) -> None:
    """Narrow an existing data folder to owner-only (folders to at most 0700, files to at
    most 0600, never broadening a mode) before anything in it is opened, or refuse it.

    The data folder itself must not be a link (its target could be swapped after this
    check; S1-12 provides choosing another place). The walk refuses the folder
    (UnsafeDataFolderError) when what it holds may have been changed by another account,
    since a reader of settings, keys or instructions would trust it: a link (the app never
    makes one there), an item another account owns, an item other accounts could write
    (group or other write; left as it is, so the folder stays refused until the
    researcher checks and narrows it), an access-control entry that allows someone in,
    or a folder that cannot be listed, whose contents cannot be checked. The walk narrows
    everything else it reaches before it refuses."""
    if os.path.islink(data_dir):
        raise UnsafeDataFolderError("Scholia will not open its data folder: the folder itself is a link")
    pending, problem = [os.fspath(data_dir)], None
    while pending:
        folder = pending.pop()
        found = _narrow(folder, 0o700)
        problem = problem or found
        if found == _LINK:  # put there meanwhile: never listed
            continue
        try:
            entries = list(os.scandir(folder))
        except FileNotFoundError:  # removed meanwhile
            continue
        except PermissionError:
            problem = problem or "a folder in it cannot be listed"
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
            else:
                found = _narrow(entry.path, 0o600)  # every file is narrowed, whatever was found before
                problem = problem or found
    if problem:
        raise UnsafeDataFolderError(f"Scholia will not open its data folder: {problem}")


_LINK = "it holds a link"


def _narrow(path, mask):
    """Narrow path's mode to mask, unless another account may have changed it. Returns why
    it is unsafe, or None. ponytail: lstat, then chmod; the folder above is checked first,
    so nobody else can swap in a link between the two."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:  # removed meanwhile
        return None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return _LINK
    if info.st_uid != os.getuid():
        return "it holds an item another account owns"
    if mode & 0o022:
        return "other accounts could change what it holds"
    found = _acl_problem(path)
    if found:
        return found
    if mode & ~mask:
        os.chmod(path, mode & mask, follow_symlinks=False)
    return None


@functools.cache
def _libc():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_link_np.restype = ctypes.c_void_p
    libc.acl_get_link_np.argtypes = [ctypes.c_char_p, ctypes.c_int]
    libc.acl_to_text.restype = ctypes.c_void_p
    libc.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    libc.acl_free.argtypes = [ctypes.c_void_p]
    return libc


def _acl_problem(path):
    """Why path's macOS access-control list is unsafe, or None: an entry that allows
    something (inherited or inheritable ones included) can let another account in whatever
    the mode says, and a list that cannot be read cannot be checked. Deny entries are
    harmless."""
    if sys.platform != "darwin":
        return None
    acl = _libc().acl_get_link_np(os.fsencode(path), 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        return None if ctypes.get_errno() == errno.ENOENT else "its access rules cannot be checked"  # ENOENT: none
    try:
        text = _libc().acl_to_text(acl, None)
        if not text:
            return "its access rules cannot be checked"
        try:
            entries = ctypes.string_at(text).splitlines()[1:]  # after the "!#acl 1" header
        finally:
            _libc().acl_free(text)
    finally:
        _libc().acl_free(acl)
    # An entry is tag:qualifier...:id:kind[,flags]:permissions; kind is allow or deny.
    if any(len(fields) < 5 or fields[-2].split(b",")[0] != b"deny" for fields in (e.split(b":") for e in entries if e)):
        return "an access rule lets other accounts in"
    return None


def frontend_folder() -> Path:
    """The built interface: inside the app bundle, or frontend/dist in a checkout."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "frontend"
    return Path(__file__).resolve().parents[1] / "frontend" / "dist"


def run(data_dir, open_window, *, keyring_backend=None, transport=None, listening=lambda sock: None) -> int:
    """Run the app until open_window(url) returns (the window closed). url carries this
    launch's session in its fragment (see local_guard). data_dir is the default data
    folder, which may record that the researcher chose another (see data_folder).

    A data folder Scholia will not open (synced, on a network, unsafe, or a chosen one
    that is not there, holds another application's or a newer version's database, or
    holds one that could not be checked) is not touched: the window shows why, through
    data_folder's limited app, and the researcher can choose another place for the next
    launch. The default folder's
    database is checked as it opens, as before (a newer one is refused).

    Returns 0, or 1 when the data folder was not opened (another instance holds it, or
    it was refused). The keyword arguments are for tests: a credential store, a
    transport for outbound requests, and a hook given the listening socket.
    """
    from backend import data_folder

    default = Path(data_dir)
    try:
        data_dir = data_folder.located(default)
        problem = data_folder.synced(data_dir)
        if problem:
            return _serve_limited(default, data_dir, "synced", problem, open_window, listening)
        if data_dir != default and not data_dir.is_dir():  # a disk that is not connected: never made anew
            return _serve_limited(default, data_dir, "missing", "the folder is not there", open_window, listening)
        held = data_folder.database_problem(data_dir) if data_dir != default else None
        if held:  # before the lock: nothing is written there
            return _serve_limited(default, data_dir, *held, open_window, listening)
        lock = take_lock(data_dir)
    except UnsafeDataFolderError as error:
        return _serve_limited(default, data_dir, "unsafe", str(error), open_window, listening)
    if lock is None:
        open_window(None)  # shows that the app is already open
        return 1
    try:
        narrow_tree(data_dir)
    except UnsafeDataFolderError as error:
        os.close(lock)
        return _serve_limited(default, data_dir, "unsafe", str(error), open_window, listening)
    backend = []  # the app's state and its server's loop, once it starts (see _run_app)
    try:
        return _serve(data_dir, open_window, keyring_backend, transport, listening, backend)
    finally:
        # Released only on positive evidence that nothing of this launch still uses the folder: the app closed
        # everything (its harness, the search index with its writer, the database) and every worker it started
        # ended. Otherwise (a backend that outlived its bounded wait, a close that failed, a server that ended
        # abnormally) the lock is held until the process ends, which releases it, so no other launch opens the folder.
        if all(state.get("closed") and loop.get("drained") for state, loop in backend):
            os.close(lock)


def _serve(data_dir, open_window, keyring_backend, transport, listening, backend):
    from backend import logs
    from backend.app import create_app
    from backend.settings import write_private

    def app_for(origin, session):
        write_private(data_dir / SESSION_FILE, json.dumps({"origin": origin, "session": session}).encode())
        return create_app(data_dir, origin=origin, session=session, frontend_dir=frontend_folder(),
                          keyring_backend=keyring_backend, transport=transport)

    handler = logs.configure(data_dir)
    try:
        return _run_app(app_for, open_window, listening, backend)
    finally:
        with contextlib.suppress(FileNotFoundError):  # this launch's session ends with it
            os.unlink(data_dir / SESSION_FILE)
        logging.getLogger().removeHandler(handler)
        handler.close()


def _serve_limited(default, data_dir, problem, reason, open_window, listening):
    """Show why the data folder was not opened, writing nothing there (no log, no session file).
    Returns 1."""
    from backend.data_folder import limited_app

    print(f"Scholia: {reason}", file=sys.stderr)
    _run_app(lambda origin, session: limited_app(default, data_dir, problem, reason, origin=origin, session=session,
                                                 frontend_dir=frontend_folder()), open_window, listening, [])
    return 1


def _run_app(app_for, open_window, listening, backend):
    """Serve app_for(origin, session) on a loopback port, open the window on it, and stop
    the server once the window closes. Returns 0, or 1 when the server did not start. The
    app's state and its server's loop are added to backend as it starts: they say whether it
    ended cleanly (see run)."""
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    listening(sock)
    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
    session = secrets.token_urlsafe(32)  # this launch's: the window and this account's native clients
    app = app_for(origin, session)
    server = uvicorn.Server(uvicorn.Config(
        app, lifespan="on", loop="asyncio", http="h11", ws="none", log_config=None, access_log=False,
        timeout_graceful_shutdown=5))
    loop = {}
    thread = threading.Thread(target=_run_server, args=(server, sock, loop), name="scholia-server", daemon=True)
    backend.append((app.app.state.scholia, loop))
    thread.start()
    if not _wait_started(server, thread, app.app.state.scholia):
        log.error("the backend did not start")
        server.should_exit = True
        thread.join(STOP_SECONDS)
        return 1
    _open_app["state"] = app.app.state.scholia
    try:
        open_window(f"{origin}/#session={session}")  # a fragment never reaches a server
    finally:
        _stop(app, server, thread, loop)
    return 0


def _run_server(server, sock, loop):
    async def main():
        loop["loop"] = asyncio.get_running_loop()
        await server.serve(sockets=[sock])
        await loop["loop"].shutdown_default_executor()  # every worker waited for: asyncio.run stops waiting after 300 s
        loop["drained"] = True

    asyncio.run(main())


def _wait_started(server, thread, state):
    """Wait for the server to start, at most START_SECONDS, not counting the local maintenance
    of opening the database and the daily backup (the app's maintenance times in state): on
    a large folder it is progress, not a hang."""
    began = time.monotonic()
    while not server.started:
        if not thread.is_alive():
            return False
        with state.get("maintenance_lock") or contextlib.nullcontext():  # the clock and the times, as one reading
            now = time.monotonic()
            current = state.get("maintenance_started")
            maintained = state.get("maintenance_seconds", 0.0) + (now - current if current is not None else 0.0)
        if now - began - maintained > START_SECONDS:
            return False
        thread.join(0.05)
    return True


def _stop(app, server, thread, loop):
    """Cancel running work first, so it ends as interrupted by the shutdown, then stop the server."""
    harness = app.app.state.scholia.get("harness")
    if harness is not None and "loop" in loop:
        future = asyncio.run_coroutine_threadsafe(harness.shutdown(timeout=STOP_SECONDS - 5), loop["loop"])
        try:
            future.result(STOP_SECONDS)
        except Exception as error:
            log.warning("cancelling running work at shutdown failed (%s)", type(error).__name__)
    server.should_exit = True
    thread.join(STOP_SECONDS)
    if thread.is_alive():
        log.warning("the backend did not stop within %s s; the process exits anyway", STOP_SECONDS)


def quit_question(state, locale):
    """What to ask before quitting, read from the app's harness now: (message, quit, cancel) in the interface's
    language (the [ui] language setting; "system" follows locale, the system's language, as the interface does), or
    None to quit without asking: nothing runs, or the harness cannot be read (the backend did not start or has
    stopped, or it is stopping or held by a restore: its registry is closed).

    What runs is what the registry holds and has not asked to stop. Each turn, whether being admitted, answered or
    waiting for an answer, is said as cut off with Continue. Each background run whose record says running is said as
    the next launch takes it (tests/lifecycle_contract.py, `restart`), unless it waits for the researcher's answer
    (it does nothing meanwhile, and asks again after a launch): an archive ends interrupted; a model call's run on its
    last attempt with no finished step ends interrupted (spec 6.1, rule 4); every other starts again. The idle daily
    backup, a restore and a model download are not runs the registry holds."""
    from backend.i18n import resolve_language
    from backend.runs import BACKGROUND_ATTEMPTS
    from backend.settings import load_settings

    harness = state.get("harness")
    if harness is None or harness.registry.closed:
        return None
    registry = harness.registry
    held = [active for active in list(registry.runs.values()) if not active.cancel_requested.is_set()]
    ids = [active.run_id for active in held if active.kind == "background"]
    rows = harness.db.read(lambda conn: conn.execute(
        "SELECT workflow, attempts,"
        " EXISTS (SELECT 1 FROM run_events e WHERE e.run_id = r.id AND e.type = 'step_finished')"
        f" FROM runs r WHERE status = 'running' AND waiting IS NOT 'ask' AND id IN ({', '.join('?' * len(ids))})",
        ids).fetchall()) if ids else []
    archives = sum(workflow in ARCHIVES for workflow, _, _ in rows)
    unfinished = sum(workflow not in harness.workflows and attempts >= BACKGROUND_ATTEMPTS and not stepped
                     for workflow, attempts, stepped in rows)
    counts = {"turns": sum(active.kind == "turn" and active.run_id not in registry.finished for active in held),
              "again": len(rows) - archives - unfinished, "archives": archives, "unfinished": unfinished}
    if not any(counts.values()):
        return None
    texts = QUIT_QUESTION[resolve_language(load_settings(harness.data_dir).values["ui"]["language"], locale)]
    lines = [texts[key][0] if count == 1 else texts[key][1].format(count=count)
             for key, count in counts.items() if count]
    return "\n".join([texts["heading"], *lines]), texts["quit"], texts["cancel"]


def closing_handler(window, question, ask):
    """The window's closing handler. pywebview calls it on the main thread both when the window is closed and when the
    app is quit from its menu or with Cmd-Q (webview/platforms/cocoa.py: windowShouldClose_ and
    applicationShouldTerminate_, through BrowserView.should_close), and keeps the app open when it returns False.
    question() is what to ask (quit_question) or None; ask(message, quit, cancel) shows it and says whether to quit.
    Accepted, the window is closed (destroy) and the quit refused, so it ends as a closed window does, through _stop:
    a quit let through ends the process inside AppKit, where _stop never runs. Only one prompt is ever up, and a
    question or dialog that fails lets the close go on as before."""
    asking = threading.Lock()

    def closing():
        if not asking.acquire(blocking=False):  # a prompt is up, or the window is closing already
            return False
        try:
            asked = question()
            if asked is not None and not ask(*asked):
                asking.release()  # declined: nothing was stopped, and the next close asks again
                return False
        except Exception as error:
            log.warning("quitting without asking about running work (%s)", type(error).__name__)
            return True
        if asked is None:
            return True
        window.destroy()
        return False

    return closing


def _ask(message, quit, cancel):
    """The dialog pywebview's own close confirmation shows, on this, the main thread (BrowserView.should_close):
    Window.create_confirmation_dialog would wait for this thread to show it, and never return."""
    from webview.platforms.cocoa import BrowserView

    return BrowserView.display_confirmation_dialog(quit, cancel, message)


def _system_locale():
    """The system's first preferred language, which WebKit's navigator.language, the interface's "system", follows."""
    import Foundation

    return next(iter(Foundation.NSLocale.preferredLanguages()), None)


class WindowApi:
    """What the interface may ask of the window (pywebview's js_api, as window.pywebview.api):
    only to choose a folder, for a full backup, an export or the data folder, and a model file to
    import. A browser has no such bridge; there the interface takes a typed path."""

    def choose_folder(self):
        """The folder the researcher picked in the system's dialog, or None if cancelled."""
        import webview

        chosen = webview.windows[0].create_file_dialog(webview.FileDialog.FOLDER)
        return chosen[0] if chosen else None

    def choose_model_file(self):
        """The model file (GGUF) the researcher picked in the system's dialog, or None if cancelled."""
        import webview

        chosen = webview.windows[0].create_file_dialog(webview.FileDialog.OPEN, file_types=("GGUF (*.gguf)",))
        return chosen[0] if chosen else None


def _webview_window(url):
    import webview  # the window's own network use is loading this app's pages

    if url is None:
        webview.create_window(APP_NAME, html=ALREADY_OPEN, width=420, height=200)
    else:
        window = webview.create_window(APP_NAME, url, width=1280, height=820, min_size=(720, 520), js_api=WindowApi())
        state = _open_app.get("state", {})
        window.events.closing += closing_handler(window, lambda: quit_question(state, _system_locale()), _ask)
    webview.start()


def main(argv=None) -> int:
    return run(data_folder(), _webview_window)
