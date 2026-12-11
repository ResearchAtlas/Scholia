"""Quitting while work runs (slice-1 spec F11): the app asks first, and says what will happen to each kind of work
running; with nothing running it asks nothing.

The question is read from the harness's registry at the moment of the ask (desktop.quit_question), here against a
started app. The close path (desktop.closing_handler) runs with a stand-in window and dialog, and the window's wiring
through desktop.run with a stand-in pywebview: a declined quit stops nothing, and an accepted one ends in the shutdown
a closed window always had. The real window and its dialog are not driven here.
"""

import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import httpx
import pytest

from backend import desktop, i18n
from backend.db import Database, new_id
from backend.runs import BACKGROUND_ATTEMPTS, STALE_CLAIM_SECONDS
from backend.settings import load_settings
from lifecycle_contract import CONTRACT
from network_guard import allow_subprocess, register_server
from scholia_app import KEY, FakeKeyring, MockProvider, background_idle, started, streamed

# Every string of the question, as the owner reviewed it: a change to one is a deliberate change here too.
TEXTS = {
    "en": {
        "quit.heading": "Quit Scholia?",
        "quit.turns.one": "An answer in progress will be cut off. You can continue it later.",
        "quit.turns.other": "{count} answers in progress will be cut off. You can continue them later.",
        "quit.background.one": "A background run will stop. Scholia takes up what it can the next time it opens.",
        "quit.background.other":
            "{count} background runs will stop. Scholia takes up what it can the next time it opens.",
        "quit.archives.one": "A backup or export being written may not be finished.",
        "quit.archives.other": "{count} backups or exports being written may not be finished.",
        "quit.confirm": "Quit",
        "quit.cancel": "Cancel",
    },
    "zh-CN": {
        "quit.heading": "要退出 Scholia 吗？",
        "quit.turns.one": "进行中的回答会被中断，之后可以继续。",
        "quit.turns.other": "{count} 个进行中的回答会被中断，之后可以继续。",
        "quit.background.one": "一项后台任务会停止。下次打开 Scholia 时，能接着做的会接着做。",
        "quit.background.other": "{count} 项后台任务会停止。下次打开 Scholia 时，能接着做的会接着做。",
        "quit.archives.one": "正在写入的备份或导出可能无法完成。",
        "quit.archives.other": "{count} 个正在写入的备份或导出可能无法完成。",
        "quit.confirm": "退出",
        "quit.cancel": "取消",
    },
}
EN = {key.split(".")[1]: TEXTS["en"][key] for key in TEXTS["en"] if key.endswith(".one")}  # each line for one
# Each kind of background run (tests/lifecycle_contract.py, `restart`) as the question says it: an archive's own line
# for the kind whose next launch ends it interrupted, the general one for every other.
SAID = {"interrupted": "archives", "rules": "background", "inputs": "background", "fresh": "background"}


async def _hold(harness, workflow, *, attempts=0, stepped=False, waiting=None, status="running", reason=None,
                recorded=True):
    """A background run of workflow, recorded (unless not) with status, held by the harness as one this process works
    on, with no task yet."""
    run_id = new_id()

    def record(conn):
        (general,) = conn.execute("SELECT id FROM projects WHERE kind = 'general'").fetchone()
        conn.execute("INSERT INTO runs (id, project_id, kind, workflow, attempts, waiting, status, cancel_reason)"
                     " VALUES (?, ?, 'background', ?, ?, ?, ?, ?)",
                     (run_id, general, workflow, attempts, waiting, status, reason))
        if stepped:
            conn.execute("INSERT INTO run_events (run_id, seq, type, data) VALUES (?, 0, 'step_finished', '{}')",
                         (run_id,))

    if recorded:
        await asyncio.to_thread(harness.db.write, record)
    return harness.registry.add_background(run_id)


def _answering(registry, conversation):
    """A turn held as one whose response has started: claimed, and its task at work."""
    claim = registry.claim_turn(conversation)
    claim.task = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
    return claim


