"""Readings and page images in a child process (backend/reading.py; ticket 60 B1, Harold's decisions of
2026-10-09): the memory and time ceilings, the child's end in every case, its failures, the bounded
results it sends, the same results as in process, and what the child may do. With the real child,
and a test-owned one (tests/reading_stub.py) held or made to fail. Lifecycle cases first; synthetic
files only. The S1-13 lifecycle tests in test_materials.py hold their readings in the test-owned
child too (cancellation, deletion, the 30-minute limit, a restart, two readings at once)."""

import ast
import asyncio
import contextlib
import ctypes
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import tracemalloc
from pathlib import Path

import pytest

import synthetic_materials as synthetic
from backend import extraction, reading
from network_guard import NetworkBlocked, allow_command
from scholia_app import run_finished, started
from test_extraction import MARKDOWN_SHAPES, _raw_pdf
from test_materials import PDF, Held, added, ended, gone, hold_extraction, project_of, rows, run_over, settled, until

ROOT = Path(__file__).resolve().parents[1]
MARKDOWN = ("notes.md", synthetic.paper_markdown(arxiv=""))
WRITTEN = ("extractions", "passages", "index_queue")


def stored(folder, data):
    """data written to folder as the content store keeps a file: (its path, its SHA-256)."""
    sha256 = hashlib.sha256(data).hexdigest()
    path = Path(folder) / sha256
    path.write_bytes(data)
    return path, sha256


def latex_marks(count):
    """LaTeX source with about count marks (each \\emph{x} is two), as dense mathematics has."""
    return ("\\documentclass{article}\\begin{document}" + "\\emph{a} " * (count // 2) + "\\end{document}").encode()


def latex_run(mib):
    """LaTeX source with one run of plain text, no mark in it, mib MiB long: pylatexenc's tokenizer
    takes time growing with the run's square (0.25 MiB about 1.4 s, 1 MiB about 21 s)."""
    return ("\\documentclass{article}\\begin{document}" + "a" * int(mib * 2**20) + "\\end{document}").encode()


async def nothing_written(client):
    for table in WRITTEN:
        assert await rows(client, f"SELECT count(*) FROM {table}") == [(0,)], table
    return True


def real_child(monkeypatch):
    """Back to the real child, after a test-owned one."""
    monkeypatch.setattr(reading, "command", lambda: [sys.executable, "-m", "backend.reading"])



# The memory ceiling


@pytest.mark.asyncio
async def test_a_reading_past_its_memory_ceiling_is_killed_fails_memory_limit_writes_nothing_and_retry_reads_it(
        tmp_path, monkeypatch):
    monkeypatch.setattr(reading, "READING_CEILING", 1024 * 1024)  # below any child's footprint
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        [paper] = (await added(client, project, PDF))["materials"]
        run = await run_finished(client, paper["run_id"])
        assert (run["status"], run["result"], run["retryable"]) == ("failed", {"reason": "memory_limit"}, True)
        assert await nothing_written(client) and gone()
        [failed] = await settled(client, project)
        assert (failed["state"], failed["reason"], failed["readable"]) == ("needs_attention", "memory_limit", True)
        monkeypatch.undo()
        again = await client.post(f"/api/runs/{paper['run_id']}/retry")
        assert (await run_finished(client, again.json()["run_id"]))["status"] == "succeeded"
        [ready] = await settled(client, project)
        assert ready["state"] == "ready"


@pytest.mark.asyncio
async def test_dense_latex_passing_the_ceiling_while_it_is_parsed_is_killed_there(tmp_path):
    path, sha256 = stored(tmp_path, latex_marks(200_000))
    stats = {}
    with pytest.raises(extraction.Unreadable) as unreadable:
        await asyncio.to_thread(reading.read, path, sha256, extraction.LATEX, ceiling=64 * 2**20, stats=stats)
    assert unreadable.value.code == "memory_limit" and gone()
    assert 64 <= stats["peak_mib"] < 64 + 300  # stopped near the ceiling (rounded to 0.1 MiB), not at the parse's peak


@pytest.mark.asyncio
async def test_a_peak_that_came_and_went_between_two_looks_still_fails_the_reading(tmp_path, monkeypatch, reading_stub):
    reading_stub("spike", 300)  # 300 MiB touched and freed, then a whole reading
    real = reading._peak
    monkeypatch.setattr(reading, "_peak", lambda pid: real(pid) if reading._exited(pid) else 0)  # no look while it runs
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with pytest.raises(extraction.Unreadable) as unreadable:
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN, ceiling=200 * 2**20)
    assert unreadable.value.code == "memory_limit" and gone()  # the kernel's record of its peak, read before reaping


@pytest.mark.asyncio
async def test_a_child_that_passed_its_ceiling_and_then_reports_an_unreadable_file_fails_memory_limit(
        tmp_path, monkeypatch, reading_stub):
    reading_stub("spike-fail", 300)  # 300 MiB touched and freed, then an unreadable file reported
    monkeypatch.setattr(reading, "WATCH_SECONDS", 5.0)  # no look between its frames but at them
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with pytest.raises(extraction.Unreadable) as unreadable:
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN, ceiling=200 * 2**20)
    assert unreadable.value.code == "memory_limit" and gone()  # the peak decides, whatever came last


@pytest.mark.asyncio
async def test_a_child_that_passed_its_ceiling_and_then_sends_a_frame_past_its_bound_fails_memory_limit(
        tmp_path, monkeypatch, reading_stub):
    reading_stub("spike-frame", 300)  # 300 MiB touched and freed, then a header past MAX_FRAME
    monkeypatch.setattr(reading, "WATCH_SECONDS", 5.0)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with pytest.raises(extraction.Unreadable) as unreadable:
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN, ceiling=200 * 2**20)
    assert unreadable.value.code == "memory_limit" and gone()


@pytest.mark.asyncio
async def test_a_footprint_that_cannot_be_read_as_a_wrong_frame_is_weighed_fails_closed(tmp_path, monkeypatch,
                                                                                         reading_stub):
    reading_stub("frame", "not-json")
    failed, real_take, real_peak = [], reading._Reading.take, reading._peak

    def take(self, body):
        try:
            return real_take(self, body)
        except Exception:
            failed.append(True)
            raise

    monkeypatch.setattr(reading._Reading, "take", take)
    monkeypatch.setattr(reading, "_peak", lambda pid: None if failed else real_peak(pid))
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with pytest.raises(reading.ChildError):
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    assert failed and gone()


@pytest.mark.asyncio
async def test_any_other_failure_on_a_childs_value_is_a_wrong_frame_and_this_process_out_of_memory_is_not(
        tmp_path, monkeypatch, caplog):
    path, sha256 = stored(tmp_path, synthetic.paper_pdf())  # its passages have boxes
    for failure, outcome in ((ZeroDivisionError, extraction.Unreadable), (MemoryError, MemoryError)):
        def failing(value, failure=failure):
            raise failure("Participant-Eleven-Canary")  # a message that could hold the value

        monkeypatch.setattr(reading, "_number", failing)  # a check that fails on a value, as an unforeseen one would
        with pytest.raises(outcome) as raised:
            await asyncio.to_thread(reading.read, path, sha256, extraction.PDF)
        assert gone()
    assert "a frame its checks could not take (ZeroDivisionError)" in caplog.text  # its type, never its content
    assert "Participant-Eleven-Canary" not in caplog.text
    assert raised.type is MemoryError  # the app's own memory, not the file's fault: the run fails internal


