"""A full backup or project export killed while its archive is written, then a launch (backend/backups.py _write_zip).

A child process runs the app on a data folder, starts an archive to a chosen folder and kills itself with SIGKILL at a
point inside the archive's write: with every entry but the last written, or once the archive has its name and before its
temporary name is removed. The kill comes from the archive's own call, so it lands there and nowhere else. The test then
starts the app on the same data folder and checks what a researcher finds: the run interrupted, no archive under a name
it never finished, and nothing else of the app's in the folder.
"""

import asyncio
import json
import signal
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from network_guard import allow_subprocess
from scholia_app import run_finished, started

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parents[1]

CHILD = r"""
import asyncio, os, signal, sys, time
import httpx
from backend import backups
from backend.app import create_app
from backend.db import new_id

data, destination, scenario = sys.argv[1:4]
ORIGIN = "http://127.0.0.1:8765"
PAPER = "".join(f"Participant {i} described the night shift on ward {i % 13}.\n" for i in range(4000)).encode()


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


write_zip, publish = backups._write_zip, backups._publish


def writing(*args, progress=None, **kwargs):
    def progressed(done, total):
        if scenario.endswith("writing") and done == total - 1:  # every entry but the last is written
            crash()
        progress(done, total)
    return write_zip(*args, progress=progressed, **kwargs)


def published(tmp, final):  # named, its temporary name not yet removed
    publish(tmp, final)
    crash()


backups._write_zip = writing
if scenario.endswith("published"):
    backups._publish = published

app = create_app(data, origin=ORIGIN, keyring_backend=Keyring(),
                 transport=httpx.MockTransport(lambda request: httpx.Response(404)))  # it calls no model


async def main():
    inner = app.app
    async with inner.router.lifespan_context(inner):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                     headers={"X-Scholia-Client": "local"}) as client:
            project = (await client.post("/api/projects", json={"name": "Night shift interviews"})).json()["id"]
            await client.post("/api/conversations", json={"project_id": project, "title": "Participant 7's account"})
            state = inner.state.scholia
            sha256 = await asyncio.to_thread(state["content"].put, PAPER, "text/markdown")  # a paper, stored unread

            def paper(conn):
                material = new_id()
                conn.execute("INSERT INTO materials (id, project_id, title, source) VALUES (?, ?, 'Ward notes', 'upload')",
                             (material, project))
                conn.execute("INSERT INTO material_versions (id, material_id, seq, file_sha256, is_current)"
                             " VALUES (?, ?, 0, ?, 1)", (new_id(), material, sha256))

            await asyncio.to_thread(state["db"].write, paper)
            if scenario.startswith("export"):  # without a passphrase
                started = await client.post(f"/api/projects/{project}/export", json={"destination": destination})
            else:
                started = await client.post("/api/backups/full", json={"destination": destination,
                                                                       "passphrase": "a test passphrase"})
            assert started.status_code == 202, started.text
            await asyncio.sleep(10)  # the archive reaches its kill point meanwhile


asyncio.run(main())
sys.exit(3)  # not killed: the kill point was never reached
"""

# export_writing: an export without a passphrase, killed with every entry but the last written; backup_writing: the
# same for a full backup with a passphrase; export_published: an export killed once named, its temporary name still there.
SCENARIOS = ["export_writing", "backup_writing", "export_published"]


@pytest.fixture(scope="module")
def killed(tmp_path_factory):
    """kill(scenario): its data folder and chosen folder once its child was killed there, killed once a module."""
    done = {}

    def kill(scenario):
        if scenario not in done:
            root = tmp_path_factory.mktemp(scenario)
            data, destination = root / "data", root / "chosen"
            destination.mkdir()
            with allow_subprocess(sys.executable):  # the child opens no socket: it calls no model
                child = subprocess.run([sys.executable, "-c", CHILD, str(data), str(destination), scenario],
                                       cwd=ROOT, capture_output=True, timeout=60)
            assert child.returncode == -signal.SIGKILL, child.stderr.decode()[-3000:]
            done[scenario] = data, destination
        return done[scenario]

    return kill


async def launched(data):
    """Start the app on data again, wait for the archive's run to end, and return its row and the file names its audit
    recorded."""
    async with started(data, setup=False) as client:
        def read(conn):
            runs = conn.execute("SELECT id FROM runs WHERE workflow IN ('full_backup', 'project_export')").fetchall()
            files = conn.execute("SELECT data FROM audit_log WHERE event IN ('full_backup', 'project_export')"
                                 " ORDER BY seq").fetchall()
            return runs, [Path(json.loads(data)["file"]) for (data,) in files]

        [(run_id,)], files = await asyncio.to_thread(client.state["db"].read, read)
        return await run_finished(client, run_id), files


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_a_killed_archive_reads_interrupted_and_no_unfinished_file_has_its_name(killed, scenario):
    data, destination = killed(scenario)
    run, [final] = await launched(data)
    assert final.parent == destination and run["status"] == "interrupted"
    if scenario.endswith("writing"):
        assert not final.exists()  # never named
    else:  # named only once complete: a whole archive
        with zipfile.ZipFile(final) as archive:
            assert archive.testzip() is None and "project.json" in archive.namelist()


@pytest.mark.xfail(strict=True, reason="no launch removes the temporary file a killed archive left in the folder")
@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_a_killed_archive_leaves_nothing_else_of_the_apps_in_the_folder(killed, scenario):
    data, destination = killed(scenario)
    _, [final] = await launched(data)
    kept = [final.name] if scenario.endswith("published") else []
    left = {path.name: path.stat().st_size for path in destination.iterdir() if path.name not in kept}
    assert left == {}, f"left in the chosen folder after the launch (name: bytes): {left}"