def _let_go(registry, held):
    for active in held:
        registry.release(active)
        if active.task is not None:
            active.task.cancel()


def _asked(state, locale="en-US"):
    return asyncio.to_thread(desktop.quit_question, state, locale)  # off the loop, as the window's main thread is


def _english(line):
    return f"Quit Scholia?\n{line}", "Quit", "Cancel"


@pytest.mark.asyncio
async def test_nothing_is_asked_when_no_work_runs(tmp_path):
    async with started(tmp_path / "data") as client:
        await background_idle(client)
        state, harness = client.state, client.state["harness"]
        registry = harness.registry
        assert await _asked(state) is None
        stopped = _answering(registry, "stopped")
        stopped.cancel_requested.set()  # Stop was pressed: it is ending already
        finished = _answering(registry, "finished")
        registry.finished.add(finished.run_id)  # its final record committed, its release still to come
        # In admission: no run written yet; a shutdown now refuses its message and writes nothing
        admitting = registry.claim_turn("admitting")
        stale = registry.claim_turn("stale")  # admitted, but its response was dropped before it started
        stale.admitted = time.monotonic() - STALE_CLAIM_SECONDS - 1
        held = [stopped, finished, admitting, stale,
                await _hold(harness, "model_offer", waiting="ask"),  # waits for the researcher, and asks again later
                await _hold(harness, "extract", status="succeeded"),  # its final record committed, its release to come
                await _hold(harness, "memory", reason="revoked"),  # revoked in its record: the next launch cancels it
                await _hold(harness, "title", recorded=False)]  # held for a record not committed (record_background)
        archive = await _hold(harness, "full_backup")
        archive.cancel_requested.set()
        assert await _asked(state) is None
        live = _answering(registry, "live")
        assert await _asked(state) == _english(EN["turns"])
        registry.closed = True  # stopping, or a restore holds the harness: the app closes as before
        assert await _asked(state) is None
        registry.closed = False
        _let_go(registry, [*held, archive, live])
        assert await _asked(state) is None
    assert desktop.quit_question({}, "en-US") is None  # the backend never started, or has stopped


@pytest.mark.asyncio
async def test_each_kind_of_background_run_is_said_as_the_next_launch_takes_it(tmp_path):
    async with started(tmp_path / "data") as client:
        await background_idle(client)
        state, harness = client.state, client.state["harness"]
        kinds = {workflow: entry for workflow, entry in CONTRACT.items() if entry.kind == "background"}
        assert set(desktop.ARCHIVES) <= set(kinds)
        for workflow, entry in kinds.items():
            # whatever it recorded: what a launch makes of that is not promised (attempts, a finished step)
            for attempts, stepped in ((0, False), (BACKGROUND_ATTEMPTS - 1, False), (BACKGROUND_ATTEMPTS, False),
                                      (BACKGROUND_ATTEMPTS, True)):
                held = await _hold(harness, workflow, attempts=attempts, stepped=stepped)
                assert await _asked(state) == _english(EN[SAID[entry.restart]]), (workflow, attempts, stepped)
                harness.registry.release(held)