@pytest.mark.asyncio
async def test_a_selector_that_cannot_be_made_starts_no_child_and_fails_internal(tmp_path, monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("a child was started")

    def no_selector():
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(reading.subprocess, "Popen", never)
    monkeypatch.setattr(reading.selectors, "DefaultSelector", no_selector)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with pytest.raises(reading.ChildError):
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    assert gone()


@pytest.mark.asyncio
async def test_a_reading_stopped_before_its_child_starts_starts_none(tmp_path, monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("a child was started")

    class Stopped(Exception):
        pass

    def stop():
        raise Stopped()

    monkeypatch.setattr(reading.subprocess, "Popen", never)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with pytest.raises(Stopped):
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN, stop)
    assert gone()


@pytest.mark.asyncio
async def test_a_footprint_that_cannot_be_read_ends_the_child_and_fails_internal(tmp_path, monkeypatch, reading_stub):
    reached, _ = hold_extraction(reading_stub, tmp_path)
    real = reading._peak
    monkeypatch.setattr(reading, "_peak", lambda pid: None if reached.is_set() else real(pid))
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        [paper] = (await added(client, project, PDF))["materials"]
        run = await run_finished(client, paper["run_id"])
        assert (run["status"], run["result"], run["retryable"]) == ("failed", {"reason": "internal"}, True)
        assert await nothing_written(client) and await ended(*reached.held())


@pytest.mark.asyncio
async def test_two_readings_at_once_each_in_its_child_and_one_killed_leaves_the_other_committed(tmp_path, monkeypatch):
    monkeypatch.setattr(reading, "READING_CEILING", 64 * 2**20)  # the dense source passes it, the notes do not
    started_children, real = [], reading._run

    def run(request, *args):
        started_children.append(request["kind"])
        return real(request, *args)

    monkeypatch.setattr(reading, "_run", run)
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        both = (await added(client, project, ("dense.tex", latex_marks(200_000)), MARKDOWN))["materials"]
        dense, notes = [await run_finished(client, paper["run_id"]) for paper in both]
        assert (dense["status"], dense["result"]) == ("failed", {"reason": "memory_limit"})
        assert notes["status"] == "succeeded"
        assert sorted(started_children) == sorted([extraction.LATEX, extraction.MARKDOWN])
        papers = {m["version"]["media_type"]: m for m in await settled(client, project)}
        assert (papers[extraction.MARKDOWN]["state"], papers[extraction.LATEX]["reason"]) == ("ready", "memory_limit")
        assert await rows(client, "SELECT count(*) FROM extractions") == [(1,)] and gone()
        # A file another project has read already is shared: no child starts for it.
        [shared] = (await added(client, await project_of(client, "Other"), MARKDOWN))["materials"]
        assert shared["run_id"] is None and len(started_children) == 2


# The time ceiling


@pytest.mark.asyncio
async def test_a_child_that_sends_nothing_past_the_step_ceiling_is_killed_and_fails_step_limit(
        tmp_path, monkeypatch, reading_stub):
    reading_stub("stall")
    monkeypatch.setattr(reading, "STEP_SECONDS", 0.5)
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        [paper] = (await added(client, project, MARKDOWN))["materials"]
        run = await run_finished(client, paper["run_id"])
        assert (run["status"], run["result"], run["retryable"]) == ("failed", {"reason": "step_limit"}, True)
        assert await nothing_written(client) and gone()
        [failed] = await settled(client, project)
        assert (failed["state"], failed["reason"]) == ("needs_attention", "step_limit")


def test_the_childs_internal_error_says_where_without_a_windows_paths_folders():
    """The child reports a defect as its type and place (reading._where), file:line: a Windows path's folders, which may
    name the researcher's profile, are left out too."""
    with pytest.raises(ValueError) as raised:
        exec(compile("raise ValueError()", "C:\\Users\\researcher\\Scholia\\backend\\reading.py", "exec"))
    assert reading._where(raised.value) == "reading.py:1"


def test_the_time_ceilings_text_names_its_length():
    catalogs = {name: json.loads((ROOT / "frontend/src/i18n" / f"{name}.json").read_text()) for name in ("en", "zh-CN")}
    assert reading.STEP_SECONDS == 60  # "a minute" in each catalog: change both with it
    assert all("a minute" in catalogs["en"][f"{prefix}.step_limit"] for prefix in ("library.reason", "errors"))
    assert all("1 分钟" in catalogs["zh-CN"][f"{prefix}.step_limit"] for prefix in ("library.reason", "errors"))


@pytest.mark.asyncio
async def test_pylatexenc_on_a_long_run_of_plain_text_is_stopped_at_the_step_ceiling(tmp_path, monkeypatch):
    monkeypatch.setattr(reading, "STEP_SECONDS", 1.0)
    path, sha256 = stored(tmp_path, latex_run(0.5))  # about 5 s in one step
    started_at = time.monotonic()
    with pytest.raises(extraction.Unreadable) as unreadable:
        await asyncio.to_thread(reading.read, path, sha256, extraction.LATEX)
    assert unreadable.value.code == "step_limit" and time.monotonic() - started_at < 3.5 and gone()


@pytest.mark.asyncio
async def test_a_reading_that_reports_as_it_works_is_not_stopped_however_long_it_takes(
        tmp_path, monkeypatch, reading_stub):
    reached, go = hold_extraction(reading_stub, tmp_path)  # it calls stop() as it waits: the child reports each second
    monkeypatch.setattr(reading, "STEP_SECONDS", 2.5)
    threading.Timer(5.0, go.set).start()
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    read = await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    assert read == extraction.extract(MARKDOWN[1], extraction.MARKDOWN) and gone(*reached.held())


@pytest.mark.asyncio
async def test_cancel_ends_a_child_in_the_middle_of_one_long_step_at_once(tmp_path):
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        [paper] = (await added(client, project, ("run.tex", latex_run(1))))["materials"]  # about 21 s in one step
        await until(lambda: reading.LIVE, "its child started", over=run_over(client, paper["run_id"]))
        pids = set(reading.LIVE)
        await asyncio.sleep(0.5)
        asked = time.monotonic()
        assert (await client.post(f"/api/runs/{paper['run_id']}/cancel")).json()["status"] == "cancelled"
        assert time.monotonic() - asked < 2
        assert await nothing_written(client) and gone(*pids)


# The S1-13 hardening through the child: its readers' own calls to stop() are the child's reports,
# Cancel ends the child wherever its reader is, and markdown-4 reads the same in the child


def long_html():
    """Some 16 MB of HTML whose reading takes some 4 to 5 s in the child on the reference Mac, its reader
    calling stop() as it goes."""
    sentence = "Minimum wages raise the earnings of low-paid workers in the synthetic panel. "
    paragraphs = "".join(f"<p>Paragraph {i}. <b>{sentence}</b> <i>{sentence}</i></p>" for i in range(80_000))
    return ("<html><body>" + paragraphs + "</body></html>").encode()


def count_reports(monkeypatch):
    """The reports ("beat" frames) the parent takes from its children while they work, as a list."""
    beats, real = [], reading._Reading.take

    def take(self, body):
        if body.startswith(b'{"beat"'):
            beats.append(time.monotonic())
        return real(self, body)

    monkeypatch.setattr(reading._Reading, "take", take)
    return beats


@pytest.mark.asyncio
async def test_a_long_text_reading_reports_through_its_readers_calls_to_stop_and_is_never_stopped_for_time(
        tmp_path, monkeypatch, reading_stub):
    reading_stub("beat", 0.05)  # the real child, its reports at most 50 ms apart
    beats = count_reports(monkeypatch)
    monkeypatch.setattr(reading, "STEP_SECONDS", 0.25)  # stops a reading whose reader is silent for a quarter second
    data = long_html()
    path, sha256 = stored(tmp_path, data)
    stats = {}
    read = await asyncio.to_thread(reading.read, path, sha256, extraction.HTML, stats=stats)
    assert stats["seconds"] > 2 * reading.STEP_SECONDS and len(beats) >= 5  # reports all through its reader's work
    assert read == extraction.extract(data, extraction.HTML) and gone()


@pytest.mark.asyncio
async def test_cancel_ends_a_child_whose_text_reader_is_at_work(tmp_path, monkeypatch, reading_stub):
    reading_stub("beat", 0.05)
    beats = count_reports(monkeypatch)
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        [paper] = (await added(client, project, ("long.html", long_html())))["materials"]
        await until(lambda: beats, "its reader at work, and saying so", over=run_over(client, paper["run_id"]))
        pids = set(reading.LIVE)
        asked = time.monotonic()
        assert (await client.post(f"/api/runs/{paper['run_id']}/cancel")).json()["status"] == "cancelled"
        assert time.monotonic() - asked < 2
        assert await nothing_written(client) and gone(*pids)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", [*MARKDOWN_SHAPES, "a front matter never closed", "a fence past the block bound"])
async def test_the_hardened_markdown_reader_reads_the_same_in_its_child(tmp_path, shape):
    data = {"a front matter never closed": b"---\n" + b"a\n\n" * 100_000,
            "a fence past the block bound": b"```\n" + b"x\n" * (2 * 2**20)}.get(shape)
    data = data or ("Before.\n\n" + MARKDOWN_SHAPES[shape](20_000) + "\n\nAfter.\n").encode()
    path, sha256 = stored(tmp_path, data)
    try:
        expected = extraction.extract(data, extraction.MARKDOWN)
    except extraction.Unreadable as unreadable:
        expected = unreadable.code
    try:
        found = await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    except extraction.Unreadable as unreadable:
        found = unreadable.code
    assert found == expected and gone()
    assert extraction.extractor_of(extraction.MARKDOWN) == ("markdown", "markdown-4")


# The child ends in every case


@pytest.mark.asyncio
async def test_a_shutdown_ends_the_child_and_the_reading_starts_again_at_the_next_launch_once(
        tmp_path, monkeypatch, reading_stub):
    data = tmp_path / "data"
    reached, _ = hold_extraction(reading_stub, tmp_path)
    async with started(data) as client:
        project = await project_of(client)
        [paper] = (await added(client, project, PDF))["materials"]
        await asyncio.to_thread(reached.wait, 10)
        client.state["db"].on_damage()  # as a backup's check finding the database damaged: the harness shuts down
        assert await ended(*reached.held())
        assert await rows(client, "SELECT status FROM runs WHERE id = ?", paper["run_id"]) == [("running",)]
    real_child(monkeypatch)
    async with started(data, setup=False) as client:
        assert (await run_finished(client, paper["run_id"]))["status"] == "succeeded"
        assert await rows(client, "SELECT count(*) FROM extractions") == [(1,)]


@pytest.mark.asyncio
async def test_a_shutdown_ends_a_page_images_child_and_its_request_is_refused(tmp_path, reading_stub):
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        await added(client, project, PDF)
        [paper] = await settled(client, project)
        reached, _ = hold_extraction(reading_stub, tmp_path)
        page = asyncio.ensure_future(client.get(f"/api/material-versions/{paper['version']['id']}/pages/1"))
        await asyncio.to_thread(reached.wait, 10)
        await client.state["harness"].shutdown()
        assert gone(*reached.held())  # reaped by the time the shutdown returns, before its answer is read
        response = await page
        assert (response.status_code, response.json()["code"]) == (503, "shutting_down")


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "app_code"), [("hold", ""), ("gil-stall", ""), (
    "gil-stall", "import signal; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
                 "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP}); ")])
