"""A lookup killed by SIGKILL at its writes, then launched again on the same folder (slice-1 spec F3a step 3 and 6.1).

A child process (tests/lookup_restart_child.py) runs the app on the folder, behind the tests' network block, and kills
itself inside an outcome's write (its statements done, its commit not), as soon as one has committed, or at the run's
terminal write. The answer and its step are one transaction, so no kill falls between them: these points are the
nearest on each side. The launch after must ask for what was left and nothing that had committed, each request with
its outbound audit row, and end the run once. What a launch after a kill at the lookup's hold points does is
tests/test_lifecycle_kill.py's (its `committed` hold has a resolved and a not found answer committed before it)."""

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from network_guard import allow_command
from scholia_app import MockProvider, MockScholarly, background_idle, run_finished, started
from test_lifecycle_kill import command_of, in_session
from test_lookup_restart import (FIRST, HELD, LAST, RECORDS, UNKNOWN, asked, crossref, openalex, outbound,
                                 quick, steps)  # noqa: F401  (quick: no pacing, short retries)
from test_materials import rows, until
from test_search import index_rows

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parents[1]
CHILD = Path(__file__).with_name("lookup_restart_child.py")


def killed(tmp_path, point, *options):
    """The child's report once it has killed itself at point, within 60 s, with no Internet socket made in it and no
    process of its session left."""
    command = [sys.executable, str(CHILD), str(tmp_path / "data"), point, *options]
    with allow_command(*command), open(tmp_path / "child.stderr", "ab") as stderr:
        child = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr,
                                 start_new_session=True)
    try:
        child.wait(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        deadline = time.monotonic() + 3
        while (left := in_session(child.pid)) and time.monotonic() < deadline:
            time.sleep(0.02)
        left = [(pid, command_of(pid)) for pid in left]
        for pid, _ in left:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    assert child.returncode == -signal.SIGKILL, (tmp_path / "child.stderr").read_text()[-3000:]
    assert left == []
    marker = json.loads((tmp_path / "point.json").read_text())
    (tmp_path / "point.json").unlink()
    assert marker["sockets"] == []
    return marker


OF = {FIRST: [openalex(FIRST)], UNKNOWN: [openalex(UNKNOWN), crossref(UNKNOWN)], HELD: [openalex(HELD)],
      LAST: [openalex(LAST)]}
ONCE = [(FIRST, "resolved"), (UNKNOWN, "not_found"), (HELD, "resolved"), (LAST, "resolved")]


@pytest.mark.parametrize("points, options, launches, recorded", [
    # killed inside HELD's write, FIRST and UNKNOWN committed: HELD's answer and step are both gone; asked again
    (["in_apply:3"], (), [OF[FIRST] + OF[UNKNOWN] + OF[HELD], OF[HELD] + OF[LAST]], ONCE),
    # killed as soon as HELD's write committed: HELD is settled; only LAST is left
    (["after_commit:3"], (), [OF[FIRST] + OF[UNKNOWN] + OF[HELD], OF[LAST]], ONCE),
    # killed at the terminal write: nothing is left to ask
    (["before_final:0"], (), [OF[FIRST] + OF[UNKNOWN] + OF[HELD] + OF[LAST], []], ONCE),
    # killed twice: once FIRST committed, then, in the launch after, once that launch's first write committed
    (["after_commit:1", "after_commit:1"], (), [OF[FIRST], OF[UNKNOWN], OF[HELD] + OF[LAST]], ONCE),
    # FIRST unavailable (OpenAlex three times, Crossref with no record of it), its identifier kept with that outcome;
    # killed once HELD's write committed: a kept identifier is not an answer, so FIRST is asked again, with LAST
    (["after_commit:3"], ("unavailable",), [OF[FIRST] * 3 + [crossref(FIRST)] + OF[UNKNOWN] + OF[HELD],
                                            OF[FIRST] + OF[LAST]],
     [(FIRST, "unavailable"), (UNKNOWN, "not_found"), (HELD, "resolved"), (FIRST, "resolved"), (LAST, "resolved")]),
], ids=["inside a write", "once a write committed", "at the terminal write", "twice", "an identifier kept unanswered"])
async def test_killed_at_an_outcomes_write(tmp_path, points, options, launches, recorded):
    made = []
    for n, point in enumerate(points):
        marker = killed(tmp_path, point, *options, *(["again"] if n else []))
        made.append([tuple(request) for request in marker["requests"]])
    run_id, ids = marker["run_id"], dict(zip((FIRST, UNKNOWN, HELD, LAST), marker["papers"]))
    mock = MockScholarly(openalex=RECORDS)
    async with started(tmp_path / "data", MockProvider(scholarly=mock), setup=False) as client:
        run = await run_finished(client, run_id)
        made.append(asked(mock))
        assert made == launches
        assert (run["status"], run["result"]) == ("succeeded", {"identifiers": 4, "resolved": 3})
        assert await steps(client, run_id) == [(ids[doi], outcome) for doi, outcome in recorded]
        assert [destination for destination, _, _ in await outbound(client)] == [
            f"https://{host}:443" for launch in made for host, _ in launch]
        await background_idle(client)
        assert await rows(client, "SELECT id FROM runs WHERE status = 'running'") == []


async def test_killed_once_a_title_change_committed_the_paper_is_found_by_its_new_title(tmp_path):
    # An upload's answer changes its title to one whose word (zephyr) is in no file's text: the write queues its
    # passages to be filed under the new title and records the index run. Killed as soon as that write committed,
    # before the index run was started. The launch asks only for HELD (its own mock has no record with that word), and
    # the first paper's passages, and no other's, are then found by the word.
    marker = killed(tmp_path, "after_commit:1", "uploads")
    run_id, project, (first, held) = marker["run_id"], marker["project"], marker["papers"]
    assert [tuple(request) for request in marker["requests"]] == [openalex(FIRST)]
    mock = MockScholarly(openalex=RECORDS)
    async with started(tmp_path / "data", MockProvider(scholarly=mock), setup=False) as client:
        assert (await run_finished(client, run_id))["status"] == "succeeded"
        assert asked(mock) == [openalex(HELD)]
        assert await rows(client, "SELECT title FROM materials WHERE id = ?", first) == [("Zephyr Accounts",)]
        await background_idle(client)
        found = await until(lambda: asyncio.to_thread(client.state["index"].keyword, project, "zephyr", 50),
                            "indexed under its new title")
        of_first = {passage for passage, paper, _, _ in await index_rows(client, project) if paper == first}
        assert of_first and set(found) <= of_first
        assert await steps(client, run_id) == [(first, "resolved"), (held, "resolved")]
