"""Quitting while work runs (slice-1 spec F11): the app asks first, and says what will happen to each kind of work
running; with nothing running it asks nothing.

The question is read from the harness's registry at the moment of the ask (desktop.quit_question), here against a
started app. The close path (desktop.closing_handler) runs with a stand-in window and dialog, and the window's wiring
through desktop.run with a stand-in pywebview: a declined quit stops nothing, and an accepted one ends in the shutdown
a closed window always had. The real window and its dialog are not driven here.
"""

import asyncio
import logging
import os
import sys
import threading
import types

import httpx
import pytest

from backend import desktop, i18n
from backend.db import Database, new_id
from backend.runs import BACKGROUND_ATTEMPTS
from backend.settings import load_settings
from lifecycle_contract import CONTRACT
from network_guard import register_server
from scholia_app import KEY, FakeKeyring, MockProvider, background_idle, started, streamed

EN = {  # each line for one
    "turns": "An answer being written will be cut off. You can continue it later.",
    "again": "A background run will stop and start again the next time Scholia opens.",
    "archives": "A backup or export being written will stop and will not be finished.",
    "unfinished": "A background run will stop and will not be finished.",
}
# How the next launch takes each kind of background run (tests/lifecycle_contract.py, `restart`), as the question
# says it.
SAID = {"interrupted": "archives", "rules": "again", "inputs": "again", "fresh": "again"}


async def _hold(harness, workflow, *, attempts=0, stepped=False, waiting=None, status="running", recorded=True):
    """A background run of workflow, recorded (unless not) with status, held by the harness as one this process works
    on, with no task yet."""
    run_id = new_id()

    def record(conn):
        (general,) = conn.execute("SELECT id FROM projects WHERE kind = 'general'").fetchone()
        conn.execute("INSERT INTO runs (id, project_id, kind, workflow, attempts, waiting, status)"
                     " VALUES (?, ?, 'background', ?, ?, ?, ?)", (run_id, general, workflow, attempts, waiting, status))
        if stepped:
            conn.execute("INSERT INTO run_events (run_id, seq, type, data) VALUES (?, 0, 'step_finished', '{}')",
                         (run_id,))

    if recorded:
        await asyncio.to_thread(harness.db.write, record)
    return harness.registry.add_background(run_id)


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
        stopped = registry.claim_turn("stopped")
        stopped.cancel_requested.set()  # Stop was pressed: it is ending already
        finished = registry.claim_turn("finished")
        registry.finished.add(finished.run_id)  # its final record committed, its release still to come
        held = [stopped, finished,
                await _hold(harness, "model_offer", waiting="ask"),  # waits for the researcher, and asks again later
                await _hold(harness, "extract", status="succeeded"),  # its final record committed, its release to come
                await _hold(harness, "title", recorded=False)]  # held for a record not committed (record_background)
        archive = await _hold(harness, "full_backup")
        archive.cancel_requested.set()
        assert await _asked(state) is None
        live = registry.claim_turn("live")
        assert await _asked(state) == _english(EN["turns"])
        registry.closed = True  # stopping, or a restore holds the harness: the app closes as before
        assert await _asked(state) is None
        registry.closed = False
        for active in [*held, archive, live]:
            registry.release(active)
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
            for attempts, stepped in ((0, False), (BACKGROUND_ATTEMPTS - 1, False), (BACKGROUND_ATTEMPTS, False),
                                      (BACKGROUND_ATTEMPTS, True)):
                said = SAID[entry.restart]
                # A model call's run on its last attempt with no finished step ends interrupted at the next launch
                # (spec 6.1, rule 4); one with a finished step is finished from it (rule 2), one with an attempt left
                # calls again (rule 3). Local work never reaches these rules.
                if entry.restart == "rules" and attempts >= BACKGROUND_ATTEMPTS and not stepped:
                    said = "unfinished"
                held = await _hold(harness, workflow, attempts=attempts, stepped=stepped)
                assert await _asked(state) == _english(EN[said]), (workflow, attempts, stepped)
                harness.registry.release(held)


@pytest.mark.asyncio
async def test_the_question_counts_each_kind_in_the_interface_language(tmp_path):
    data = tmp_path / "data"
    async with started(data) as client:
        await background_idle(client)
        state, harness = client.state, client.state["harness"]
        held = [harness.registry.claim_turn("one"), harness.registry.claim_turn("two"),
                await _hold(harness, "extract"), await _hold(harness, "full_backup"),
                await _hold(harness, "project_export"), await _hold(harness, "title", attempts=BACKGROUND_ATTEMPTS)]
        english = ("Quit Scholia?\n2 answers being written will be cut off. You can continue them later.\n"
                   f"{EN['again']}\n2 backups or exports being written will stop and will not be finished.\n"
                   f"{EN['unfinished']}", "Quit", "Cancel")
        chinese = ("要退出 Scholia 吗？\n2 个正在生成的回答会被中断，之后可以继续。\n"
                   "一项后台任务会停止，下次打开 Scholia 时重新开始。\n"
                   "2 个正在写入的备份或导出会停止，不会完成。\n一项后台任务会停止，不会完成。", "退出", "取消")
        assert await _asked(state, "en-US") == english  # [ui] language "system" follows the system's language
        assert await _asked(state, "zh-Hans-CN") == chinese
        load_settings(data).save({"ui.language": "en"})
        assert await _asked(state, "zh-Hans-CN") == english
        load_settings(data).save({"ui.language": "zh-CN"})
        assert await _asked(state, "en-US") == chinese
        for active in held:
            harness.registry.release(active)


def test_both_languages_have_every_line_with_its_count_in_the_same_place():
    english, chinese = desktop.QUIT_QUESTION["en"], desktop.QUIT_QUESTION["zh-CN"]
    assert set(desktop.QUIT_QUESTION) == set(i18n.LANGUAGES) and english.keys() == chinese.keys()
    for key, text in english.items():
        assert type(chinese[key]) is type(text), key
        for forms in (text, chinese[key]):
            if isinstance(forms, tuple):  # for one, without a count, and for several, with it
                one, several = forms
                assert "{" not in one and several.replace("{count}", "", 1).count("{") == 0 < several.count("{count}")
            else:
                assert "{" not in forms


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
    assert shown == [] and window.destroyed == 0


def test_an_accepted_quit_closes_the_window_and_asks_nothing_more():
    window, shown = Window(), []
    closing = desktop.closing_handler(window, lambda: QUESTION, lambda *asked: shown.append(asked) or True)
    assert closing() is False and window.destroyed == 1  # ended through the window, whichever way the quit came
    assert shown == [QUESTION]
    assert closing() is False and shown == [QUESTION] and window.destroyed == 1  # another quit meanwhile asks nothing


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
    assert record.name == "backend.desktop" and record.exc_info is None
    assert "\n" not in record.getMessage() and "paper" not in record.getMessage()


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