async def test_a_child_ends_within_two_seconds_when_the_app_is_killed(tmp_path, mode, app_code):
    """However the child is occupied: waiting in Python (hold), or stalled in native code holding the GIL
    (gil-stall), where no Python code of its own can run: its sentinel's process group is orphaned and
    the kernel's SIGHUP ends it, even when the app ignored and blocked SIGHUP, which a child inherits."""
    held = tmp_path / "held"
    held.mkdir()
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    stub = [sys.executable, str(ROOT / "tests" / "reading_stub.py"), mode, str(held),
            *(["60"] if mode == "gil-stall" else [])]
    app = await app_reading(path, sha256, stub, app_code)
    reader = None
    try:
        assert await asyncio.to_thread(Held(held).wait, 10)
        [child] = Held(held).held()
        reader = seen(child)
        assert os.getpgid(child) == child  # it leads its own process group, beside its sentinel
        await asyncio.sleep(0.2)  # in its stall
        app.kill()  # SIGKILL: no cleanup of its own runs
        app.wait()
        await ended_with_its_group(child)
        reader = None  # gone: its numbers may be another process's from now on
    finally:
        end_group(app, reader)


class SentinelLeft(AssertionError):
    """What a child that exits alone as its app dies can leave, and only that: in the child's process group once the
    child has ended, the sentinel the test saw beside it, alone, stopped, its parent launchd."""


@pytest.mark.asyncio
async def test_a_killed_app_leaves_no_process_of_a_reading_a_page_image_or_a_reference_file(tmp_path):
    """The app killed (SIGKILL) while a reading, a page image and a reference file's parse each wait in their child in
    Python code, which sees its stdin end: each child's process group, the child and its sentinel, ends within 2 s.
    The stand-in app holds up to 1,000 descriptors open (as many as its limit allows) only to make its death slow: a
    child that exited alone there left its sentinel in every run with 1,000 and in none of 10 with none (the app itself
    holds few and dies slowly for other reasons). A child that ends its sentinel itself passes at any speed; the cases
    with no race follow (started_child)."""
    from conftest import _members

    held = tmp_path / "held"
    held.mkdir()
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    app = await app_working(path, sha256, [sys.executable, str(ROOT / "tests" / "reading_stub.py"), "hold", str(held),
                                           "references"])
    readers = {}
    try:
        await asyncio.to_thread(Held(held).wait, 15, 3)
        children = Held(held).held()  # {pid: what it holds}
        assert sorted(children.values()) == sorted([extraction.MARKDOWN, "1", "references"]), children
        readers = {child: seen(child) for child in children}
        sentinels = {child: sentinel for child, [_, (sentinel, _)] in readers.items()}  # each beside its sentinel
        assert {child: reading._find_sentinel(child) for child in children} == sentinels  # stopped
        app.kill()  # SIGKILL: no cleanup of its own runs
        app.wait()

        def left():
            """What is alive in each child's group, by what the child held: [(pid, parent, stopped, start time)]."""
            return {children[child]: members for child in children if (members := [
                (pid, info.ppid, info.status == reading._SSTOP, tuple(info.start))
                for pid in _members(child) if (info := reading._info(pid)) is not None])}
        deadline = time.monotonic() + 2
        while (found := left()) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        defect = {children[child]: [(sentinel, 1, True, start)] for child, [_, (sentinel, start)] in readers.items()}
        assert all(members == defect[what] for what, members in found.items()), found  # anything else fails outright
        if found:
            raise SentinelLeft(f"left by what their child held (pid, parent, stopped, start time): {found}")
    finally:
        if app.poll() is None:  # every child the app started, held or not, seen before the app is ended
            for child in reading._children(app.pid):
                readers.setdefault(child, seen(child))
        end_group(app, None)
        for reader in readers.values():
            end_reader(reader)


@contextlib.contextmanager
def started_child(command, beside, **pipes):
    """A reading's child started by the test, which lives on: (child, bystander). beside None: in a group of its own,
    as the app starts it, and no bystander. Otherwise a bystander, a process of the test's that only waits, shares its
    group: "a bystander in its group" (the child leads it) or "in a bystander's group" (the bystander does). The
    bystander's parent is outside the group, so the group is never orphaned and no hangup ever comes: only the child's
    own act can end its sentinel, with no race; and a signal the child sent to a group, its own or the one named by its
    pid, would end the bystander. Beside a bystander the child also starts with the signals a process can catch or
    ignore ignored, as a child inherits them. Neither process is reaped inside the block (status_of reads a status), so
    the group's id stays its leader's: however the block ends, the whole group is ended by that id and both are
    reaped, so a failed check leaves nothing."""
    idle = ["/bin/sleep", "120"]
    ignored = [signal.SIGTERM, signal.SIGINT, signal.SIGQUIT, signal.SIGHUP] if beside else []
    child = bystander = None
    try:
        before = [signal.signal(number, signal.SIG_IGN) for number in ignored]
        try:
            with allow_command(*command), allow_command(*idle):
                if beside == "in a bystander's group":
                    bystander = subprocess.Popen(idle, process_group=0)
                child = subprocess.Popen(command, process_group=bystander.pid if bystander else 0, **pipes)
                if beside == "a bystander in its group":
                    bystander = subprocess.Popen(idle, process_group=child.pid)
        finally:
            for number, handler in zip(ignored, before):
                signal.signal(number, handler)
        leader = bystander if beside == "in a bystander's group" else child
        reading.LIVE.started.append(leader.pid)  # conftest reports a process left stopped in the group
        yield child, bystander
    finally:
        leader = bystander if beside == "in a bystander's group" else child
        if leader is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):  # EPERM: a group of zombies only
                os.killpg(leader.pid, signal.SIGKILL)
        for process in filter(None, (child, bystander)):
            process.wait()
            for stream in filter(None, (process.stdin, process.stdout)):
                with contextlib.suppress(OSError):
                    stream.close()


def status_of(pid, seconds):
    """A child's exit status as Popen gives it (a signal's number negated) once it has ended, read without reaping it,
    or None if it has not ended within seconds."""
    deadline = time.monotonic() + seconds
    while (ended := os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)) is None:
        if time.monotonic() > deadline:
            return None
        time.sleep(0.01)
    return ended.si_status if ended.si_code == os.CLD_EXITED else -ended.si_status


def gone_within(pid, start, seconds):
    """Whether the process pid that started at start has ended within seconds (its pid may be another's by then)."""
    deadline = time.monotonic() + seconds
    while (info := reading._info(pid)) is not None and tuple(info.start) == start:
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


@pytest.mark.parametrize("beside", [None, "a bystander in its group", "in a bystander's group"])
def test_a_child_waiting_in_python_ends_with_its_sentinel_at_its_stdins_end(tmp_path, beside):
    """Its stdin's end, which comes when its app dies (the app never closes it while the child lives), ends the child
    and its sentinel within 2 s: the child ends its sentinel, by its pid, then itself, with status 0 as before. That
    end is all that ends a child whose app died as its sentinel stopped, when no hangup comes (backend/reading.py's
    docstring). In a group of its own the child's end also brings its sentinel the kernel's hangup, as the test lives
    on. Beside a bystander no hangup comes, and nothing but the sentinel is signalled: the bystander lives
    (started_child)."""
    held = tmp_path / "held"
    held.mkdir()
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    command = [sys.executable, str(ROOT / "tests" / "reading_stub.py"), "hold", str(held)]
    with started_child(command, beside, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL) as (child, bystander):
        body = json.dumps({"op": "read", "path": str(path), "sha256": sha256, "kind": extraction.MARKDOWN}).encode()
        child.stdin.write(len(body).to_bytes(4, "big") + body)
        child.stdin.flush()
        assert Held(held).wait(10)
        [_, (sentinel, start)] = seen(child.pid)
        child.stdin.close()
        assert status_of(child.pid, 2) == 0, "the child outlived its stdin's end, or ended another way"
        assert gone_within(sentinel, start, 2), "its sentinel outlived it"
        # a signal the child sent its group ends the bystander a moment after the child: 0.1 s to see that end
        assert bystander is None or status_of(bystander.pid, 0.1) is None, "a process the child did not make was ended"