@pytest.mark.asyncio
async def test_the_question_counts_each_kind_in_the_interface_language(tmp_path):
    data = tmp_path / "data"
    async with started(data) as client:
        await background_idle(client)
        state, harness = client.state, client.state["harness"]
        registry = harness.registry
        # Every form: two turns, one background run, two archives; then one turn, two background runs, one archive.
        held = [_answering(registry, "one"), _answering(registry, "two"), await _hold(harness, "extract"),
                await _hold(harness, "full_backup"), await _hold(harness, "project_export")]
        first = {"en": ("Quit Scholia?\n2 answers in progress will be cut off. You can continue them later.\n"
                        "A background run will stop. Scholia takes up what it can the next time it opens.\n"
                        "2 backups or exports being written may not be finished.", "Quit", "Cancel"),
                 "zh-CN": ("要退出 Scholia 吗？\n2 个进行中的回答会被中断，之后可以继续。\n"
                           "一项后台任务会停止。下次打开 Scholia 时，能接着做的会接着做。\n"
                           "2 个正在写入的备份或导出可能无法完成。", "退出", "取消")}
        assert await _asked(state, "en-US") == first["en"]  # [ui] language "system" follows the system's language
        assert await _asked(state, "zh-Hans-CN") == first["zh-CN"]
        load_settings(data).save({"ui.language": "en"})
        assert await _asked(state, "zh-Hans-CN") == first["en"]
        load_settings(data).save({"ui.language": "zh-CN"})
        assert await _asked(state, "en-US") == first["zh-CN"]
        _let_go(registry, held)
        held = [_answering(registry, "three"), await _hold(harness, "lookup"),
                await _hold(harness, "title", attempts=BACKGROUND_ATTEMPTS), await _hold(harness, "project_export")]
        second = {"en": ("Quit Scholia?\nAn answer in progress will be cut off. You can continue it later.\n"
                         "2 background runs will stop. Scholia takes up what it can the next time it opens.\n"
                         "A backup or export being written may not be finished.", "Quit", "Cancel"),
                  "zh-CN": ("要退出 Scholia 吗？\n进行中的回答会被中断，之后可以继续。\n"
                            "2 项后台任务会停止。下次打开 Scholia 时，能接着做的会接着做。\n"
                            "正在写入的备份或导出可能无法完成。", "退出", "取消")}
        assert await _asked(state) == second["zh-CN"]
        load_settings(data).save({"ui.language": "en"})
        assert await _asked(state) == second["en"]
        _let_go(registry, held)


@pytest.mark.asyncio
async def test_any_number_of_held_runs_is_read_and_a_failed_read_still_asks_about_the_turns(tmp_path, monkeypatch,
                                                                                            caplog):
    async with started(tmp_path / "data") as client:
        await background_idle(client)
        state, harness = client.state, client.state["harness"]
        registry = harness.registry
        # More held ids than SQLite takes parameters (32,766): ids held for records not committed, and one recorded
        spare = [registry.add_background(new_id()) for _ in range(40_000)]
        held = [await _hold(harness, "extract"), _answering(registry, "one")]
        assert await _asked(state) == ("\n".join(["Quit Scholia?", EN["turns"], EN["background"]]), "Quit", "Cancel")

        def unreadable(fn):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(harness.db, "read", unreadable)
        with caplog.at_level(logging.WARNING, logger="backend.desktop"):
            assert await _asked(state) == _english(EN["turns"])  # turns are counted from memory
            _let_go(registry, held[1:])
            assert await _asked(state) is None  # nothing else is known to run: the app closes as before
        assert [record.getMessage() for record in caplog.records if record.name == "backend.desktop"] == [
            "asking about turns only: the background runs could not be read (OperationalError)"] * 2  # one line each,
        # naming the error's kind and nothing of its message
        monkeypatch.undo()
        _let_go(registry, [*spare, held[0]])


def test_every_string_of_the_question_is_the_one_reviewed():
    for language, texts in TEXTS.items():
        assert {key: text for key, text in i18n.TEMPLATES[language].items() if key.startswith("quit.")} == texts


QUESTION = _english(EN["turns"])


class Window:
    """A stand-in for the pywebview window: what the closing handler asks of it."""

    def __init__(self):
        self.destroyed = 0

    def destroy(self):
        self.destroyed += 1


def test_with_nothing_running_the_close_goes_on_without_a_prompt():
    window, shown = Window(), []
    closing = desktop.closing_handler(window, lambda: None, lambda *asked: shown.append(asked))
    assert closing() is True  # the window closes, or a quit from the menu goes on, as before
    assert closing() is True  # and if no close followed, the next one is let through too
    assert shown == [] and window.destroyed == 0


