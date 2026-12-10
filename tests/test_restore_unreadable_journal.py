"""A restore over a journal that cannot be read, which fails after its own journal is written.

A first restore is killed once the backup's database and settings files are in place and before the live projects
folder goes aside (the "forward" kill point of test_restore_kill.py), so the folder holds half of it. Its journal then
cannot be read, or is not a whole journal, so the launch is limited and offers a restore. A second restore fails after
its own journal is written and answers that nothing was changed. The test launches the app again and checks that this
is so: the launch is as limited as the one before the second restore and serves nothing of the half-applied folder,
the folder and the journal are as they were, nothing set aside before the first restore and no automatic backup is
gone, and a restore is still the way out.
"""

import asyncio
import hashlib

import pytest

import backend.backups as backups_module
from backend.db import DB_NAME
from scholia_app import started
from test_restore_kill import prepare, run_child

pytestmark = pytest.mark.asyncio

UNREADABLE = {  # the first restore's journal as it is found, from its bytes as written
    "truncated": lambda journal: journal[:len(journal) // 2],
    "zeroed": lambda journal: b"\0" * len(journal),
    "not an object": lambda journal: b"[]",
    "an empty object": lambda journal: b"{}",
    "done and nothing else": lambda journal: b'{"direction": "done"}',
}


async def launched(client, data, names):
    """What a launch serves: its limited reason, or "normal"; the projects it serves, or why it refuses them; and
    beside them, the project folders in the data folder, by the name of the project each one is for."""
    health = (await client.get("/api/health")).json()
    projects = (await client.get("/api/projects")).json()
    return {"limited": health.get("database_damaged", "normal"),
            "projects served": sorted(p["name"] for p in projects["projects"]) if "projects" in projects
            else projects["code"],
            "project folders": sorted(names.get(p.name, p.name) for p in (data / "projects").iterdir())}


def folder(data):
    """The rest of what the first restore put in place (the database's SHA-256, the instructions), the journal's bytes
    (None when there is none) and the automatic backups."""
    journal = data / "backups" / backups_module.JOURNAL
    return {"database": hashlib.sha256((data / DB_NAME).read_bytes()).hexdigest(),
            "instructions": (data / "AGENTS.md").read_text(),
            "journal": journal.read_bytes() if journal.exists() else None,
            "automatic backups": sorted(p.name for p in (data / "backups" / "daily").iterdir())}


def set_aside(data):
    """Every file under staging, by path: what a restore set aside or staged and has not finished with."""
    staging = data / "backups" / backups_module.STAGING
    return {p.relative_to(staging).as_posix() for p in staging.rglob("*") if p.is_file()} if staging.exists() else set()


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "the second restore reads a journal it cannot read, or one that is not whole, as none, and its put back ends its "
    "own journal: the next launch runs normally on the first restore's database beside the project folders from "
    "before it"))
@pytest.mark.parametrize("form", list(UNREADABLE))
async def test_a_restore_that_fails_over_an_unreadable_journal_never_leaves_a_half_applied_restore_running(
        tmp_path, monkeypatch, form):
    data = tmp_path / "data"
    backup, kept, later = await prepare(data)
    names = {kept: "Kept", later: "Later"}
    await asyncio.to_thread(run_child, data, "forward", backup)
    journal = data / "backups" / backups_module.JOURNAL
    journal.write_bytes(UNREADABLE[form](journal.read_bytes()))
    real_open = backups_module.Database

    def cannot_open(*args, **kwargs):  # the second restore's journal is written and its swap done
        raise RuntimeError("the restored database cannot be opened")

    async with started(data, setup=False) as client:
        before, files = await launched(client, data, names), folder(data)
        earlier = set_aside(data)  # the first restore's: the files as they were before it, and what it staged
        monkeypatch.setattr(backups_module, "Database", cannot_open)
        second = await client.post("/api/backups/restore", json={"generation": backup})
        monkeypatch.setattr(backups_module, "Database", real_open)
    assert before["limited"] != "normal" and before["projects served"] == "restore_interrupted"
    assert before["project folders"] == ["Kept", "Later"]  # the backup's database beside the folders from before it
    assert (second.status_code, second.json()["code"]) == (500, "restore_failed")  # "nothing was changed"

    async with started(data, setup=False) as client:
        assert await launched(client, data, names) == before  # as limited as before: nothing of the half is served
    assert folder(data) == files  # as they were: the database never opened, the journal not ended or rewritten
    assert earlier <= set_aside(data)  # nothing set aside before the first restore is gone

    async with started(data, setup=False) as client:  # a restore is still the way out
        third = await client.post("/api/backups/restore", json={"generation": backup})
        assert third.status_code == 200, third.text
        assert third.json()["damaged_copy"]  # the half-applied folder is kept aside, never deleted
        assert await launched(client, data, names) == {
            "limited": "normal", "projects served": ["General", "Kept"], "project folders": ["Kept"]}
