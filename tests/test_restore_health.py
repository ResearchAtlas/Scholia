"""Design review AC (PR 63, batch G): what the engine says, and serves, in each state a restore passes through. Each
step waits for the event it names (a held worker thread, a lock taken); nothing sleeps for a length of time."""

import asyncio

import pytest

import backend.backups as backups_module
from scholia_app import started
from test_backups import hold

pytestmark = pytest.mark.asyncio


async def names(client):
    answer = await client.get("/api/projects")
    return answer.status_code, {p["name"] for p in answer.json().get("projects", [])}


async def a_backup_then_a_project(client):
    backup = (await client.post("/api/backups")).json()["id"]
    await client.post("/api/projects", json={"name": "Made after the backup"})
    return backup


# r6-1's finding 2, its mechanism: while the backup is staged every read is answered, by the database from before.
# Guard for every option that keeps "checked and copied while the app runs on" (backups.py:768): green at the head.
async def test_while_a_restore_stages_its_backup_the_app_serves_the_database_from_before(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = await a_backup_then_a_project(client)
        staging, release = hold(monkeypatch, backups_module, "_stage")
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        await asyncio.to_thread(staging.wait, 10)
        assert (await client.get("/api/health")).status_code == 200
        assert (await client.get("/api/setup")).status_code == 200
        assert (await client.get("/api/settings")).status_code == 200
        assert await names(client) == (200, {"General", "Made after the backup"})
        release.set()
        assert (await restore).status_code == 200
        assert await names(client) == (200, {"General"})


# Rule E: health says a restore is under way while its backup is staged, and no longer once it has ended.
async def test_health_says_a_restore_is_under_way_while_its_backup_is_staged(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = await a_backup_then_a_project(client)
        assert "restoring" not in (await client.get("/api/health")).json()
        staging, release = hold(monkeypatch, backups_module, "_stage")
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        await asyncio.to_thread(staging.wait, 10)
        assert (await client.get("/api/health")).json().get("restoring") is True
        release.set()
        assert (await restore).status_code == 200
        assert "restoring" not in (await client.get("/api/health")).json()


# From its first await: the journal is read in a worker thread, under the restore lock, which is taken with nothing
# awaited before it (backups.py _asked), so no reading is ever carried across another restore.
async def test_health_says_a_restore_is_under_way_while_it_reads_the_journal_under_its_lock(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = await a_backup_then_a_project(client)
        checking, release = hold(monkeypatch, backups_module, "_replay_pending")
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        try:
            assert await asyncio.to_thread(checking.wait, 10)
            assert client.state["restore_lock"].locked()
            assert (await client.get("/api/health")).json().get("restoring") is True
            assert await names(client) == (200, {"General", "Made after the backup"})
        finally:  # whatever fails in here: the held read is let go, and its request ends before the app closes
            release.set()
            answer = await restore
        assert answer.status_code == 200
        assert "restoring" not in (await client.get("/api/health")).json()


# While it waits for a backup or an export that is being written (backups_lock): as long as that takes.
async def test_health_says_a_restore_is_under_way_while_it_waits_for_a_backup_being_written(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = await a_backup_then_a_project(client)
        lock, waiting = client.state["backups_lock"], asyncio.Event()
        acquire = lock.acquire

        async def announced():  # the restore asks for the lock while a backup holds it: the state this test means
            if lock.locked():
                waiting.set()
            return await acquire()
        monkeypatch.setattr(lock, "acquire", announced)
        async with lock:  # a full backup or an export holds it while it writes (backups.py:574)
            restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
            try:
                await asyncio.wait_for(waiting.wait(), 10)  # waits for that event, never for a length of time
                assert client.state["restore_lock"].locked() and not restore.done()
                assert not client.state.get("restoring")  # the gate refuses nothing yet
                assert await names(client) == (200, {"General", "Made after the backup"})
                assert (await client.get("/api/health")).json().get("restoring") is True
            except BaseException:  # whatever fails in here: the request goes (its restore ends once the lock is free)
                restore.cancel()
                raise
        assert (await restore).status_code == 200
        assert "restoring" not in (await client.get("/api/health")).json()


# During the swap, as before it: and a second restore asked meanwhile, refused, does not end what health says.
async def test_health_says_a_restore_is_under_way_during_the_swap_whatever_a_second_request_is_told(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = await a_backup_then_a_project(client)
        swapping, release = hold(monkeypatch, backups_module, "_put_in_place")
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        await asyncio.to_thread(swapping.wait, 10)
        second = await client.post("/api/backups/restore", json={"generation": backup})
        assert (second.status_code, second.json()["code"]) == (409, "restoring")
        assert (await client.get("/api/health")).json().get("restoring") is True
        assert (await names(client))[0] == 503
        release.set()
        assert (await restore).status_code == 200
        assert "restoring" not in (await client.get("/api/health")).json()



# The request goes away while the backup is staged: the restore it began goes on, and health says so until it has
# ended (the fifth Fable recheck, finding 1: nothing pinned the count against a cancelled request, or _to_end).
async def test_health_says_a_restore_is_under_way_after_its_request_is_cancelled(tmp_path, monkeypatch):
    async with started(tmp_path / "data") as client:
        backup = await a_backup_then_a_project(client)
        staging, release = hold(monkeypatch, backups_module, "_stage")
        restore = asyncio.create_task(client.post("/api/backups/restore", json={"generation": backup}))
        try:
            assert await asyncio.to_thread(staging.wait, 10)
            restore.cancel()  # the request's task wakes with it next: its wakeup is queued now (recheck r8, pass 2)
            delivered = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(delivered.set_result, None)  # queued after it, so run after it
            await delivered  # the request's task has had the cancellation, and staging is still held
            assert not restore.done() and client.state["restore_lock"].locked()
            assert (await client.get("/api/health")).json().get("restoring") is True
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await restore
        assert "restoring" not in (await client.get("/api/health")).json()
        assert await names(client) == (200, {"General"})

# A restore the engine refused has ended too.
async def test_health_no_longer_says_so_after_a_refused_restore(tmp_path):
    async with started(tmp_path / "data") as client:
        refused = await client.post("/api/backups/restore", json={"generation": "daily/20200101T000000000000Z"})
        assert refused.status_code == 404
        assert "restoring" not in (await client.get("/api/health")).json()
        assert (await names(client))[0] == 200