@pytest.mark.parametrize("ended", ["its request cut short", "its payload cut short", "its answer no longer taken"])
def test_a_child_whose_pipe_ends_under_its_own_thread_ends_with_its_sentinel(tmp_path, ended):
    """The app gone while the child reads its request or a reference file's payload, or as it writes a frame: the
    child's own thread meets the end (EOFError in _request, before the stdin watch exists; BrokenPipeError in a write,
    which can come before that watch runs) and would go through Python's exit alone, leaving its sentinel wherever no
    hangup follows. It ends its sentinel, then itself, with the status the exception gave before (main). Beside a
    bystander in its group, where no hangup comes and nothing but the sentinel may be signalled (started_child)."""
    held = tmp_path / "held"
    held.mkdir()
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    command = [sys.executable, str(ROOT / "tests" / "reading_stub.py"), "chatter", str(held)]
    body = json.dumps({"op": "read", "path": str(path), "sha256": sha256, "kind": extraction.MARKDOWN}).encode()
    sent = len(body).to_bytes(4, "big") + body
    if ended == "its request cut short":
        sent = sent[:len(sent) // 2]
    elif ended == "its payload cut short":  # its request whole, and the first bytes of the 64 KiB it announces
        body = json.dumps({"op": "references", "size": 1 << 16}).encode()
        sent = len(body).to_bytes(4, "big") + body + b"TY  - JOUR\n"
    with started_child(command, "a bystander in its group", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL) as (child, bystander):
        child.stdin.write(sent)
        child.stdin.flush()
        deadline = time.monotonic() + 10
        while not (Held(held).is_set() if ended == "its answer no longer taken" else reading._find_sentinel(child.pid)):
            assert time.monotonic() < deadline and status_of(child.pid, 0) is None, "the child never came to its point"
            time.sleep(0.01)  # until it sends a beat every 2 ms, or waits in _request with its sentinel stopped
        [_, (sentinel, start)] = seen(child.pid)
        if ended == "its answer no longer taken":
            child.stdout.close()  # its next frame meets a closed pipe; its stdin stays open
        else:
            child.stdin.close()
        assert status_of(child.pid, 2) == 1, "the child outlived its pipe's end, or ended another way"
        assert gone_within(sentinel, start, 2), "its sentinel outlived it"
        assert status_of(bystander.pid, 0.1) is None, "a process the child did not make was ended"  # as above


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["gil-stall", "gil-stall-before-ready", "chatter"])
@pytest.mark.parametrize("loss", [signal.SIGKILL, signal.SIGCONT])
async def test_a_child_whose_sentinel_is_lost_while_it_holds_the_gil_is_ended_while_the_app_lives(
        tmp_path, reading_stub, loss, mode):
    """Its sentinel killed, or continued (it then ends), while the child stalls holding the GIL (after
    ready, or before it), or while it sends a frame every tick: the app's watch ends the child's group
    at its next tick, as the app's death no longer would."""
    reading_stub(mode, tmp_path, *(["60"] if mode.startswith("gil-stall") else []))
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    pending = asyncio.ensure_future(asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN))
    reader = None
    try:
        assert await asyncio.to_thread(Held(tmp_path).wait, 10)
        [child] = Held(tmp_path).held()
        reader = seen(child)
        [sentinel] = reading._children(child)
        await asyncio.sleep(0.2)  # in its stall
        os.kill(sentinel, loss)
        lost = time.monotonic()
        with pytest.raises(reading.ChildError, match="sentinel"):
            await asyncio.wait_for(pending, 5)
        assert time.monotonic() - lost < 0.5
        await ended_with_its_group(child, 0.5)
        reader = None  # gone: its numbers may be another process's from now on
    finally:
        end_reader(reader)  # a failed run leaves no child for the step limit to end


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", [signal.SIGKILL, signal.SIGCONT])
async def test_after_its_sentinel_is_lost_nothing_survives_the_apps_death(tmp_path, loss):
    """In a stand-in app: the sentinel lost while the child stalls holding the GIL; the app ends the group
    while it lives, and once the app is killed nothing of the reading is left."""
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    stub = [sys.executable, str(ROOT / "tests" / "reading_stub.py"), "gil-stall", str(tmp_path), "60"]
    app = await app_reading(path, sha256, stub)
    reader = None
    try:
        assert await asyncio.to_thread(Held(tmp_path).wait, 10)
        [child] = Held(tmp_path).held()
        reader = seen(child)
        [sentinel] = reading._children(child)
        await asyncio.sleep(0.2)
        os.kill(sentinel, loss)
        await ended_with_its_group(child, 0.5)  # by the app, whose watch saw its sentinel go
        app.kill()
        app.wait()
        await ended_with_its_group(child)
        reader = None  # gone: its numbers may be another process's from now on
    finally:
        end_group(app, reader)


@pytest.mark.asyncio
async def test_a_sentinel_that_ends_before_it_stops_fails_the_start_and_its_pid_is_never_signalled(
        tmp_path, reading_stub):
    reading_stub("sentinel-dies", tmp_path)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    # No start without a stopped sentinel, before ready ("sentinel" in the rare tick that sees its zombie
    # before the child reaps it).
    with pytest.raises(reading.ChildError, match="ended|sentinel"):
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    sentinel = (tmp_path / "sentinel").read_text()
    kills = (tmp_path / "kills").read_text() if (tmp_path / "kills").exists() else ""
    assert not any(line.split()[0] == sentinel for line in kills.splitlines())  # its pid, reaped, never signalled
    assert gone()


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [0.0, 0.01, 0.02])
async def test_a_child_whose_app_dies_while_it_starts_ends_too(tmp_path, delay):
    """The app killed delay seconds after the child started, before it could have made its sentinel:
    the child, finding its app gone once its sentinel is in place, ends at once and leaves none."""
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    stub = [sys.executable, str(ROOT / "tests" / "reading_stub.py"), "gil-stall", str(tmp_path), "60"]
    app = await app_reading(path, sha256, stub, then_kill_after=delay)
    reader = None
    try:
        line = await asyncio.wait_for(asyncio.to_thread(app.stdout.readline), 15)  # its child's pid, as it started
        assert line.strip(), "the stand-in app's child never started"
        child = int(line)
        reader = seen(child)
        app.wait()  # it killed itself
        await ended_with_its_group(child)
        reader = None  # gone: its numbers may be another process's from now on
    finally:
        end_group(app, reader)


async def app_reading(path, sha256, stub, app_code="", then_kill_after=None):
    """A stand-in app in a process of its own: reading.read with the stub as its child. With
    then_kill_after, it prints its child's pid as soon as the child has started and kills itself (SIGKILL)
    that many seconds later."""
    code = (app_code + "import os, signal, sys, threading, time; sys.path.insert(0, sys.argv[1]); "
            "from backend import extraction, reading; "
            "count = int(sys.argv[2]); reading.command = lambda: sys.argv[3:3 + count]; "
            "args = (sys.argv[3 + count], sys.argv[4 + count], extraction.MARKDOWN); ")
    if then_kill_after is None:
        code += "reading.read(*args)"
    else:
        code += ("threading.Thread(target=reading.read, args=args, daemon=True).start()\n"
                 "deadline = time.monotonic() + 10\n"
                 "while not reading.LIVE and time.monotonic() < deadline: pass\n"
                 "if not reading.LIVE: sys.exit(1)\n"
                 "print(next(iter(reading.LIVE)), flush=True); time.sleep(float(sys.argv[5 + count])); "
                 "os.kill(os.getpid(), signal.SIGKILL)")
    command = [sys.executable, "-c", code, str(ROOT), str(len(stub)), *stub, str(path), sha256,
               *([] if then_kill_after is None else [str(then_kill_after)])]
    with allow_command(*command):
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True)


async def app_working(path, sha256, stub, descriptors=1000):
    """A stand-in app in a process of its own, holding descriptors open (fewer where its hard limit is lower, keeping 256
    for itself, and none below that), that runs at once a reading, a page image and a reference file's parse (the most
    the app runs at once: materials.READINGS and RENDERS), each in the stub's child, until it is killed."""
    code = ("import os, resource, sys, threading; sys.path.insert(0, sys.argv[1]); "
            "from backend import extraction, reading; "
            "count = int(sys.argv[2]); reading.command = lambda: sys.argv[3:3 + count]; "
            "path, sha256, descriptors = sys.argv[3 + count], sys.argv[4 + count], int(sys.argv[5 + count]); "
            "limit = resource.RLIMIT_NOFILE; hard = resource.getrlimit(limit)[1]; "
            "soft = min(descriptors + 256, hard); resource.setrlimit(limit, (soft, hard)); "  # RLIM_INFINITY is the largest
            "kept = [os.open(os.devnull, os.O_RDONLY) for _ in range(max(0, soft - 256))]; "
            "jobs = [(reading.read, path, sha256, extraction.MARKDOWN), (reading.render, path, sha256, 1, 1.0), "
            "(reading.references, b'TY  - JOUR\\nTI  - A title\\nER  - \\n')]; "
            "[threading.Thread(target=job, args=args).start() for job, *args in jobs]")
    command = [sys.executable, "-c", code, str(ROOT), str(len(stub)), *stub, str(path), sha256, str(descriptors)]
    with allow_command(*command):
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def ended_with_its_group(child, seconds=2.0):
    """The child and every member of its process group (its sentinel) ended within seconds."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            os.killpg(child, 0)
        except ProcessLookupError:
            break  # ended, and reaped by launchd
        except PermissionError:
            pass  # ended, not yet reaped: a group of zombies only
        assert time.monotonic() < deadline, f"the child or its sentinel outlived the app by {seconds} s"
        await asyncio.sleep(0.01)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)  # the child itself, by its own pid


def end_group(app, reader):
    """Whatever a failed check left: the stand-in app, and the child's group (end_reader)."""
    if app.poll() is None:
        app.kill()
        app.wait()
    end_reader(reader)