def test_an_accepted_quit_closes_the_window_and_nothing_more_is_asked():
    window, shown, answers = Window(), [], iter([True, False, True])

    def ask(*asked):
        shown.append(asked)
        return next(answers)

    closing = desktop.closing_handler(window, lambda: QUESTION, ask)
    assert closing() is False and window.destroyed == 1  # ended through the window, whichever way the quit came
    for _ in range(3):  # another quit while the window is on its way out: refused, with no second prompt
        assert closing() is False
    assert shown == [QUESTION] and window.destroyed == 1


def test_a_destroy_that_fails_lets_the_close_go_on_and_the_next_close_asks_again(caplog):
    class Failing(Window):
        def destroy(self):
            super().destroy()
            if self.destroyed == 1:
                raise RuntimeError("the window is gone")

    window, shown = Failing(), []
    closing = desktop.closing_handler(window, lambda: QUESTION, lambda *asked: shown.append(asked) or True)
    with caplog.at_level(logging.DEBUG):
        assert closing() is True  # this close goes on as before: the window closes, or a quit from the menu ends
        [record] = caplog.records
    assert record.name == "backend.desktop" and record.exc_info is None and "window" not in record.getMessage()
    assert closing() is False and window.destroyed == 2  # if no close followed, the next one asks and closes
    assert shown == [QUESTION, QUESTION]


def test_a_declined_quit_keeps_the_app_open_and_the_next_quit_asks_again():
    window, shown = Window(), []
    closing = desktop.closing_handler(window, lambda: QUESTION, lambda *asked: shown.append(asked) or False)
    assert closing() is False and window.destroyed == 0
    assert closing() is False and shown == [QUESTION, QUESTION] and window.destroyed == 0


@pytest.mark.parametrize("failing", ["question", "dialog"])
def test_a_question_or_dialog_that_fails_lets_the_close_go_on_with_one_line_and_no_content(caplog, failing):
    def fail(*_):
        raise RuntimeError("An answer being written about a paper's title")

    window = Window()
    closing = desktop.closing_handler(window, fail if failing == "question" else lambda: QUESTION,
                                      fail if failing == "dialog" else lambda *_: False)
    with caplog.at_level(logging.DEBUG):
        assert closing() is True and window.destroyed == 0
        [record] = caplog.records
        assert closing() is True  # and if no close followed, the next one is let through too
    assert record.name == "backend.desktop" and record.exc_info is None
    assert "\n" not in record.getMessage() and "paper" not in record.getMessage()


LIBRARY = """
import inspect, json
from webview.platforms.cocoa import BrowserView
from backend import desktop

shape = [type(inspect.getattr_static(BrowserView, "display_confirmation_dialog")).__name__,
         list(inspect.signature(BrowserView.display_confirmation_dialog).parameters)]
calls = []
BrowserView.display_confirmation_dialog = staticmethod(lambda *args: calls.append(args) or len(calls) == 1)
answers = [desktop._ask("the message", "Quit", "Cancel") for _ in range(2)]
print(json.dumps({"shape": shape, "calls": calls, "answers": answers}))
"""


@pytest.fixture(scope="module")
def library():
    """What the installed pywebview gives _ask, read in a child process: importing its macOS module makes a process an
    app with a Dock icon, which the test process should not become."""
    if sys.platform != "darwin":
        pytest.skip("the app's window is macOS only")
    with allow_subprocess(sys.executable):
        done = subprocess.run([sys.executable, "-c", LIBRARY], cwd=Path(__file__).resolve().parents[1],
                              capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.splitlines()[-1])


def test_ask_shows_the_librarys_dialog_with_quit_first_and_gives_back_its_answer(library):
    # The library's real method, replaced by a recorder: it takes (first_button, second_button, message), and the
    # first, Quit, is the dialog's default button.
    assert library["calls"] == [["Quit", "Cancel", "the message"]] * 2
    assert library["answers"] == [True, False]


def test_the_installed_library_still_has_the_dialog_ask_calls(library):
    # An upgrade that renames or reshapes it fails here, rather than every quit closing without asking.
    assert library["shape"] == ["staticmethod", ["first_button", "second_button", "message"]]


