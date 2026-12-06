"""A launch of the app that kills itself by SIGKILL at a named point of one kind's run (M3 G1d,
tests/test_lifecycle_kill.py):

    lifecycle_child.py PATH KIND POINT

It drives the run through its kind's driver (tests/lifecycle_drivers.py) on the folders under PATH, with the test
doubles only, behind the tests' network block, to POINT (the kill points of tests/lifecycle_contract.py):
- hold: the driver's hold point;
- committed: the driver's `committed` hold, a kind that commits as it goes held once its first commit is in;
- recorded: a run that calls a model, its held reply let go, at its terminal write (the answer's commit,
  Harness._finish_background): its steps recorded, its final record not;
- stopped: once a Stop on the held run has been answered, its final writes failing as when the process ends inside
  them (test_lifecycle_contract.ends_with_the_process), so its own end has not committed; it reports the run's
  attempts, its last event, its reservations and the last audit row then;
- never: the hold point, where it says so and stays until it is killed (the timeout's proof).
There it writes PATH/point.json (written beside it and renamed, so it is read whole) with the run's id, what it had
committed at the hold point, its step's reservation (its id, and its row whole), the driver's state the parent's launch
needs, the papers that had a source key (a lookup's resolved record, or a Zotero item's key from its import) with their
details and times, the last audit row, the index's rows (a kind a launch replaces with a fresh run), the question it
was held at (a driver of a question), the pids of the reading children that held (a driver of readings), the name and
inode of each file in an archive's folder, and every Internet socket made, connection, sending or name lookup in the
child's own Python process
(an audit hook added before the block's own, so a refused one is listed too; the event loop's own UNIX sockets are not
counted; of the processes it starts, a reading's child has a guard of its own, and the stand-in helper is a script that
opens no socket); then it sends itself SIGKILL, so nothing of the app's shutdown runs, no finally, atexit or context
manager's exit. Any other end is a failure, its stderr the parent's to report.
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
import conftest  # noqa: E402,F401  the tests' network block (and pyzipper's word size), as every test runs behind it
import lifecycle_drivers  # noqa: E402
from backend import asks, reading  # noqa: E402
from lifecycle_contract import CONTRACT  # noqa: E402
from network_guard import allow_command  # noqa: E402
from test_lifecycle_contract import ends_with_the_process, held_run, rows  # noqa: E402
from test_search import index_rows  # noqa: E402

PATH, NAME, POINT = Path(sys.argv[1]), sys.argv[2], sys.argv[3]


def say(marker):
    beside = PATH / ".point.json"
    beside.write_text(json.dumps({**marker, "sockets": SOCKETS}))
    beside.rename(PATH / "point.json")


def kill(marker):
    say(marker)
    os.kill(os.getpid(), signal.SIGKILL)
    while True:  # the signal is delivered asynchronously: no statement after it runs
        time.sleep(1)


def kept(driver):
    """What the parent's driver takes of this one: its attributes JSON keeps (the ids of what it set up), its keyring's
    keys, and the paths of its stand-in helper's bundle (test_local_helper.Fake), whose build the index records."""
    found = {}
    for name, value in vars(driver).items():
        try:
            found[name] = json.loads(json.dumps(value))
        except (TypeError, ValueError):
            pass
    return {"attributes": found, "keys": [[*name, key] for name, key in driver.keyring.keys.items()],
            "fake": {name: str(path) for name, path in vars(driver.fake).items()} if hasattr(driver, "fake") else None}


async def main():
    driver = getattr(lifecycle_drivers, CONTRACT[NAME].driver)()
    driver.hold = "committed" if POINT == "committed" else None
    async with driver.app(PATH) as client:
        harness = client.state["harness"]
        await driver.setup(client)
        run_id, held = await held_run(driver, client)
        papers = await rows(client, "SELECT id, title, source_key, csl, retraction, resolved_at, updated_at,"
                                    " retraction_checked_at FROM materials WHERE source_key IS NOT NULL ORDER BY id")
        [(audit,)] = await rows(client, "SELECT coalesce(max(seq), 0) FROM audit_log")
        reserved = await asyncio.to_thread(client.state["db"].read, lambda conn: [
            dict(zip([column[0] for column in cursor.description], row))
            for cursor in [conn.execute("SELECT * FROM budget_reservations WHERE id = ?", (held,))] for row in cursor])
        marker = {"run_id": run_id, "held": held, "committed": await driver.effect(client, run_id),
                  "driver": kept(driver), "papers": papers, "audit": audit, "reserved": reserved[0] if held else None,
                  "readers": sorted(driver.reads.held()) if hasattr(driver, "reads") else [],
                  "files": sorted([path.name, path.stat().st_ino] for path in driver.destination.iterdir())
                  if hasattr(driver, "destination") else []}
        if CONTRACT[NAME].restart == "fresh":
            marker["rows"] = await index_rows(client, driver.project)
        if isinstance(driver, lifecycle_drivers.Asked):
            [ask, _] = await asyncio.to_thread(client.state["db"].read, lambda conn: asks.asked(conn, run_id))
            marker["ask"] = ask["ask_id"]
        if POINT in ("hold", "committed"):
            kill(marker)
        elif POINT == "recorded":
            for path in ("_commit_answer", "_finish_background"):
                def killing(conn, run, *args, _real=getattr(harness, path), **kwargs):
                    if (run if isinstance(run, str) else run.run_id) == run_id:
                        kill(marker)
                    return _real(conn, run, *args, **kwargs)
                setattr(harness, path, killing)
            driver.release()
        elif POINT == "stopped":
            ends_with_the_process(harness, run_id)
            answer = await client.post(f"/api/runs/{run_id}/cancel")
            assert answer.status_code == 200, answer.text  # answered without an error
            [(attempts, seq, audit)] = await rows(
                client, "SELECT attempts, (SELECT coalesce(max(seq), -1) FROM run_events WHERE run_id = runs.id),"
                        " (SELECT coalesce(max(seq), 0) FROM audit_log) FROM runs WHERE id = ?", run_id)
            spent = [reservation for (reservation,) in await rows(
                client, "SELECT id FROM budget_reservations WHERE run_id = ?", run_id)]
            kill({**marker, "answer": answer.json(),
                  "at_kill": {"attempts": attempts, "seq": seq, "audit": audit, "reservations": spent}})
        else:
            assert POINT == "never", POINT
            say(marker)
        await asyncio.Event().wait()  # until the kill, on the writer's thread for recorded


with allow_command(*reading.command()):  # a paper read for real (Cited, Helped), as tests/conftest.py allows it
    asyncio.run(main())