def seen(child):
    """The reading child and its sentinel (its group: the child starts no other process) as the test saw
    them: each one's pid and start time, of those there. The child's pid is recorded for conftest's check
    that its group is left with no stopped process (a stand-in app's child is not in this process's LIVE)."""
    reading.LIVE.started.append(child)
    return [(pid, tuple(info.start)) for pid in (child, *reading._children(child)) if (info := reading._info(pid))]


def end_reader(reader):
    """A failed check's cleanup: the child's group first, while the child is still that process (the same
    start time: its pid, the group's id, is then no other process's), as a sentinel made after the test saw
    the child would otherwise stop for good once the child was ended by its pid; never the group of a child
    gone, as its id may be another's by then. Then each process the test saw, one by one, only while it is
    still that process; a pid taken by another process since is left alone."""
    if reader and reader[0][0] in reading.LIVE.started:  # the child, first in what seen() saw
        child, start = reader[0]
        if (info := reading._info(child)) is not None and tuple(info.start) == start:
            with contextlib.suppress(ProcessLookupError, PermissionError):  # EPERM: a group of zombies only
                os.killpg(child, signal.SIGKILL)
    for pid, start in reader or ():
        info = reading._info(pid)
        if info is not None and tuple(info.start) == start:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


# Child failures: each fails the reading cleanly, writes nothing, and Retry reads the file


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "reason"), [
    (("exit", 1), "unreadable_file"),
    (("signal", "SIGSEGV"), "unreadable_file"),
    (("signal", "SIGKILL"), "unreadable_file"),
    (("frame", "oversized"), "unreadable_file"),
    (("frame", "not-json"), "unreadable_file"),
    (("frame", "wrong-fields"), "unreadable_file"),
    (("frame", "wrong-types"), "unreadable_file"),
    (("frame", "bad-boxes"), "unreadable_file"),
    (("frame", "two-keys"), "unreadable_file"),
    (("frame", "unknown-error"), "unreadable_file"),
    (("frame", "unknown-kind"), "unreadable_file"),  # each as the database would refuse it at the commit
    (("frame", "surrogate"), "unreadable_file"),
    (("frame", "not-finite"), "unreadable_file"),
    (("frame", "negative"), "unreadable_file"),
    (("frame", "past-int64"), "unreadable_file"),
    (("frame", "deep-path"), "unreadable_file"),  # a section path past what any reading makes
    (("frame", "empty-heading"), "unreadable_file"),
    (("frame", "long-heading"), "unreadable_file"),
    (("frame", "nested"), "unreadable_file"),  # nested past the JSON parser's depth
    (("frame", "list-kind"), "unreadable_file"),  # a list where a name is due
    (("frame", "list-error"), "unreadable_file"),
    (("frame", "bigint-rect"), "unreadable_file"),  # an integer past a float, where a box's number is due
    (("frame", "no-page"), "unreadable_file"),  # a page image's report, not a reading's
    (("after-done", "beat"), "unreadable_file"),
    (("after-done", "exit"), "unreadable_file"),
    (("version",), "internal"),
    (("no-start",), "internal"),
])
async def test_a_child_that_fails_fails_its_reading_cleanly_and_retry_reads_it(
        tmp_path, monkeypatch, reading_stub, mode, reason):
    reading_stub(*mode)
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        [paper] = (await added(client, project, PDF))["materials"]
        run = await run_finished(client, paper["run_id"])
        assert (run["status"], run["result"], run["retryable"]) == ("failed", {"reason": reason}, True)
        assert await nothing_written(client) and gone()
        real_child(monkeypatch)
        again = await client.post(f"/api/runs/{paper['run_id']}/retry")
        assert (await run_finished(client, again.json()["run_id"]))["status"] == "succeeded"
        assert (await settled(client, project))[0]["state"] == "ready" and gone()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "kind"), [
    *((("frame", name), extraction.PDF) for name in (
        "long-passage", "empty-passage", "page-zero", "page-out-of-order", "no-page-in-a-pdf", "reversed-pdf-offsets", "one-offset",
        "confidence-past-one", "rectangle-backwards", "more-rectangles-than-characters", "progress-past-total")),
    *((("done", name), extraction.PDF)
      for name in ("page-past-pages", "scanned-past-pages", "ocr-needed-without-scans")),
    *((("frame", name), extraction.MARKDOWN) for name in ("page-in-a-text", "boxes-in-a-text", "reversed-offsets")),
    *((("done", name), extraction.MARKDOWN) for name in ("pages-in-a-text", "scanned-in-a-text")),
])
async def test_a_value_outside_what_the_extraction_promises_is_a_wrong_frame(tmp_path, reading_stub, mode, kind):
    """Section 7.1 and backend/extraction.py: a passage of 1 to 2,000 characters; a PDF's passages on its
    pages from 1, in order; offsets both there or neither, the start at most the end (a PDF's too); rectangles in
    order, at most one a character; a confidence from 0 to 1; scanned pages at most the pages; none of
    these in a text."""
    reading_stub(*mode)
    data = synthetic.paper_pdf() if kind == extraction.PDF else MARKDOWN[1]
    path, sha256 = stored(tmp_path, data)
    with pytest.raises(extraction.Unreadable) as unreadable:
        await asyncio.to_thread(reading.read, path, sha256, kind)
    assert unreadable.value.code == "unreadable_file" and gone()


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["read to its end", "stopped", "an unreadable file", "a crash"])
async def test_a_childs_sentinel_goes_with_it(tmp_path, reading_stub, ended):
    """Its process group (the child and its stopped sentinel) is empty once the child has ended, however
    it ended: the child leaves its sentinel to the kernel, which ends it once the child's group is orphaned."""
    data = b"%PDF-1.7\n not a whole PDF" if ended == "an unreadable file" else MARKDOWN[1]
    reached = None
    if ended == "a crash":
        reading_stub("signal", "SIGSEGV")
    elif ended != "an unreadable file":
        reached, go = hold_extraction(reading_stub, tmp_path)
        if ended == "read to its end":
            go.set()
    path, sha256 = stored(tmp_path, data)
    stats = {}

    def stop():
        if ended == "stopped" and reached.is_set():
            raise RuntimeError("stopped")

    kind = extraction.PDF if ended == "an unreadable file" else extraction.MARKDOWN
    if ended == "read to its end":
        await asyncio.to_thread(reading.read, path, sha256, kind, stop, stats=stats)
    else:
        with pytest.raises((RuntimeError, extraction.Unreadable)) as raised:
            await asyncio.to_thread(reading.read, path, sha256, kind, stop, stats=stats)
        assert not isinstance(raised.value, reading.ChildError)  # never taken for a lost sentinel
    await ended_with_its_group(stats["pid"])
    assert gone(stats["pid"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["done-then-stall", "finalize-stall"])
async def test_the_watch_holds_after_the_result_until_the_child_has_ended(tmp_path, reading_stub, mode):
    """A child that has sent its result and then stalls holding the GIL (still talking, or in its
    finalization with its output closed), its sentinel lost: ended."""
    reading_stub(mode, tmp_path)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    pending = asyncio.ensure_future(asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN))
    reader = None
    try:
        assert await asyncio.to_thread(Held(tmp_path).wait, 10)
        [child] = Held(tmp_path).held()
        reader = seen(child)
        [sentinel] = reading._children(child)
        await asyncio.sleep(0.2)
        os.kill(sentinel, signal.SIGKILL)
        with pytest.raises(reading.ChildError, match="sentinel"):
            await asyncio.wait_for(pending, 5)
        await ended_with_its_group(child, 0.5)
        reader = None  # gone: its numbers may be another process's from now on
    finally:
        end_reader(reader)  # a failed run leaves no stalled child for the step limit to end


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["SIGKILL", "SIGCONT"])
async def test_a_sentinel_lost_before_the_watch_has_seen_it_stopped_ends_the_child(tmp_path, reading_stub, loss):
    """Lost as soon as it has stopped, then the child stalls holding the GIL before ready: the watch, which
    never saw it stopped (its first look waits for the loss), finds it gone (the child's zombie) and ends
    the child's group."""
    reading_stub("sentinel-lost-at-once", tmp_path, loss)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    looks = []

    def stop():  # called once before the child starts, then at every tick: the first tick waits for the loss
        looks.append(None)
        if len(looks) == 2:
            Held(tmp_path).wait(10)

    pending = asyncio.ensure_future(asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN, stop))
    reader = None
    try:
        assert await asyncio.to_thread(Held(tmp_path).wait, 10)
        [child] = Held(tmp_path).held()
        reader = seen(child)
        with pytest.raises(reading.ChildError, match="sentinel"):
            await asyncio.wait_for(pending, 5)
        await ended_with_its_group(child, 0.5)
        reader = None  # gone: its numbers may be another process's from now on
    finally:
        end_reader(reader)  # a failed run leaves no child for the step limit to end