def test_a_second_request_while_the_prompt_is_up_opens_no_second_prompt():
    window, shown, again = Window(), [], []

    def ask(*asked):
        shown.append(asked)
        if len(shown) == 1:  # a second prompt is recorded, never asked from again
            again.append(closing())  # the menu's Quit while the dialog is up: pywebview calls on the same (main) thread
            other = threading.Thread(target=lambda: again.append(closing()))
            other.start()
            other.join(5)
            assert not other.is_alive()  # nor does a request from another thread wait for the prompt
        return False

    closing = desktop.closing_handler(window, lambda: QUESTION, ask)
    assert closing() is False
    assert shown == [QUESTION] and again == [False, False] and window.destroyed == 0


def test_a_declined_quit_stops_nothing_and_an_accepted_one_ends_as_a_closed_window_did(tmp_path, monkeypatch):
    data, call_started, windows, shown = tmp_path / "data", threading.Event(), [], []
    listings = MockProvider()  # the model catalog and endpoint listing the turn's admission reads

    async def provider(request):
        if not request.url.path.endswith("/chat/completions"):
            return streamed(await listings(request))
        call_started.set()
        await asyncio.sleep(3600)  # a model call still waiting when the app is quit

    class Closing(list):
        """pywebview's closing event: += subscribes, and a handler's False keeps the window open."""

        def __iadd__(self, handler):
            self.append(handler)
            return self

        def request(self):
            return False not in [handler() for handler in self]

    class StandIn(Window):
        def __init__(self, url):
            super().__init__()
            self.url, self.events = url, types.SimpleNamespace(closing=Closing())

    def create_window(title, url=None, **options):
        windows.append(StandIn(url))
        return windows[-1]

    def start():  # the window's life: a turn starts, a quit is declined, then one is accepted
        [window] = windows
        origin, session = window.url.split("/#session=")
        headers = {"X-Scholia-Client": "local", "Origin": origin, "X-Scholia-Session": session}
        with httpx.Client(base_url=origin, headers=headers, timeout=10) as http:
            assert http.post("/api/setup", json={"openrouter_key": KEY}).status_code == 200
            conversation = http.post("/api/conversations", json={"title": "t"}).json()["id"]

        def stream():
            with httpx.Client(base_url=origin, headers=headers, timeout=30) as http:
                http.post(f"/api/conversations/{conversation}/message/stream", json={"content": "hi"})

        threading.Thread(target=stream, daemon=True).start()
        assert call_started.wait(10)
        registry = desktop._open_app["state"]["harness"].registry
        [turn] = [active for active in registry.runs.values() if active.kind == "turn"]
        assert window.events.closing.request() is False and window.destroyed == 0  # declined
        assert shown == [QUESTION[0]]
        assert not registry.closed and not turn.cancel_requested.is_set() and registry.runs[turn.run_id] is turn
        registry.release(registry.claim_turn("another"))  # admitted as before
        assert window.events.closing.request() is False and window.destroyed == 1  # accepted: the window closes

    def ask(message, quit, cancel):
        shown.append(message)
        return len(shown) == 2

    monkeypatch.setitem(sys.modules, "webview", types.SimpleNamespace(create_window=create_window, start=start))
    monkeypatch.setattr(desktop, "_ask", ask)
    monkeypatch.setattr(desktop, "_system_locale", lambda: "en-US")
    assert desktop.run(data, desktop._webview_window, keyring_backend=FakeKeyring(),
                       transport=httpx.MockTransport(provider), listening=register_server) == 0

    assert len(shown) == 2
    assert not [t for t in threading.enumerate() if t.name == "scholia-server"]  # the server stopped
    assert not (data / desktop.SESSION_FILE).exists()
    with Database(data) as db:  # the turn was cut off by the shutdown, as by a closed window
        assert db.read(lambda conn: conn.execute("SELECT status FROM runs WHERE kind = 'turn'").fetchall()) == [
            ("interrupted",)]
    fd = desktop.take_lock(data)  # released at exit
    assert fd is not None
    os.close(fd)
