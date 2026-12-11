"""A launch of the app that looks up papers through the repository's mock services and kills itself by SIGKILL at a
point of the lookup's writes (tests/test_lookup_restart_kill.py):

    lookup_restart_child.py DATA POINT [again] [uploads] [unavailable]

POINT is one of:
- in_apply:N, inside the transaction of the run's Nth outcome write of this launch, once materials._apply has written
  the paper, the kept identifier and the step, before the commit;
- after_commit:N, as soon as the run's Nth outcome write of this launch has committed (materials._write_if_running
  has returned), before anything else;
- before_final:0, at the entry of the run's terminal write (Harness._finish_local), every outcome committed.
The papers are a reference file's four (FIRST, UNKNOWN, HELD and LAST of tests/test_lookup_restart.py), or with
`uploads` two files of the researcher's giving FIRST and HELD, FIRST's answer giving its paper a title whose word
(zephyr) is in no file. With `unavailable` no source answers for FIRST (OpenAlex three times; Crossref has no record of
it). With `again` it is a launch on the folder an earlier child left: nothing is added, and the launch's kick starts
the run again. Just before the signal it writes DATA's parent's point.json (written beside it and renamed, so it is
read whole): the run, its project, its papers, the requests this launch made, and every Internet socket made,
connection, sending or name lookup in its own Python process (an audit hook added before the network block's own).
"""

import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

import asyncio  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402
import time  # noqa: E402

SOCKETS = []  # each Internet socket made, its connection or sending, and each name lookup, here: none is allowed
_NETWORK = (socket.AF_INET, socket.AF_INET6)


def _audit(event, args):
    if event == "socket.__new__" and args[1] in _NETWORK or event in (
            "socket.connect", "socket.sendto", "socket.sendmsg") and args[0].family in _NETWORK or event in (
            "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"):
        SOCKETS.append(event)


sys.addaudithook(_audit)
import conftest  # noqa: E402,F401  the tests' network block, as every test runs behind it
import backend.lookup as lookup  # noqa: E402
import backend.materials as materials  # noqa: E402
from backend import reading  # noqa: E402
from network_guard import allow_command  # noqa: E402
from scholia_app import MockProvider, MockScholarly, openalex_work, started  # noqa: E402
from test_lookup_restart import FIRST, HELD, LAST, RECORDS, UNKNOWN, papers, uploads  # noqa: E402
from test_materials import added, project_of, rows  # noqa: E402
from test_reference_import import imported  # noqa: E402

DATA, POINT, OPTIONS = Path(sys.argv[1]), sys.argv[2], set(sys.argv[3:])
NAME, NUMBER = POINT.split(":")[0], int(POINT.split(":")[1])
MOCK = MockScholarly(openalex=RECORDS)
if "uploads" in OPTIONS:
    MOCK.openalex[FIRST] = {**openalex_work(FIRST, "Zephyr Accounts"), "id": RECORDS[FIRST]["id"]}
if "unavailable" in OPTIONS:
    MOCK.answers = {"api.openalex.org": [503, 503, 503]}
STATE = {}


def kill():
    beside = DATA.parent / ".point.json"
    beside.write_text(json.dumps({**STATE, "requests": [[host, path] for host, path, _ in MOCK.requests],
                                  "sockets": SOCKETS}))
    beside.rename(DATA.parent / "point.json")
    os.kill(os.getpid(), signal.SIGKILL)
    while True:  # the signal is delivered asynchronously: no statement after it runs
        time.sleep(1)


async def main():
    lookup.SPACING, lookup.RETRIES = {source: 0.0 for source in lookup.SPACING}, (0.01, 0.02)
    materials.WAIT_SECONDS = 0.01
    counted = {"apply": 0, "write": 0}
    real_apply, real_write, real_resolve = materials._apply, materials._write_if_running, lookup.resolve

    def apply(conn, *args, **kwargs):
        real_apply(conn, *args, **kwargs)
        counted["apply"] += 1
        if NAME == "in_apply" and counted["apply"] == NUMBER:
            kill()  # on the writer's thread, its transaction open

    async def write(*args):
        written = await real_write(*args)
        counted["write"] += 1
        if NAME == "after_commit" and counted["write"] == NUMBER:
            kill()
        return written

    gate = asyncio.Event()  # a launch again: its kick starts the run before this has read the run's ids

    async def resolve(*args):
        await gate.wait()
        return await real_resolve(*args)
    materials._apply, materials._write_if_running, lookup.resolve = apply, write, resolve
    async with started(DATA, MockProvider(scholarly=MOCK), setup="again" not in OPTIONS) as client:
        harness = client.state["harness"]
        if NAME == "before_final":
            real_final = harness._finish_local

            def final(conn, active, *args, **kwargs):
                [(workflow,)] = conn.execute("SELECT workflow FROM runs WHERE id = ?", (active.run_id,)).fetchall()
                if workflow == "lookup":
                    kill()
                return real_final(conn, active, *args, **kwargs)
            harness._finish_local = final
        if "again" in OPTIONS:
            [(run_id, project, ids)] = await rows(client, "SELECT id, project_id, json_extract(inputs, '$.material_ids')"
                                                          " FROM runs WHERE workflow = 'lookup'")
            STATE.update(run_id=run_id, project=project, papers=json.loads(ids))
        elif "uploads" in OPTIONS:
            project = await project_of(client)
            result = await added(client, project, *uploads(FIRST, HELD))
            STATE.update(run_id=result["lookup_run_id"], project=project, papers=[m["id"] for m in result["materials"]])
        else:
            project = await project_of(client)
            result = await imported(client, project, papers(FIRST, UNKNOWN, HELD, LAST))
            STATE.update(run_id=result["lookup_run_id"], project=project, papers=result["imported"])
        gate.set()
        await asyncio.sleep(30)  # the point comes long before: else this child fails
    raise SystemExit("the point never came")


with allow_command(*reading.command()):  # the reference file's parser and the readings, as tests/conftest.py allows
    asyncio.run(main())