def record(status=reading._SSTOP, ppid=1, pgid=1, flags=0):
    info = reading._BsdInfo()
    info.status, info.ppid, info.pgid, info.flags = status, ppid, pgid, flags
    return info


def test_a_failed_checks_cleanup_ends_only_the_processes_it_saw(monkeypatch):
    """end_reader: the child's group, then the child and its sentinel the test saw, each while the child or it
    is still that process; never a pid taken by a process started since, nor one gone, nor the group of a
    child gone; the sentinel even once the child is gone."""
    ended, records = [], {5: record(pgid=5), 6: record(ppid=5, pgid=5)}
    records[5].start[0], records[6].start[0] = 100, 101
    monkeypatch.setattr(reading, "LIVE", type(reading.LIVE)())  # pid 5 is no child of this run's
    monkeypatch.setattr(reading, "_info", records.get)
    monkeypatch.setattr(reading, "_children", lambda pid: [6])
    monkeypatch.setattr(os, "kill", lambda pid, sig: ended.append(pid))
    monkeypatch.setattr(os, "killpg", lambda group, sig: ended.append(-group))
    reader = seen(5)
    records[5].start[0] = 200  # the child's pid taken by a process started since
    del records[6]  # the sentinel gone
    end_reader(reader)
    end_reader(None)
    assert ended == []
    records[6] = record(ppid=1, pgid=5)
    records[6].start[0] = 101  # the sentinel left behind, its child gone
    end_reader(reader)
    assert ended == [6]
    records[5].start[0] = 100  # the child itself still there: its group first
    end_reader(reader)
    assert ended == [6, -5, 5, 6]
    del records[5], records[6]  # no process has the child's pid: a group with its id may be another's
    end_reader(reader)
    assert ended == [6, -5, 5, 6]


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_sentinel_whose_child_is_ended_by_its_pid_before_it_stops_is_found_left_stopped(interrupted, monkeypatch):
    """How a stopped process outlives a reading (state T, its parent launchd): its child ended by the
    child's own pid, not its group, after making its sentinel and before the sentinel stopped, leaves a
    group orphaned with no stopped member, which the kernel never signals; the sentinel then stops for
    good. conftest's check finds it by the child's pid, its group's id. Interrupted just after the fork,
    the test itself ends the whole group (reading._end), so it leaves nothing stopped either."""
    from conftest import _stopped_left

    if interrupted:
        monkeypatch.setattr(reading, "_info", lambda pid: (_ for _ in ()).throw(KeyboardInterrupt))

    command = [sys.executable, "-c", "import os, signal, time\n"
               "pid = os.fork()\n"
               "if pid == 0:\n"
               "    while os.getppid() != 1: time.sleep(0.01)\n"  # its child gone, then it stops
               "    os.kill(os.getpid(), signal.SIGSTOP); os._exit(0)\n"
               "print(pid, flush=True); time.sleep(30)\n"]
    with allow_command(*command):
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, process_group=0)
    reading.LIVE.started.append(child.pid)  # conftest's check reports it if this test does not end it
    stand_in = start = None
    try:
        stand_in = int(child.stdout.readline())
        start = tuple(reading._info(stand_in).start)
        child.kill()  # by its pid, before its stand-in sentinel has stopped
        child.wait()
        deadline = time.monotonic() + 5
        while not _stopped_left({child.pid}) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _stopped_left({child.pid}) == [stand_in]
    except KeyboardInterrupt:
        assert interrupted
    finally:
        if start is not None and (info := reading._info(stand_in)) is not None and tuple(info.start) == start:
            os.kill(stand_in, signal.SIGKILL)  # by its pid, while it is still that process; launchd reaps it
        if child.poll() is None:
            reading._end(child)  # its whole group, the stand-in sentinel with it, before the child is reaped
        child.stdout.close()
    deadline = time.monotonic() + 5
    while _stopped_left({child.pid}) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _stopped_left({child.pid}) == []


def test_ending_a_child_ends_a_sentinel_its_groups_first_kill_missed(monkeypatch):
    """reading._end: a sentinel the child makes just as its group's kill comes is not ended by that kill (on
    macOS, 31 of 1,000 such kills, timed at random against a child forking without pause, left one stopped
    for good). The group is ended again once the child has ended, before it is reaped, which ends
    it. Here the first kill reaches the child alone, as that fork leaves it; the stand-in sentinel stops
    once its child is gone."""
    command = [sys.executable, "-c", "import os, signal, time\n"
               "pid = os.fork()\n"
               "if pid == 0:\n"
               "    while os.getppid() != 1: time.sleep(0.01)\n"
               "    os.kill(os.getpid(), signal.SIGSTOP); os._exit(0)\n"
               "print(pid, flush=True); time.sleep(30)\n"]
    with allow_command(*command):
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, process_group=0)
    reading.LIVE.started.append(child.pid)  # conftest's check reports it if this test does not end it
    real, missed, stand_in, start = os.killpg, [], None, None

    def killpg(group, sig):
        if missed:
            return real(group, sig)
        missed.append(group)
        os.kill(group, sig)  # the child alone

    try:
        stand_in = int(child.stdout.readline())
        start = tuple(reading._info(stand_in).start)
        monkeypatch.setattr(os, "killpg", killpg)
        assert reading._end(child) == -signal.SIGKILL and missed == [child.pid]
        monkeypatch.undo()
        deadline = time.monotonic() + 5
        while (info := reading._info(stand_in)) is not None and tuple(info.start) == start:
            assert time.monotonic() < deadline, "the sentinel the first kill missed was left"
            time.sleep(0.02)
    finally:
        monkeypatch.undo()
        if start is not None and (info := reading._info(stand_in)) is not None and tuple(info.start) == start:
            os.kill(stand_in, signal.SIGKILL)  # by its pid, while it is still that process; launchd reaps it
        reading._end(child)
        child.stdout.close()


def test_a_sentinel_is_its_childs_stopped_child_in_its_group(monkeypatch):
    """A stopped process whose parent is the child and whose group is the child's; a pid taken by another
    process (another parent, or another group), one continued, and one with no record (a zombie) is not."""
    records = {}
    monkeypatch.setattr(reading, "_info", records.get)
    records[2] = record()
    assert reading._stopped_member(1, 2)
    for changed in (record(ppid=9), record(pgid=9), record(status=2), None):  # 2: SRUN
        records[2] = changed
        assert not reading._stopped_member(1, 2)


def test_a_sentinel_is_found_once_it_has_stopped_and_still_if_lost_since(monkeypatch):
    """Not while it starts (running, before it stops itself); once stopped; and once gone after that, the
    child's zombie with no record, which the watch then reads as lost."""
    records, kids = {3: record(status=2)}, [3]
    monkeypatch.setattr(reading, "_info", records.get)
    monkeypatch.setattr(reading, "_children", lambda pid: kids)
    assert reading._find_sentinel(1) is None  # starting
    records[3] = record()
    assert reading._find_sentinel(1) == 3  # stopped
    del records[3]
    assert reading._find_sentinel(1) == 3  # its zombie
    kids.clear()
    assert reading._find_sentinel(1) is None


def test_a_sentinel_is_lost_only_while_its_child_goes_on(monkeypatch):
    """A sentinel no longer stopped beside its child is lost while the child's record shows it going on;
    an ending child has a record marked exiting or none (its sentinel goes only then), and one with none
    is lost unless its end can be waited for within EXIT_SECONDS."""
    records, exited, read = {1: record(ppid=0, pgid=1), 2: record()}, [False], []
    monkeypatch.setattr(reading, "_info", lambda pid: read.append(pid) or records.get(pid))
    monkeypatch.setattr(reading, "_exited", lambda pid: exited[0])
    assert not reading._lost(1, 2)  # still stopped beside it
    records[2] = record(status=2)  # continued
    read.clear()
    assert reading._lost(1, 2)  # and the child going on: lost
    assert read == [2, 1]  # the sentinel first: a child whose record was read first could go into its exit after
    assert reading._lost(1, None)  # none found after ready: lost
    records[1] = record(ppid=0, pgid=1, flags=reading._INEXIT)
    assert not reading._lost(1, 2)  # the child in its exit
    del records[1]
    started = time.monotonic()
    threading.Timer(1.5, exited.__setitem__, (0, True)).start()  # an exit as slow as a starved one
    assert not reading._lost(1, 2)  # no record: in its exit, waited for
    assert time.monotonic() - started >= 1.5
    exited[0] = False
    monkeypatch.setattr(reading, "EXIT_SECONDS", 0.2)
    started = time.monotonic()
    assert reading._lost(1, 2)  # no record, and no end to wait for: lost (fails closed)
    assert 0.2 <= time.monotonic() - started < 2
    exited[0] = True
    assert not reading._lost(1, 2)  # no record, and it has exited


def test_a_childs_children_are_all_listed(monkeypatch):
    """However many there are: libproc fills what room it is given and says how many it filled."""
    for count in (0, 1, 63, 64, 65, 300):
        def listed(pid, buffer, size, count=count):
            filled = min(count, size // ctypes.sizeof(ctypes.c_int))
            ctypes.memmove(buffer, (ctypes.c_int * filled)(*range(100, 100 + filled)), filled * 4)
            return filled

        monkeypatch.setattr(reading, "_lib", lambda listed=listed: type("Lib", (), {"proc_listchildpids": listed}))
        assert reading._children(1) == list(range(100, 100 + count))


@pytest.mark.asyncio
@pytest.mark.parametrize("count", range(8))
async def test_a_child_ending_at_any_point_of_a_tick_is_not_taken_for_a_lost_sentinel(tmp_path, reading_stub, count):
    """The kernel lets an ending child's sentinel go while the child's end cannot yet be waited for: an
    unreadable file, never ChildError (the child exits 1 some 0 to 10 ms into a tick)."""
    reading_stub("quiet-exit", 0.05 + count * 0.00125)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with pytest.raises(extraction.Unreadable, match="unreadable_file"):
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    assert gone()


@pytest.mark.asyncio
@pytest.mark.parametrize(("size", "taken"), [("huge", False), ("two pixels past", False), ("a pixel past", True)])
async def test_a_page_image_past_its_bounds_is_a_wrong_frame(tmp_path, reading_stub, size, taken):
    """Past MAX_PAGE_PIXELS, or MAX_PAGE_SIDE by more than the one pixel pypdfium2's rounding up may add."""
    reading_stub("png", size)
    path, sha256 = stored(tmp_path, synthetic.paper_pdf())
    if taken:
        assert (await asyncio.to_thread(reading.render, path, sha256, 1, 2.0)).startswith(reading._PNG)
    else:
        with pytest.raises(extraction.Unreadable):
            await asyncio.to_thread(reading.render, path, sha256, 1, 2.0)
    assert gone()


@pytest.mark.asyncio
async def test_a_child_whose_sigchld_is_ignored_before_its_main_starts_with_its_sentinel_and_reads(tmp_path,
                                                                                                   monkeypatch):
    """A child in which SIGCHLD is ignored before main() runs (as a library imported first might, which on
    macOS makes the kernel reap its children unasked; an ignored SIGCHLD inherited through exec does not, so
    the child starts here in the process that ignored it) starts with its sentinel stopped and reads. The
    child resets SIGCHLD, so a sentinel lost while it works stays its zombie, its pid not free for another
    process to take, until the child ends (the app's watch also checks the sentinel's parent)."""
    command = [sys.executable, "-c", "import runpy, signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN); "
               "sys.argv = ['backend.reading']; runpy.run_module('backend.reading', run_name='__main__')"]
    monkeypatch.setattr(reading, "command", lambda: command)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with allow_command(*command):
        read = await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    assert read == extraction.extract(MARKDOWN[1], extraction.MARKDOWN) and gone()


def test_a_childs_lost_sentinel_stays_its_zombie_though_sigchld_was_ignored():
    """With SIGCHLD ignored before the sentinel is made, macOS would reap it unasked once it ends, freeing
    its pid for another process: the child resets SIGCHLD, so a sentinel killed stays its zombie."""
    command = [sys.executable, "-c", "import os, signal, sys, time; sys.path.insert(0, sys.argv[1]); "
               "signal.signal(signal.SIGCHLD, signal.SIG_IGN); from backend import reading; "
               "sentinel = reading._sentinel(); os.kill(sentinel, signal.SIGKILL); time.sleep(0.2); "
               "sys.exit(0 if os.waitid(os.P_PID, sentinel, os.WEXITED | os.WNOHANG | os.WNOWAIT) else 3)",
               str(ROOT)]
    with allow_command(*command):
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, process_group=0)
    reading.LIVE.started.append(child.pid)  # conftest's check reports a process left stopped in its group
    try:
        assert child.wait(timeout=30) == 0
    finally:
        reading._end(child)  # a timeout or an interruption: its group too, as the app ends a child's


@pytest.mark.asyncio
async def test_a_missing_or_changed_file_and_a_child_that_cannot_start(tmp_path, monkeypatch):
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with pytest.raises(FileNotFoundError):
        await asyncio.to_thread(reading.read, tmp_path / ("0" * 64), "0" * 64, extraction.MARKDOWN)
    path.write_bytes(b"# Changed\n")
    with pytest.raises(FileNotFoundError):
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    missing = [str(tmp_path / "no-such-program")]
    monkeypatch.setattr(reading, "command", lambda: missing)
    with allow_command(*missing), pytest.raises(reading.ChildError):
        await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    assert gone()


@pytest.mark.asyncio
async def test_a_page_image_stopped_at_a_ceiling_says_which_and_one_whose_child_fails_cannot_be_read(
        tmp_path, monkeypatch, reading_stub):
    """Past its memory ceiling, 409 memory_limit; silent past the step limit, 409 step_limit (not a file
    that cannot be read: it was stopped); a child that crashes, does not start or sends a wrong frame,
    409 file_missing."""
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        await added(client, project, PDF)
        [paper] = await settled(client, project)
        url = f"/api/material-versions/{paper['version']['id']}/pages"
        monkeypatch.setattr(reading, "RENDER_CEILING", 1024 * 1024)
        answer = await client.get(f"{url}/1")
        assert (answer.status_code, answer.json()["code"]) == (409, "memory_limit")
        monkeypatch.setattr(reading, "RENDER_CEILING", 512 * 2**20)
        step = reading.STEP_SECONDS
        monkeypatch.setattr(reading, "STEP_SECONDS", 0.5)
        reading_stub("stall")
        answer = await client.get(f"{url}/1")
        assert (answer.status_code, answer.json()["code"]) == (409, "step_limit")
        monkeypatch.setattr(reading, "STEP_SECONDS", step)
        for mode in (("signal", "SIGSEGV"), ("no-start",), ("version",), ("frame", "list-error")):
            reading_stub(*mode)
            assert (await client.get(f"{url}/1")).json()["code"] == "file_missing", mode
        real_child(monkeypatch)
        assert (await client.get(f"{url}/1")).status_code == 200
        assert (await client.get(f"{url}/9")).status_code == 404
        assert gone()


# Results come back bounded


@pytest.mark.asyncio
async def test_a_frame_past_its_bound_is_refused_from_its_header(tmp_path, reading_stub):
    reading_stub("frame", "oversized")  # a header of 4 GiB, then 64 MiB the parent never takes
    path, sha256 = stored(tmp_path, MARKDOWN[1])

    def measured():
        tracemalloc.start()
        try:
            reading.read(path, sha256, extraction.MARKDOWN)
        except extraction.Unreadable as unreadable:
            return unreadable.code, tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    code, peak = await asyncio.to_thread(measured)
    assert code == "unreadable_file" and gone()
    assert peak < 2 * 2**20, f"{peak / 2**20:.1f} MiB"


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", ["MAX_TEXT_CHARS", "MAX_BUILT_CHARS", "MAX_RECTS", "MAX_PASSAGES"])
async def test_a_reading_past_what_its_bounds_allow_is_counted_as_it_arrives_and_refused(tmp_path, monkeypatch, bound):
    monkeypatch.setattr(reading if bound == "MAX_PASSAGES" else extraction, bound, 1)  # here only, not in the child
    path, sha256 = stored(tmp_path, synthetic.paper_pdf())
    with pytest.raises(extraction.Unreadable) as unreadable:
        await asyncio.to_thread(reading.read, path, sha256, extraction.PDF)
    assert unreadable.value.code == "unreadable_file" and gone()


@pytest.mark.asyncio
async def test_the_largest_passage_a_reading_makes_fits_a_frame():
    astral = "\U0001d4b3"  # twelve bytes in a frame
    path = [astral * extraction.MAX_HEADING_CHARS] * 10  # a DOCX heading's levels, 0 to 9
    rects = [[-1.2345678901234567e+300] * 4] * extraction.MAX_PASSAGE  # one a character, each its own line
    passage = [astral * 10, astral * extraction.MAX_PASSAGE, 2**31, path, 2**31, 2**31,
               {"rects": rects, "ocr": {"confidence": 0.123456789}}]
    assert len(json.dumps({"passage": passage}, separators=(",", ":"))) < reading.MAX_FRAME


# The same results as in process


def materials():
    return {"pdf": (synthetic.paper_pdf(), extraction.PDF),
            "rotated": (synthetic.paper_pdf(rotation=90), extraction.PDF),
            "scanned": (synthetic.paper_pdf(scanned=2), extraction.PDF),
            "letter": (synthetic.scanned_letter(), extraction.PDF),
            "docx": (synthetic.paper_docx(), extraction.DOCX), "html": (synthetic.paper_html(), extraction.HTML),
            "markdown": (synthetic.paper_markdown(), extraction.MARKDOWN),
            "latex": (synthetic.paper_latex(), extraction.LATEX),
            "table": (synthetic.docx([("Heading1", "Results"), (None, "Before the table.")], tables=[synthetic.TABLE]),
                      extraction.DOCX)}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(materials()))
async def test_every_synthetic_material_reads_in_its_child_as_in_process(tmp_path, name):
    data, kind = materials()[name]
    path, sha256 = stored(tmp_path, data)
    assert await asyncio.to_thread(reading.read, path, sha256, kind) == extraction.extract(data, kind)
    assert gone()


def wrapped_table_pdf(rows=24, pad=8):
    """A PDF table past MAX_PASSAGE whose rows' first cells wrap onto a line of their own: a piece of it
    begins on a wrapped line, whose characters PDFium numbers after its row's later cells (its range
    the span of its characters, not its first's index to its last's, which would run backwards)."""
    y, page = 1900, []
    for r in range(rows):
        page += [(72, y, 10, f"Employment rate group {r:02d}" + "x" * pad),
                 (330, y, 10, f"Share of jobs bracket {r:02d}"), (470, y, 10, f"0.{r:02d}")]
        page.append((72, y - 12, 10, "of adults aged 25"))
        y -= 24
    return synthetic.pdf([page], size=(612, 2000))


@pytest.mark.asyncio
async def test_a_pdf_table_piece_beginning_on_a_wrapped_line_reads_the_same_in_its_child(tmp_path):
    data = wrapped_table_pdf()
    expected = extraction.extract(data, extraction.PDF)
    assert expected.passages[1].text.startswith("aged 25 | ")  # the case
    assert all(p.char_start <= p.char_end for p in expected.passages)
    path, sha256 = stored(tmp_path, data)
    assert await asyncio.to_thread(reading.read, path, sha256, extraction.PDF) == expected and gone()


@pytest.mark.asyncio
async def test_page_images_render_in_their_child_byte_for_byte_as_in_process(tmp_path):
    tall = _raw_pdf([b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                     b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1 1000000] >>"])  # at the side bound
    for data, number, scale in [(synthetic.paper_pdf(), 1, 0.5), (synthetic.paper_pdf(), 2, 1.5),
                                (synthetic.paper_pdf(), 1, 3.0), (synthetic.paper_pdf(rotation=90), 1, 2.0),
                                (synthetic.paper_pdf(scanned=1), 1, 3.0), (tall, 1, 3.0),
                                # a strip whose long side, at the side bound, pypdfium2 rounds up to 20,001 pixels
                                (synthetic.pdf([[(72, 50, 10, "A strip")]], size=(8283.1, 100)), 1, 3.0)]:
        path, sha256 = stored(tmp_path, data)
        image = await asyncio.to_thread(reading.render, path, sha256, number, scale)
        assert image == extraction.render_page(data, number, scale)
    assert gone()


# What the child may do


@pytest.mark.asyncio
async def test_the_child_refuses_connections_lookups_and_processes_and_still_reads(tmp_path, reading_stub):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    try:
        reading_stub("probe", tmp_path, listener.getsockname()[1])
        path, sha256 = stored(tmp_path, MARKDOWN[1])
        read = await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
        assert read == extraction.extract(MARKDOWN[1], extraction.MARKDOWN)
        # Each connection and send, to an address or a host name, through the socket class or the C class, is
        # refused where the socket would be made (socket.__new__): before any name could be resolved.
        found = json.loads((tmp_path / "probe").read_text())
        assert found == {**{route: "socket.__new__" for route in (
            "connect", "connect by name", "connect_ex by name", "sendto by name", "sendmsg by name",
            "the C class by name")}, "lookup": "socket.getaddrinfo", "process": "subprocess.Popen"}
        with pytest.raises(BlockingIOError):
            listener.accept()  # nothing reached it
    finally:
        listener.close()


@pytest.mark.asyncio
async def test_a_crashing_child_that_printed_a_file_name_and_text_leaves_neither_in_the_log(
        tmp_path, reading_stub, caplog, capfd):
    import logging
    caplog.set_level(logging.DEBUG)
    secret = "Participant-Nine-Canary"
    reading_stub("canary", secret)
    async with started(tmp_path / "data") as client:
        project = await project_of(client)
        [paper] = (await added(client, project, (f"{secret}.md", f"# {secret}\n\n{secret} said this.".encode())))[
            "materials"]
        assert (await run_finished(client, paper["run_id"]))["result"] == {"reason": "unreadable_file"}
    captured = capfd.readouterr()
    assert secret not in caplog.text + captured.out + captured.err and gone()


@pytest.mark.asyncio
async def test_a_reading_writes_no_file(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    path, sha256 = stored(folder, synthetic.paper_pdf(scanned=1))
    before = sorted(folder.rglob("*"))
    await asyncio.to_thread(reading.read, path, sha256, extraction.PDF)
    await asyncio.to_thread(reading.render, path, sha256, 1, 2.0)
    assert sorted(folder.rglob("*")) == before


def test_the_child_imports_no_database_server_or_window():
    """The reading module, and every parser it drives on a synthetic file (OCR aside: pyobjc's Quartz
    bindings import AppKit, which the app's own process did for OCR before), load none of them."""
    code = ("import sys; sys.path.insert(0, 'tests'); import backend.reading, backend.extraction as x; "
            "import synthetic_materials as s; "
            "[x.extract(d, k) for d, k in [(s.paper_pdf(), x.PDF), (s.paper_docx(), x.DOCX), (s.paper_html(), x.HTML), "
            "(s.paper_markdown(), x.MARKDOWN), (s.paper_latex(), x.LATEX)]]; x.render_page(s.paper_pdf(), 1); "
            "print(' '.join(sorted(sys.modules)))")
    command = [sys.executable, "-c", code]
    with allow_command(*command):
        loaded = set(subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=True).stdout.split())
    forbidden = {"sqlite3", "_sqlite3", "apsw", "fastapi", "starlette", "uvicorn", "httpx", "webview", "AppKit",
                 "backend.db", "backend.app", "backend.desktop", "backend.runs", "backend.materials"}
    assert "pypdfium2" in loaded and "pylatexenc" in loaded and not loaded & forbidden


def test_only_the_child_parses_a_material():
    """No backend module but backend/reading.py's child side calls extraction.extract or render_page,
    under whatever name it imports backend.extraction."""
    callers = set()
    for path in sorted((ROOT / "backend").rglob("*.py")):
        if path.name == "extraction.py":
            continue
        tree = ast.parse(path.read_text())
        names = {"extraction"}  # the module, as each import names it
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.asname for a in node.names if a.name == "backend.extraction" and a.asname}
            elif isinstance(node, ast.ImportFrom) and node.module == "backend":
                names |= {a.asname or a.name for a in node.names if a.name == "extraction"}
            elif isinstance(node, ast.ImportFrom) and node.module == "backend.extraction" \
                    and {a.name for a in node.names} & {"extract", "render_page"}:
                callers.add(path.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ("extract", "render_page") \
                    and (isinstance(node.value, ast.Name) and node.value.id in names
                         or ast.unparse(node.value) == "backend.extraction"):
                callers.add(path.name)
    assert callers == {"reading.py"}


def test_only_the_reading_childs_whole_command_is_allowed():
    for command in ([sys.executable, "-c", "pass"], [sys.executable, "-m", "backend.reading", "--other"],
                    [sys.executable, "-m", "backend.app"]):
        with pytest.raises(NetworkBlocked):
            subprocess.run(command, cwd=ROOT)


@pytest.mark.asyncio
async def test_the_packaged_entry_starts_a_reading_before_anything_else(tmp_path, monkeypatch):
    """tools/app.py --read-material, as the frozen app runs it (here from source, through runpy)."""
    command = [sys.executable, "-c", "import runpy, sys; sys.argv = ['Scholia', '--read-material'];"
               " runpy.run_path('tools/app.py', run_name='__main__')"]
    monkeypatch.setattr(reading, "command", lambda: command)
    path, sha256 = stored(tmp_path, MARKDOWN[1])
    with allow_command(*command):
        read = await asyncio.to_thread(reading.read, path, sha256, extraction.MARKDOWN)
    assert read == extraction.extract(MARKDOWN[1], extraction.MARKDOWN) and gone()
