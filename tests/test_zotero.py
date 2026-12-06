"""Zotero's library, read only (slice-1 spec F3c, S11, sections 4, 5 and 10; S1-15): the status and
browse endpoints, the import run, re-imports, duplicates and lookups, with a test-owned Zotero stand-in
(tests/scholia_app.py MockZotero) holding made-up items and synthetic PDFs, behind the gate's mock
transport. Lifecycle cases first: cancellation and retries, deletion while the import runs, a change of
level or lock, and a commit followed by a failure or a crash."""

import asyncio
import hashlib
import json
import re

import pytest

import backend.lookup as lookup
import backend.materials as materials_module
import backend.zotero as zotero
from backend.outbound_gate import _ZOTERO_CALLS
import synthetic_materials as synthetic
from scholia_app import MockProvider, MockScholarly, MockZotero, background_idle, openalex_work, run_finished, started
from test_materials import listing, project_of, rows, settled
from test_reference_import import answer, asks_of, first_project, imported as imported_references, merge_asks, ris

pytestmark = pytest.mark.asyncio

DOI = "10.5555/scholia.zotero.001"
KEYS = ["AAAA2222", "BBBB3333", "CCCC4444"]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(zotero, "RETRIES", (0.01, 0.02))
    monkeypatch.setattr(lookup, "SPACING", {source: 0.0 for source in lookup.SPACING})
    monkeypatch.setattr(lookup, "RETRIES", (0.01, 0.02))
    monkeypatch.setattr(materials_module, "WAIT_SECONDS", 0.01)


def pdf_file(tmp_path, name, title, doi=DOI):
    path = tmp_path / "Zotero 文件 storage" / name  # its URL escapes the space and the letters, as Zotero's does
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(synthetic.paper_pdf(title, doi=doi))
    return path


def library(tmp_path, *, pdfs=True, **options):
    """A Zotero with three made-up items: two with a PDF (one with a DOI in its record), one without."""
    mock = MockZotero(**options)
    mock.item(KEYS[0], "Synthetic Wages in Small Towns", doi=DOI,
              pdf=pdf_file(tmp_path, "one.pdf", "Synthetic Wages in Small Towns") if pdfs else None)
    mock.item(KEYS[1], "合成数据中的最低工资", pdf=pdf_file(tmp_path, "two.pdf", "合成数据中的最低工资", doi=None) if pdfs else None)
    mock.item(KEYS[2], "A Record Without a File")
    return mock


def provider(mock, **records):
    return MockProvider(zotero=mock, scholarly=MockScholarly(**records))


async def start(client, project, keys=KEYS, library_id="users/0", server_id=None):
    response = await client.post(f"/api/projects/{project}/materials/import-zotero",
                                 json={"library": library_id, "items": keys, "server_id": server_id})
    assert response.status_code == 201, response.text
    return response.json()["run_id"]


async def imported(client, project, keys=KEYS, **options):
    """An import run to its end: its row in the background-run list."""
    return await run_finished(client, await start(client, project, keys, **options))


async def papers(client, project):
    return {m["source_key"]: m for m in await settled(client, project) if m["source"] == "zotero"}


async def lookup_steps(client):
    """Each lookup step's event, with the identifier its run's inputs keep for its paper (no event names one)."""
    return [{**json.loads(d), "identifier": json.loads(i).get("identifiers", {}).get(json.loads(d)["material_id"])}
            for d, i in await rows(client, "SELECT e.data, r.inputs FROM run_events e JOIN runs r ON r.id = e.run_id"
                                           " WHERE r.workflow = 'lookup' AND e.type = 'step_finished' ORDER BY e.rowid")]


def allowlisted(mock):
    """Every request Zotero got was a GET of an allowlisted call."""
    return all(method == "GET" and _ZOTERO_CALLS.fullmatch(path.encode()) for method, path, _ in mock.requests)


# Lifecycle: cancellation and retries


async def test_cancel_keeps_the_items_committed_and_sends_nothing_after(tmp_path):
    mock = library(tmp_path)
    mock.hold, mock.held = asyncio.Event(), f"items/{KEYS[1]}?"
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        run = await start(client, project)
        await asyncio.wait_for(mock.started.wait(), 10)
        sent = len(mock.requests)
        cancelling = asyncio.create_task(client.post(f"/api/runs/{run}/cancel"))
        await asyncio.sleep(0.05)
        mock.hold.set()
        assert (await cancelling).status_code == 200
        row = await run_finished(client, run)
        assert (row["status"], row["cancel_reason"]) == ("cancelled", "researcher")
        assert len(mock.requests) == sent  # nothing after the cancel
        assert list(await papers(client, project)) == [f"users/0/items/{KEYS[0]}"]
        assert await rows(client, "SELECT count(*) FROM budget_reservations") == [(0,)]
        assert row["cost_usd"] == 0


async def test_an_unanswered_request_is_tried_twice_more_then_the_run_fails_keeping_what_committed(tmp_path):
    mock = library(tmp_path, pdfs=False)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        mock.answers = [503, 503]  # the first item's first read, twice: then answered
        row = await imported(client, project, KEYS[:1])
        assert row["status"] == "succeeded" and len(await papers(client, project)) == 1
        mock.answers = [503, 503, 503]  # the next item's, three times: given up
        row = await imported(client, project, KEYS[1:2])
        assert (row["status"], row["result"]["reason"]) == ("failed", "zotero_unavailable")
        assert len(await papers(client, project)) == 1
        mock.answers = [404]  # an item gone since it was browsed: reported, the others imported
        row = await imported(client, project, KEYS[1:])
        assert row["status"] == "succeeded" and (row["result"]["not_found"], row["result"]["imported"]) == (1, 1)


@pytest.mark.parametrize("state, reason", [("not_running", "zotero_not_running"), ("api_off", "zotero_api_off")])
async def test_zotero_closed_or_its_api_off_fails_the_import_with_nothing_written(tmp_path, state, reason):
    async with started(tmp_path / "data", provider(library(tmp_path, state=state))) as client:
        project = await project_of(client)
        row = await imported(client, project)
        assert (row["status"], row["result"]["reason"]) == ("failed", reason)
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]


async def test_another_zotero_than_the_one_browsed_stops_the_import(tmp_path):
    mock = library(tmp_path, server_id="server-b")
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        row = await imported(client, project, server_id="server-a")
        assert (row["status"], row["result"]["reason"]) == ("failed", "zotero_changed")
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]
        row = await imported(client, project, server_id="server-b")
        assert row["status"] == "succeeded"
        assert {headers.get("zotero-server-id") for _, _, headers in mock.requests} == {"server-a", "server-b"}


# Lifecycle: deletion while the import runs


async def test_deleting_the_project_mid_import_stops_it_and_nothing_is_written_after(tmp_path):
    mock = library(tmp_path)
    mock.hold, mock.held = asyncio.Event(), f"items/{KEYS[1]}?"
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        run = await start(client, project)
        await asyncio.wait_for(mock.started.wait(), 10)
        assert (await client.delete(f"/api/projects/{project}")).status_code == 200
        sent = len(mock.requests)
        mock.hold.set()
        await background_idle(client, 15)
        assert len(mock.requests) == sent  # the held answer is the last: nothing more is asked
        assert await rows(client, "SELECT count(*) FROM materials WHERE project_id = ?", project) == [(0,)]
        assert await rows(client, "SELECT count(*) FROM index_queue WHERE project_id = ?", project) == [(0,)]
        assert await rows(client, "SELECT status FROM runs WHERE id = ?", run) in ([], [("cancelled",)])


async def test_deleting_a_paper_the_import_updates_revokes_it_and_it_is_not_made_again(tmp_path):
    mock = library(tmp_path, pdfs=False)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[:1])
        [paper] = (await papers(client, project)).values()
        mock.hold, mock.held = asyncio.Event(), f"items/{KEYS[0]}/children"
        run = await start(client, project, KEYS[:1])
        await asyncio.wait_for(mock.started.wait(), 10)
        assert (await client.delete(f"/api/materials/{paper['id']}")).status_code == 200
        mock.hold.set()
        row = await run_finished(client, run)
        assert (row["status"], row["cancel_reason"]) == ("cancelled", "revoked")
        assert await papers(client, project) == {}


# Lifecycle: a change of level or lock between the start and a dispatch


async def test_tightening_and_locking_mid_import_lets_it_finish_with_no_lookup(tmp_path):
    mock = library(tmp_path)
    mock.hold, mock.held = asyncio.Event(), f"items/{KEYS[1]}?"
    async with started(tmp_path / "data", provider(mock, openalex={DOI: openalex_work(DOI, "Resolved")})) as client:
        project = await project_of(client)
        run = await start(client, project, KEYS[1:])
        await asyncio.wait_for(mock.started.wait(), 10)
        assert (await client.post(f"/api/projects/{project}/sensitivity", json={"level": "private"})).status_code == 200
        assert (await client.post(f"/api/projects/{project}/review-lock", json={"locked": True})).status_code == 200
        mock.hold.set()
        row = await run_finished(client, run)
        assert row["status"] == "succeeded" and row["result"]["imported"] == 2
        levels = [json.loads(data) for (data,) in await rows(
            client, "SELECT data FROM audit_log WHERE event = 'outbound' AND project_id = ? ORDER BY seq", project)]
        assert {(r["kind"], r["decision"]) for r in levels} == {("zotero_local_api", "allow")}
        assert levels[-1]["sensitivity"] == "local_only"
        await background_idle(client, 30)
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'lookup'") == [(0,)]
        assert client.provider.scholarly.requests == []


# Lifecycle: a commit followed by a failure, a crash or a restart


async def test_an_item_whose_transaction_fails_writes_nothing_and_ends_the_run(tmp_path, monkeypatch):
    mock = library(tmp_path)
    real = zotero._new
    calls = []

    def failing(conn, *args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("the second item's write fails")
        return real(conn, *args, **kwargs)

    monkeypatch.setattr(zotero, "_new", failing)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        row = await imported(client, project)
        assert (row["status"], row["result"]["reason"]) == ("failed", "internal")
        assert list(await papers(client, project)) == [f"users/0/items/{KEYS[0]}"]
        assert await rows(client, "SELECT count(*) FROM material_versions") == [(1,)]


async def test_a_restart_goes_on_from_the_next_item(tmp_path):
    mock = library(tmp_path)
    mock.hold, mock.held = asyncio.Event(), f"items/{KEYS[1]}?"
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        run = await start(client, project)
        await asyncio.wait_for(mock.started.wait(), 10)
    again = library(tmp_path)
    async with started(tmp_path / "data", provider(again), setup=False) as client:
        row = await run_finished(client, run, 30)
        assert row["status"] == "succeeded"
        assert sorted(await papers(client, project)) == [f"users/0/items/{k}" for k in KEYS]
        assert not any(KEYS[0] in path for path in again.paths)  # done before: not asked again
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'extract'") == [(2,)]


async def test_deleting_a_paper_an_import_made_stops_it_and_a_restart_never_makes_it_again(tmp_path):
    mock = library(tmp_path)
    mock.hold, mock.held = asyncio.Event(), f"items/{KEYS[1]}?"
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        run = await start(client, project)
        await asyncio.wait_for(mock.started.wait(), 10)
        [(first,)] = await rows(client, "SELECT id FROM materials WHERE source_key = ?", f"users/0/items/{KEYS[0]}")
        assert (await client.delete(f"/api/materials/{first}")).status_code == 200
        mock.hold.set()
        row = await run_finished(client, run)
        assert (row["status"], row["cancel_reason"]) == ("cancelled", "revoked")
    async with started(tmp_path / "data", provider(library(tmp_path)), setup=False) as client:
        await background_idle(client, 30)
        assert await papers(client, project) == {}


async def test_a_deleted_zotero_paper_leaves_its_item_key_and_doi_in_no_run_and_no_backup(tmp_path):
    from test_identifier_lookup import kept_anywhere
    async with started(tmp_path / "data", provider(library(tmp_path), openalex={DOI: openalex_work(DOI, "Looked Up")})) as client:
        project = await project_of(client)
        assert (await imported(client, project, KEYS[:2]))["status"] == "succeeded"
        await background_idle(client, 30)
        found = await papers(client, project)
        response = await client.delete(f"/api/materials/{found[f'users/0/items/{KEYS[0]}']['id']}",
                                       params={"remove_all_trace": "true", "purge_backups": "true"})
        assert response.status_code == 200
        await background_idle(client)
        assert kept_anywhere(tmp_path / "data", KEYS[0]) == [] and kept_anywhere(tmp_path / "data", DOI) == []
        [(inputs,)] = await rows(client, "SELECT inputs FROM runs WHERE workflow = 'zotero_import'")
        assert not {"items", "done"} & set(json.loads(inputs))  # an ended import keeps no item key, of any paper


async def test_an_item_imported_again_once_its_merge_was_stopped_gets_a_merge_that_asks(tmp_path):
    """The recorded Stop (ticket 74): a Zotero item's merge stopped while nothing holds it (the app closed at its
    question, then admits again, its kick still to come) reads running in its record with the researcher's reason
    until its next start ends it. It is no question still waiting: the item imported again gets a merge that asks."""
    async with started(tmp_path / "data", provider(library(tmp_path, pdfs=False))) as client:
        harness = client.state["harness"]
        project = await project_of(client)
        await imported_references(client, project, ris(("Synthetic Wages in Small Towns", f"DO  - {DOI}\n")))
        await imported(client, project, KEYS[:1])
        [ask] = await merge_asks(client, project)
        assert await harness.shutdown() == 0  # its question let go, the run still running for its next start
        harness.registry.closed = False  # admitting again, as a resume does, before its kick
        assert (await client.post(f"/api/runs/{ask['run_id']}/cancel")).json() == {"run_id": ask["run_id"],
                                                                                    "status": "interrupted"}
        await imported(client, project, KEYS[:1])
        [again] = await merge_asks(client, project)
        assert again["run_id"] != ask["run_id"]


@pytest.mark.parametrize("option", ["merge", "already"])
async def test_a_deleted_paper_another_zotero_item_matched_leaves_that_items_key_in_no_run(tmp_path, option):
    """M2 audit, area 1: a Zotero item merged into a reference file's paper, or reported already there by its PDF,
    names no Scholia paper of its own; once that paper is deleted with Remove all trace, its key is kept nowhere."""
    from test_identifier_lookup import kept_anywhere
    import base64
    async with started(tmp_path / "data", provider(library(tmp_path, pdfs=option == "already"))) as client:
        project = await project_of(client)
        if option == "merge":
            await imported_references(client, project, ris(("Synthetic Wages in Small Towns", f"DO  - {DOI}\n")))
            await imported(client, project, KEYS[:1])
            [ask] = await merge_asks(client, project)
            assert (await answer(client, ask, "merge")).status_code == 200
            await run_finished(client, ask["run_id"])
        else:  # the item's PDF is an upload of the project already
            pdf = (tmp_path / "Zotero 文件 storage" / "one.pdf").read_bytes()
            assert (await client.post(f"/api/projects/{project}/materials", json={"files": [
                {"name": "one.pdf", "data": base64.b64encode(pdf).decode()}]})).status_code == 201
            assert (await imported(client, project, KEYS[:1]))["result"]["already"] == 1
        await background_idle(client, 30)
        [paper] = (await listing(client, project))["materials"]
        response = await client.delete(f"/api/materials/{paper['id']}", params={"remove_all_trace": "true",
                                                                                 "purge_backups": "true"})
        assert response.status_code == 200
        await background_idle(client)
        assert kept_anywhere(tmp_path / "data", KEYS[0]) == []


async def test_a_paper_deleted_while_an_import_that_matched_it_runs_takes_that_items_key_at_once(tmp_path):
    """Batch 1 (PR 61 recheck, item 2): an item reported already there (its PDF a paper's current file) names that paper
    only; deleting the paper while the import still runs takes the item's key from the run then, not at its end."""
    import base64
    mock = library(tmp_path)
    mock.hold, mock.held = asyncio.Event(), f"items/{KEYS[1]}?"
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        pdf = (tmp_path / "Zotero 文件 storage" / "one.pdf").read_bytes()
        [upload] = (await client.post(f"/api/projects/{project}/materials", json={"files": [
            {"name": "one.pdf", "data": base64.b64encode(pdf).decode()}]})).json()["materials"]
        run = await start(client, project, KEYS[:2])
        await asyncio.wait_for(mock.started.wait(), 10)  # the first item is done (already there), the second waits
        response = await client.delete(f"/api/materials/{upload['id']}", params={"remove_all_trace": "true"})
        assert response.status_code == 200
        [(inputs, status)] = await rows(client, "SELECT inputs, status FROM runs WHERE id = ?", run)
        assert status == "running" and KEYS[0] not in inputs and upload["id"] not in inputs
        mock.hold.set()
        assert (await run_finished(client, run))["status"] == "succeeded"


async def as_before_0013(data):
    """The data folder as a build before migration 0013 left it: its columns and triggers gone, at version 12."""
    import sqlite3
    conn = sqlite3.connect(data / "scholia.sqlite3")
    try:
        for trigger in ("materials_lookup_filled_valid", "materials_lookup_filled_valid_update"):
            conn.execute(f"DROP TRIGGER {trigger}")
        for column in ("merge_filled", "zotero_file"):
            conn.execute(f"ALTER TABLE materials DROP COLUMN {column}")
        conn.execute("PRAGMA user_version = 12")
        conn.commit()
    finally:
        conn.close()


async def replaced(client, project, paper_id, data, name="mine.pdf"):
    """The researcher's Replace file on a paper (its file as the interface sends it)."""
    import base64
    [(version,)] = await rows(client, "SELECT id FROM material_versions WHERE material_id = ? AND is_current = 1", paper_id)
    response = await client.post(f"/api/projects/{project}/materials", json={
        "files": [{"name": name, "data": base64.b64encode(data).decode()}], "material_id": paper_id, "replaces": version})
    assert response.status_code == 201, response.text


async def current_file(client, project, key=KEYS[1]):
    """(the paper's current file's SHA-256, its zotero_file)."""
    paper = (await papers(client, project))[f"users/0/items/{key}"]
    [found] = await rows(client, "SELECT v.file_sha256, m.zotero_file FROM materials m JOIN material_versions v"
                                 " ON v.material_id = m.id AND v.is_current = 1 WHERE m.id = ?", paper["id"])
    return found


def sha(data):
    return hashlib.sha256(data).hexdigest()


def attach(mock, key, path):
    """Zotero gives an item it gave no PDF a PDF attachment (its record otherwise as it was)."""
    item = mock.items["users/0", key]
    mock.item(key, item["data"]["title"], pdf=path, doi=item["csljson"].get("DOI"))


async def test_an_attachment_changed_before_the_upgrade_and_back_after_it_becomes_current(tmp_path):
    """Batch 1 (PR 61 recheck 1, item 7; design review G's test 3): Zotero's attachment went from A to B under a build
    before migration 0013, every file from an import, so 0013 knows Zotero's last file (B, by count, reading no time);
    back to A after the upgrade, A becomes current, and an import of A again changes nothing."""
    data, mock = tmp_path / "data", library(tmp_path)  # once: library() writes its PDFs anew
    async with started(data, provider(mock)) as client:
        project = await project_of(client)
        a = (tmp_path / "Zotero 文件 storage" / "two.pdf").read_bytes()
        await imported(client, project, KEYS[1:2])
        b = pdf_file(tmp_path, "two.pdf", "The Second File", doi=None).read_bytes()
        assert (await imported(client, project, KEYS[1:2]))["result"]["versions"] == 1
    await as_before_0013(data)
    (tmp_path / "Zotero 文件 storage" / "two.pdf").write_bytes(a)
    async with started(data, provider(mock), setup=False) as client:
        assert await current_file(client, project) == (sha(b), sha(b))
        assert (await imported(client, project, KEYS[1:2]))["result"]["versions"] == 1
        assert await current_file(client, project) == (sha(a), sha(a))
        assert (await imported(client, project, KEYS[1:2]))["result"]["unchanged"] == 1


async def test_a_researchers_replacement_before_the_upgrade_stays_while_zoteros_file_is_as_it_was(tmp_path):
    """Batch 1 guard (design review G's test 4): a paper with a file of the researcher's is marked unknown by 0013; an
    unchanged Zotero PDF, one of its files, leaves the researcher's file, and is recorded."""
    data, mock = tmp_path / "data", library(tmp_path)
    async with started(data, provider(mock)) as client:
        project = await project_of(client)
        a = (tmp_path / "Zotero 文件 storage" / "two.pdf").read_bytes()
        await imported(client, project, KEYS[1:2])
        [paper] = (await papers(client, project)).values()
        mine = synthetic.paper_pdf("The Researcher's Own File", doi=None)
        await replaced(client, project, paper["id"], mine)
    await as_before_0013(data)
    async with started(data, provider(mock), setup=False) as client:
        assert await current_file(client, project) == (sha(mine), "unknown")
        row = await imported(client, project, KEYS[1:2])
        assert (row["result"]["unchanged"], row["result"]["versions"]) == (1, 0)
        assert await current_file(client, project) == (sha(mine), sha(a))


async def test_r1_zoteros_unchanged_file_after_the_upgrade_never_replaces_the_researchers_later_one(tmp_path):
    """Design review G's test 7 and 10 (round 2 R1): Zotero A, the researcher's B, Zotero B (unchanged: B is current), the
    researcher's C; the upgrade; Zotero's B imported twice leaves C, and the unknown mark gives way to B's hash at the
    first; then Zotero's D is followed."""
    data, mock = tmp_path / "data", library(tmp_path)
    storage = tmp_path / "Zotero 文件 storage" / "two.pdf"
    b, c = (synthetic.paper_pdf(title, doi=None) for title in ("The Researcher's B", "The Researcher's C"))
    async with started(data, provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[1:2])
        [paper] = (await papers(client, project)).values()
        await replaced(client, project, paper["id"], b)
        storage.write_bytes(b)
        assert (await imported(client, project, KEYS[1:2]))["result"]["unchanged"] == 1
        await replaced(client, project, paper["id"], c)
    await as_before_0013(data)
    async with started(data, provider(mock), setup=False) as client:
        assert await current_file(client, project) == (sha(c), "unknown")
        for _ in range(2):
            assert (await imported(client, project, KEYS[1:2]))["result"]["unchanged"] == 1
            assert await current_file(client, project) == (sha(c), sha(b))
        d = pdf_file(tmp_path, "two.pdf", "Zotero's D", doi=None).read_bytes()
        assert (await imported(client, project, KEYS[1:2]))["result"]["versions"] == 1
        assert await current_file(client, project) == (sha(d), sha(d))


async def test_r2_a_pdf_zotero_attaches_to_an_item_it_gave_none_is_followed_on_a_new_database(tmp_path):
    """Design review G's test 8 (round 2 R2): an item imported with no PDF, the researcher's A then B, then Zotero
    attaches A: Zotero gave none before, so its A is a change, made current (reported updated, one version); again,
    unchanged."""
    mock = library(tmp_path, pdfs=False)
    a, b = (synthetic.paper_pdf(title, doi=None) for title in ("File A", "File B"))
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[2:3])
        [paper] = (await papers(client, project)).values()
        await replaced(client, project, paper["id"], a)
        await replaced(client, project, paper["id"], b)
        path = tmp_path / "attached.pdf"
        path.write_bytes(a)
        attach(mock, KEYS[2], path)
        row = await imported(client, project, KEYS[2:3])
        assert (row["result"]["updated"], row["result"]["versions"]) == (1, 1)
        assert await current_file(client, project, KEYS[2]) == (sha(a), sha(a))
        assert (await imported(client, project, KEYS[2:3]))["result"]["unchanged"] == 1


@pytest.mark.parametrize("history", ["zotero back to an earlier file", "zotero attaches the researchers earlier file"])
async def test_the_limit_an_upgraded_paper_with_a_researchers_file_takes_an_earlier_file_as_unchanged_once(tmp_path, history):
    """Design review G's test 9, the stated limit (pending Harold): a paper made before 0013 with a file of the
    researcher's is unknown; at its first import after the upgrade, a Zotero PDF that is one of its earlier files and not
    its current one is taken as unchanged, so the paper stays as it is; the PDF is recorded, and each later import is
    exact."""
    data = tmp_path / "data"
    mock = library(tmp_path, pdfs=history == "zotero back to an earlier file")
    m, a, b = (synthetic.paper_pdf(title, doi=None) for title in ("The Researcher's M", "File A", "File B"))
    storage = tmp_path / "Zotero 文件 storage" / "two.pdf"
    key = KEYS[1] if history == "zotero back to an earlier file" else KEYS[2]
    async with started(data, provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, [key])
        [paper] = (await papers(client, project)).values()
        if history == "zotero back to an earlier file":  # Zotero A, the researcher's M, Zotero B
            a = storage.read_bytes()
            await replaced(client, project, paper["id"], m)
            b = pdf_file(tmp_path, "two.pdf", "Zotero's B", doi=None).read_bytes()
            assert (await imported(client, project, [key]))["result"]["versions"] == 1
        else:  # no PDF from Zotero; the researcher's A, then B
            await replaced(client, project, paper["id"], a)
            await replaced(client, project, paper["id"], b)
    await as_before_0013(data)
    if history == "zotero back to an earlier file":
        storage.write_bytes(a)
    else:
        path = tmp_path / "attached.pdf"
        path.write_bytes(a)
        attach(mock, key, path)
    async with started(data, provider(mock), setup=False) as client:
        assert await current_file(client, project, key) == (sha(b), "unknown")
        assert (await imported(client, project, [key]))["result"]["unchanged"] == 1
        assert await current_file(client, project, key) == (sha(b), sha(a))


async def test_an_unreadable_pdf_leaves_zoteros_last_file_as_it_was(tmp_path):
    """Design review G's test 11: an import whose PDF cannot be read records nothing of Zotero's file."""
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        a = (tmp_path / "Zotero 文件 storage" / "two.pdf").read_bytes()
        await imported(client, project, KEYS[1:2])
        mock.files["users/0", KEYS[1][:7] + "Z"] = "file:///nowhere/gone.pdf"
        row = await imported(client, project, KEYS[1:2])
        assert row["result"]["pdf_kept"] == {"pdf_missing": 1}
        assert await current_file(client, project) == (sha(a), sha(a))


async def test_the_limit_a_merge_confirmed_before_the_upgrade_is_not_kept_by_a_reimport(tmp_path):
    """Design review G, option 2.1 (pending Harold; its test 4): which fields a Merge confirmed before 0013 gave was never
    recorded, so 0013 marks none, and the next re-import replaces the paper's details as before (reported updated, the
    merged fields gone); a Merge confirmed after the upgrade is kept by the next import."""
    data, mock = tmp_path / "data", library(tmp_path, pdfs=False)
    merged = ris(("Synthetic Wages in Small Towns", f"DO  - {DOI}\nAB  - The merged abstract.\nKW  - wages\n"))
    async with started(data, provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[:1])
        await imported_references(client, project, merged)
        [ask] = await merge_asks(client, project)
        assert (await answer(client, ask, "merge")).status_code == 200
        await run_finished(client, ask["run_id"])
        await background_idle(client, 30)
    await as_before_0013(data)
    async with started(data, provider(mock), setup=False) as client:
        [(filled,)] = await rows(client, "SELECT merge_filled FROM materials WHERE source = 'zotero'")
        assert filled is None
        assert (await imported(client, project, KEYS[:1]))["result"]["updated"] == 1
        [paper] = (await papers(client, project)).values()
        assert "abstract" not in paper["csl"] and "keyword" not in paper["csl"]
        await imported_references(client, project, merged)  # asked again, since the record would add to it
        [ask] = await merge_asks(client, project)
        assert (await answer(client, ask, "merge")).status_code == 200
        await run_finished(client, ask["run_id"])
        assert (await imported(client, project, KEYS[:1]))["result"]["unchanged"] == 1
        [kept] = (await papers(client, project)).values()
        assert (kept["csl"]["abstract"], kept["csl"]["keyword"]) == ("The merged abstract.", "wages")


async def test_r3_fields_zotero_removes_after_the_upgrade_go_however_a_merge_before_it_filled_others(tmp_path):
    """Design review G's test 5 (round 2 R3): a keyword merged before 0013 into a Zotero paper with a DOI and a venue;
    after the upgrade Zotero removes both: the re-import reports updated, the DOI and the venue go, and no lookup is made
    for the removed DOI."""
    data, mock = tmp_path / "data", library(tmp_path, pdfs=False)
    mock.items["users/0", KEYS[0]]["csljson"]["container-title"] = "Journal of Synthetic Towns"
    async with started(data, provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[:1])
        await imported_references(client, project, ris(("Synthetic Wages in Small Towns", f"DO  - {DOI}\nKW  - wages\n")))
        [ask] = await merge_asks(client, project)
        assert (await answer(client, ask, "merge")).status_code == 200
        await run_finished(client, ask["run_id"])
        await background_idle(client, 30)
    await as_before_0013(data)
    del mock.items["users/0", KEYS[0]]["csljson"]["DOI"], mock.items["users/0", KEYS[0]]["csljson"]["container-title"]
    async with started(data, provider(mock), setup=False) as client:
        lookups = await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'lookup'")
        assert (await imported(client, project, KEYS[:1]))["result"]["updated"] == 1
        await background_idle(client, 30)
        [paper] = (await papers(client, project)).values()
        assert "DOI" not in paper["csl"] and "container-title" not in paper["csl"]
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'lookup'") == lookups


async def test_a_merged_field_zotero_then_gives_itself_is_zoteros_and_goes_when_zotero_drops_it(tmp_path):
    """Batch 1 (PR 61 connector thread, zotero.py:809): a Merge gives an abstract; Zotero's record later gives the same
    abstract (nothing changes, but the field is Zotero's from then on), then drops it: the paper drops it too."""
    mock = library(tmp_path, pdfs=False)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[:1])
        await imported_references(client, project, ris(("Synthetic Wages in Small Towns",
                                                         f"DO  - {DOI}\nAB  - The merged abstract.\n")))
        [ask] = await merge_asks(client, project)
        assert (await answer(client, ask, "merge")).status_code == 200
        await run_finished(client, ask["run_id"])
        mock.items["users/0", KEYS[0]]["csljson"]["abstract"] = "The merged abstract."
        assert (await imported(client, project, KEYS[:1]))["result"]["unchanged"] == 1
        del mock.items["users/0", KEYS[0]]["csljson"]["abstract"]
        assert (await imported(client, project, KEYS[:1]))["result"]["updated"] == 1
        [paper] = (await papers(client, project)).values()
        assert "abstract" not in paper["csl"] and paper["evidence_type"] == "metadata"


async def test_a_restarted_import_whose_zotero_is_gone_fails(tmp_path):
    mock = library(tmp_path)
    mock.hold, mock.held = asyncio.Event(), f"items/{KEYS[0]}?"
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        run = await start(client, project)
        await asyncio.wait_for(mock.started.wait(), 10)
    async with started(tmp_path / "data", provider(MockZotero(state="not_running")), setup=False) as client:
        row = await run_finished(client, run, 30)
        assert (row["status"], row["result"]["reason"]) == ("failed", "zotero_not_running")
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]


# The browser


async def test_status_says_whether_zotero_can_be_read_and_lists_its_libraries(tmp_path):
    mock = MockZotero(server_id="srv-1", groups=[(4711, "合成课题组"), (12, "Synthetic Lab")])
    async with started(tmp_path / "data", provider(mock)) as client:
        status = (await client.get("/api/zotero/status")).json()
        assert status == {"state": "ready", "server_id": "srv-1", "libraries": [
            {"id": "users/0", "name": None}, {"id": "groups/4711", "name": "合成课题组"},
            {"id": "groups/12", "name": "Synthetic Lab"}]}
        for state, shown in (("api_off", "api_off"), ("not_running", "not_running"), ("old", "unsupported")):
            mock.state = state
            assert (await client.get("/api/zotero/status")).json() == {"state": shown}
        mock.state = "ready"
        mock.answers = [lambda request: zotero_answer(200, [], {"Zotero-API-Version": "2"})]
        assert (await client.get("/api/zotero/status")).json() == {"state": "unsupported"}
        sent = len(mock.requests)
        assert (await zotero_off(client)).status_code == 200
        assert (await client.get("/api/zotero/status")).json() == {"state": "off"}
        assert (await client.get("/api/zotero/collections", params={"library": "users/0"})).json()["code"] == "zotero_off"
        assert len(mock.requests) == sent  # off: nothing is sent
        assert allowlisted(mock)


async def zotero_off(client):
    current = (await client.get("/api/settings")).json()
    return await client.put("/api/settings", json={"hash": current["hash"], "updates": {"zotero.enabled": False}})


def zotero_answer(status, body, headers):
    import httpx
    return httpx.Response(status, json=body, headers=headers)


async def test_collections_are_read_page_by_page_and_items_a_page_at_a_time(tmp_path):
    mock = MockZotero()
    mock.collections["users/0"] = [{"key": f"COL{n:05d}", "name": f"Collection {n}",
                                    "parent": "COL00000" if n else None} for n in range(150)]
    for n in range(60):
        mock.item(f"ITM{n:05d}", f"Item {n}", collections=["COL00001"] if n < 3 else [])
    mock.item("NOTE0000", "A note", item_type="note")
    async with started(tmp_path / "data", provider(mock)) as client:
        found = (await client.get("/api/zotero/collections", params={"library": "users/0"})).json()["collections"]
        assert len(found) == 150 and found[1] == {"key": "COL00001", "name": "Collection 1", "parent": "COL00000"}
        page = (await client.get("/api/zotero/items", params={"library": "users/0"})).json()
        assert (len(page["items"]), page["total"], page["next"]) == (50, 61, 50)
        assert page["items"][0] == {"key": "ITM00000", "title": "Item 0", "creators": "Example", "year": 2024,
                                    "type": "journalArticle"}
        rest = (await client.get("/api/zotero/items", params={"library": "users/0", "start": 50})).json()
        assert [i["key"] for i in rest["items"]] == [f"ITM{n:05d}" for n in range(50, 60)] and rest["next"] is None
        inside = (await client.get("/api/zotero/items", params={"library": "users/0", "collection": "COL00001"})).json()
        assert [i["key"] for i in inside["items"]] == ["ITM00000", "ITM00001", "ITM00002"]
        for params in ({"library": "users/1"}, {"library": "groups/0"}, {"library": "users/0", "collection": "bad"}):
            assert (await client.get("/api/zotero/items", params=params)).status_code == 400
        mock.state = "not_running"
        assert (await client.get("/api/zotero/items", params={"library": "users/0"})).json()["code"] == "zotero_not_running"
        assert allowlisted(mock)


# Importing


async def test_an_import_makes_one_paper_per_item_with_its_pdf_read(tmp_path):
    mock = library(tmp_path)
    mock.item("DDDD5555", "A Linked File", pdf=pdf_file(tmp_path, "linked.pdf", "A Linked File", doi=None), linked=True)
    mock.item("EEEE6666", "A File on a Share", pdf="file:///tmp/../net/nas.example/share/paper.pdf")
    keys = [*KEYS, "DDDD5555", "EEEE6666"]
    async with started(tmp_path / "data", provider(mock, openalex={DOI: openalex_work(DOI, "Resolved")})) as client:
        project = await project_of(client)
        row = await imported(client, project, keys)
        assert row["status"] == "succeeded" and row["retryable"] is False
        assert {k: row["result"][k] for k in ("imported", "updated", "not_found", "already")} == {
            "imported": 5, "updated": 0, "not_found": 0, "already": 0}
        assert row["result"]["pdf"] == {"pdf_not_local": 1}
        await background_idle(client, 60)
        found = await papers(client, project)
        assert set(found) == {f"users/0/items/{k}" for k in keys}
        with_file = found[f"users/0/items/{KEYS[1]}"]
        assert "%20" in mock.files["users/0", KEYS[1][:7] + "Z"] and "%E6%96%87" in mock.files["users/0", KEYS[1][:7] + "Z"]
        assert (with_file["title"], with_file["state"], with_file["evidence_type"]) == ("合成数据中的最低工资", "ready", "full_text")
        assert with_file["version"]["media_type"] == "application/pdf"
        assert found["users/0/items/DDDD5555"]["state"] == "ready"
        details_only = found[f"users/0/items/{KEYS[2]}"]
        assert (details_only["state"], details_only["evidence_type"], details_only["version"]["media_type"]) == (
            "ready", "metadata", None)
        share = found["users/0/items/EEEE6666"]
        assert (share["state"], share["reason"]) == ("needs_attention", "pdf_not_local")
        # The record keeps S1-14's fields only, and its DOI was looked up (it completes, never replaces, it).
        doi_paper = found[f"users/0/items/{KEYS[0]}"]
        assert "id" not in doi_paper["csl"] and doi_paper["csl"]["DOI"] == DOI
        assert doi_paper["title"] == "Synthetic Wages in Small Towns" and doi_paper["source_key"] == f"users/0/items/{KEYS[0]}"
        assert doi_paper["resolved_at"] is not None and doi_paper["lookup"]["source"] == "openalex"
        assert allowlisted(mock)
        assert not any(path.endswith(("/file", "/file/view")) or "authorize" in path for path in mock.paths)
        assert await rows(client, "SELECT DISTINCT json_extract(data, '$.kind') FROM audit_log WHERE event = 'outbound'"
                                  " AND json_extract(data, '$.destination') = 'http://127.0.0.1:23119'") == [
            ("zotero_local_api",)]


async def test_a_reimport_updates_details_and_a_changed_pdf_becomes_the_next_version(tmp_path):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[1:2])
        await background_idle(client, 60)
        row = await imported(client, project, KEYS[1:2])  # nothing changed in Zotero
        assert (row["result"]["unchanged"], row["result"]["versions"]) == (1, 0)
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'extract'") == [(1,)]
        mock.items["users/0", KEYS[1]]["csljson"]["title"] = "A Retitled Record"
        pdf_file(tmp_path, "two.pdf", "A Retitled Record", doi=None)  # the same attachment, its file changed
        row = await imported(client, project, KEYS[1:2])
        assert (row["result"]["updated"], row["result"]["versions"]) == (1, 1)
        await background_idle(client, 60)
        [paper] = (await papers(client, project)).values()
        assert paper["title"] == "A Retitled Record" and paper["version"]["seq"] == 1
        # Details the researcher edited stay as saved; the file still follows Zotero.
        assert (await client.patch(f"/api/materials/{paper['id']}", json={"title": "My Own Title"})).status_code == 200
        mock.items["users/0", KEYS[1]]["csljson"]["title"] = "Zotero's Newer Title"
        await imported(client, project, KEYS[1:2])
        assert (await papers(client, project))[f"users/0/items/{KEYS[1]}"]["title"] == "My Own Title"
        # A PDF no longer readable leaves the current file as it is.
        mock.files["users/0", KEYS[1][:7] + "Z"] = "file:///nowhere/gone.pdf"
        row = await imported(client, project, KEYS[1:2])
        assert (row["result"]["pdf"], row["result"]["pdf_kept"]) == ({}, {"pdf_missing": 1})  # kept, not details only
        paper = (await papers(client, project))[f"users/0/items/{KEYS[1]}"]
        assert (paper["version"]["seq"], paper["state"]) == (1, "ready")


async def test_identifiers_follow_s114s_rule_and_a_local_only_import_asks_once(tmp_path):
    mock = library(tmp_path, pdfs=False)
    # S1-14's rule since its follow-up (PR 35): https://doi.org/ and three other prefixes are taken off; any
    # other link is no DOI
    mock.item("FFFF7777", "A DOI Written as a Link", doi=f"https://example.org/{DOI}")
    mock.item("GGGG8888", "A Second DOI", doi=" 10.5555/scholia.zotero.002\n")
    async with started(tmp_path / "data", provider(mock, openalex={DOI: openalex_work(DOI, "Resolved")})) as client:
        project = await project_of(client, level="local_only")
        row = await imported(client, project, [KEYS[0], "FFFF7777", "GGGG8888"])
        assert row["result"]["left_out"] == 1  # the link is no DOI: left out and counted
        [ask] = await asks_of(client, project)
        assert ask["kind"] == "identifier_lookup"
        assert ask["params"] == {"services": ["crossref", "openalex"], "identifiers": 2, "batch": "zotero"}
        assert client.provider.scholarly.requests == []  # nothing before the answer
        assert (await answer(client, ask, "lookup")).status_code == 200
        await background_idle(client, 30)
        assert {path for _, path, _ in client.provider.scholarly.requests} >= {
            f"/works/doi:{DOI}"}
        locked = await project_of(client, "Locked")
        assert (await client.post(f"/api/projects/{locked}/review-lock", json={"locked": True})).status_code == 200
        before = len(client.provider.scholarly.requests)
        assert (await imported(client, locked, [KEYS[0]]))["status"] == "succeeded"
        await background_idle(client, 30)
        assert len(client.provider.scholarly.requests) == before
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'lookup' AND project_id = ?", locked) == [(0,)]


async def test_duplicates_are_asked_about_and_keep_both_imports_the_item_with_its_pdf(tmp_path):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported_references(client, project, ris(("Synthetic Wages in Small Towns", f"DO  - {DOI}\n")))
        row = await imported(client, project, KEYS[:1])
        assert row["result"]["waiting"] == 1
        [ask] = await merge_asks(client, project)
        again = await imported(client, project, KEYS[:1])  # imported again meanwhile: asked once
        assert again["result"]["waiting"] == 1 and len(await merge_asks(client, project)) == 1
        assert (await answer(client, ask, "keep_both")).status_code == 200
        await run_finished(client, ask["run_id"])
        await background_idle(client, 60)
        found = await papers(client, project)
        assert found[f"users/0/items/{KEYS[0]}"]["version"]["media_type"] == "application/pdf"
        assert len((await listing(client, project))["materials"]) == 2
        # Nothing to add: already in the project, no question.
        other = await project_of(client, "Other")
        await imported_references(client, other, ris(("Synthetic Wages in Small Towns",
                                                       f"DO  - {DOI}\nAU  - Example, Ana\nPY  - 2024\n")))
        row = await imported(client, other, KEYS[:1])
        assert (row["result"]["already"], row["result"]["waiting"]) == (1, 0)


async def test_merge_fills_the_paper_from_the_zotero_record(tmp_path):
    mock = library(tmp_path, pdfs=False)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported_references(client, project, ris(("Synthetic Wages in Small Towns", f"DO  - {DOI}\n")))
        await imported(client, project, KEYS[:1])
        [ask] = await merge_asks(client, project)
        assert (await answer(client, ask, "merge")).status_code == 200
        await run_finished(client, ask["run_id"])
        [paper] = (await listing(client, project))["materials"]
        assert paper["source"] == "reference_file" and paper["csl"]["author"] == [{"family": "Example", "given": "Ana"}]


async def test_a_merges_fields_survive_a_reimport_of_the_unchanged_item_and_a_changed_one(tmp_path):
    """M2 audit, area 1 (Harold, 2026-10-17, S1-15 questions 3 and 4): a Merge's fields are the researcher's choice,
    kept as their edits are: a re-import of the item unchanged in Zotero is unchanged, looks nothing up again and
    keeps them; one changed in Zotero takes its record's change and still keeps them."""
    mock = library(tmp_path, pdfs=False)
    async with started(tmp_path / "data", provider(mock, openalex={DOI: openalex_work(DOI, "Looked Up")})) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[:1])
        await background_idle(client, 30)
        lookups = len(client.provider.scholarly.requests)
        await imported_references(client, project, ris(("Synthetic Wages in Small Towns",
                                                         f"DO  - {DOI}\nAB  - The merged abstract.\nKW  - wages\n")))
        [ask] = await merge_asks(client, project)
        assert (await answer(client, ask, "merge")).status_code == 200
        await run_finished(client, ask["run_id"])
        [paper] = (await papers(client, project)).values()
        assert (paper["csl"]["abstract"], paper["csl"]["keyword"], paper["evidence_type"]) == (
            "The merged abstract.", "wages", "abstract")
        row = await imported(client, project, KEYS[:1])
        assert (row["result"]["unchanged"], row["result"]["updated"]) == (1, 0)
        await background_idle(client, 30)
        [again] = (await papers(client, project)).values()
        assert again["csl"] == paper["csl"] and again["evidence_type"] == "abstract"
        assert len(client.provider.scholarly.requests) == lookups  # nothing looked up again
        mock.items["users/0", KEYS[0]]["csljson"]["title"] = "Synthetic Wages in Small Towns, Revised"
        row = await imported(client, project, KEYS[:1])
        assert row["result"]["updated"] == 1
        [changed] = (await papers(client, project)).values()
        assert (changed["title"], changed["csl"]["abstract"], changed["csl"]["keyword"]) == (
            "Synthetic Wages in Small Towns, Revised", "The merged abstract.", "wages")


@pytest.mark.parametrize("option", ["merge", "keep_both"])
async def test_a_zotero_items_answer_that_changes_the_papers_puts_the_project_first(tmp_path, option):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported_references(client, project, ris(("Synthetic Wages in Small Towns", f"DO  - {DOI}\n")))
        await imported(client, project, KEYS[:1])
        [ask] = await merge_asks(client, project)
        other = await project_of(client, "Changed since")
        assert await first_project(client) == other
        assert (await answer(client, ask, option)).status_code == 200
        await run_finished(client, ask["run_id"])
        await background_idle(client, 60)  # Keep both: the item's own import run adds it
        assert len((await listing(client, project))["materials"]) == (2 if option == "keep_both" else 1)
        assert await first_project(client) == project


async def test_a_pdf_already_in_the_project_is_reported_already_there(tmp_path):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        data = (tmp_path / "Zotero 文件 storage" / "two.pdf").read_bytes()
        import base64
        response = await client.post(f"/api/projects/{project}/materials", json={"files": [
            {"name": "two.pdf", "data": base64.b64encode(data).decode()}]})
        assert response.status_code == 201
        row = await imported(client, project, KEYS[1:2])
        assert (row["result"]["already"], row["result"]["imported"]) == (1, 0)


@pytest.mark.parametrize("body, code", [
    ({"library": "users/1", "items": KEYS}, "invalid_request"),
    ({"library": "../x", "items": KEYS}, "invalid_request"),
    ({"library": "users/0", "items": ["aaaa2222"]}, "invalid_request"),
    ({"library": "users/0", "items": ["AAAA22223"]}, "invalid_request"),
    ({"library": "users/0", "items": []}, "invalid_request"),
    ({"library": "users/0", "items": [f"A{n:07d}" for n in range(101)]}, "invalid_request"),
    ({"library": "users/0", "items": KEYS, "server_id": "a b"}, "invalid_request"),
])
async def test_a_request_that_fails_validation_writes_and_sends_nothing(tmp_path, body, code):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        response = await client.post(f"/api/projects/{project}/materials/import-zotero", json=body)
        assert (response.status_code, response.json()["code"]) == (400, code)
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'zotero_import'") == [(0,)]
        assert mock.requests == []


async def test_an_unknown_project_or_zotero_off_writes_nothing(tmp_path):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        response = await client.post("/api/projects/00000000-0000-4000-8000-000000000000/materials/import-zotero",
                                     json={"library": "users/0", "items": KEYS})
        assert response.status_code == 404
        project = await project_of(client)
        assert (await zotero_off(client)).status_code == 200
        response = await client.post(f"/api/projects/{project}/materials/import-zotero",
                                     json={"library": "users/0", "items": KEYS})
        assert (response.status_code, response.json()["code"]) == (409, "zotero_off")
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'zotero_import'") == [(0,)]
        assert mock.requests == []


async def test_keys_are_counted_once_and_the_run_list_names_its_papers(tmp_path):
    mock = library(tmp_path, pdfs=False)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        row = await imported(client, project, [KEYS[0], KEYS[0], KEYS[1]])
        assert row["result"]["imported"] == 2 and row["workflow"] == "zotero_import"
        assert row["materials"]["count"] == 2 and row["ask"] is None
        assert len([p for p in mock.paths if "include=data,csljson" in p]) == 2


async def test_a_record_with_no_title_or_a_note_is_not_a_paper(tmp_path):
    mock = MockZotero()
    mock.item("HHHH9999", "   ")
    mock.item("JJJJ2222", "A note", item_type="note")
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        row = await imported(client, project, ["HHHH9999", "JJJJ2222"])
        assert (row["result"]["no_title"], row["result"]["not_found"]) == (1, 1)
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]


async def test_logs_hold_no_zotero_content(tmp_path, caplog):
    mock = MockZotero()
    mock.item("KKKK3333", "CANARY-TITLE-ZOTERO", pdf="file:///CANARY-PATH/paper.pdf")
    mock.answers = [500]
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, ["KKKK3333"])
        mock.items["users/0", "KKKK3333"]["csljson"] = "not a record"
        await imported(client, project, ["KKKK3333"])
    text = caplog.text
    assert not re.search(r"CANARY|KKKK3333", text)


async def test_the_zotero_endpoints_answer_only_the_apps_own_window(tmp_path):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        for method, path, body in (("GET", "/api/zotero/status", None),
                                   ("GET", "/api/zotero/collections?library=users/0", None),
                                   ("GET", "/api/zotero/items?library=users/0", None),
                                   ("POST", f"/api/projects/{project}/materials/import-zotero",
                                    {"library": "users/0", "items": KEYS})):
            response = await client.request(method, path, json=body, headers={"Origin": "http://evil.example"})
            assert response.status_code == 403, path
        assert mock.requests == []
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'zotero_import'") == [(0,)]


async def test_an_abstract_is_kept_as_the_records_never_as_text(tmp_path):
    mock = MockZotero()
    mock.item("LLLL4444", "A Record With an Abstract", extra={"abstract": "A synthetic abstract, never full text."})
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, ["LLLL4444"])
        [paper] = (await papers(client, project)).values()
        assert (paper["evidence_type"], paper["csl"]["abstract"]) == ("abstract", "A synthetic abstract, never full text.")
        assert await rows(client, "SELECT count(*) FROM passages") == [(0,)]
        assert await rows(client, "SELECT count(*) FROM index_queue") == [(0,)]


# Review 1's cases


async def test_a_doi_edited_in_scholia_keeps_the_paper_keyed_to_its_zotero_item(tmp_path):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[1:2])
        [paper] = (await papers(client, project)).values()
        assert (await client.patch(f"/api/materials/{paper['id']}", json={"doi": "10.5555/scholia.edited"})).status_code == 200
        pdf_file(tmp_path, "two.pdf", "A Changed File", doi=None)
        row = await imported(client, project, KEYS[1:2])
        assert (row["result"]["updated"], row["result"]["versions"], row["result"]["imported"]) == (1, 1, 0)
        [again] = (await papers(client, project)).values()
        assert again["id"] == paper["id"] and again["csl"]["DOI"] == "10.5555/scholia.edited"


async def test_a_zotero_pdf_matching_an_earlier_version_never_displaces_the_researchers_file(tmp_path):
    import base64
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[1:2])
        await background_idle(client, 60)
        [paper] = (await papers(client, project)).values()
        mine = synthetic.paper_pdf("The Researcher's Own File", doi=None)
        response = await client.post(f"/api/projects/{project}/materials", json={
            "files": [{"name": "mine.pdf", "data": base64.b64encode(mine).decode()}], "material_id": paper["id"],
            "replaces": paper["version"]["id"]})
        assert response.status_code == 201
        row = await imported(client, project, KEYS[1:2])
        assert (row["result"]["unchanged"], row["result"]["versions"]) == (1, 0)
        assert (await papers(client, project))[f"users/0/items/{KEYS[1]}"]["version"]["seq"] == 1


async def test_an_attachment_zotero_changes_back_to_an_earlier_file_becomes_current_again(tmp_path):
    """M2 audit, area 1 (S1-15: files follow Zotero): Zotero's attachment changed from A to B and back to A brings A
    back as the paper's next version, reported updated; the researcher's own replacement is still never undone by an
    attachment Zotero left as it was (the test above)."""
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        a = (tmp_path / "Zotero 文件 storage" / "two.pdf").read_bytes()
        await imported(client, project, KEYS[1:2])
        pdf_file(tmp_path, "two.pdf", "The Second File", doi=None)  # Zotero's attachment changed: B
        assert (await imported(client, project, KEYS[1:2]))["result"]["versions"] == 1
        (tmp_path / "Zotero 文件 storage" / "two.pdf").write_bytes(a)  # and back to A
        row = await imported(client, project, KEYS[1:2])
        assert (row["result"]["updated"], row["result"]["versions"], row["result"]["unchanged"]) == (1, 1, 0)
        await background_idle(client, 60)
        paper = (await papers(client, project))[f"users/0/items/{KEYS[1]}"]
        [(current,)] = await rows(client, "SELECT file_sha256 FROM material_versions WHERE id = ?", paper["version"]["id"])
        assert paper["version"]["seq"] == 2 and current == hashlib.sha256(a).hexdigest()
        row = await imported(client, project, KEYS[1:2])  # A again, as it was: nothing changed
        assert (row["result"]["unchanged"], row["result"]["versions"]) == (1, 0)


async def test_a_redirect_from_zotero_fails_as_unavailable_never_as_a_changed_project(tmp_path):
    import httpx
    mock = library(tmp_path, pdfs=False)
    moved = lambda request: httpx.Response(302, headers={"Location": "file:///etc/passwd"})  # noqa: E731
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        mock.answers = [moved] * 3  # its first request, and both tries again
        row = await imported(client, project, KEYS[:1])
        assert (row["status"], row["cancel_reason"], row["result"]["reason"]) == ("failed", None, "zotero_unavailable")
        mock.answers = [moved]
        assert (await client.get("/api/zotero/status")).json() == {"state": "error"}
        mock.answers = [moved]
        response = await client.get("/api/zotero/items", params={"library": "users/0"})
        assert (response.status_code, response.json()["code"]) == (502, "zotero_unavailable")


async def test_malformed_answers_fail_as_unavailable(tmp_path):
    import httpx
    mock = library(tmp_path, pdfs=False)
    answer = lambda body, **headers: lambda request: httpx.Response(  # noqa: E731
        200, content=body, headers={"Zotero-API-Version": "3", **headers})
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        for groups in (b'["x", 3, {"id": "1"}]', b'{"id": 1}', b'[{"id": "1", "data": {}}]'):
            mock.answers = [answer(groups)]
            assert (await client.get("/api/zotero/status")).json() == {"state": "error"}
        mock.answers = [answer(b"[]", **{"Total-Results": b"\xb2"})]
        assert (await client.get("/api/zotero/items", params={"library": "users/0"})).json()["total"] is None
        for body, headers in ((b"[" * 100_000, {}), (b"{}", {"Content-Encoding": "gzip"}),
                              (b" " * (zotero.MAX_ANSWER + 1), {}), (b"not json", {})):
            mock.answers = [answer(body, **headers)]
            response = await client.get("/api/zotero/collections", params={"library": "users/0"})
            assert (response.status_code, response.json()["code"]) == (502, "zotero_unavailable")
        for items in (b'{"x": 1}', b'[{"data": {"key": "not a key"}}]', b'[{"key": "AAAA2222"}]'):
            mock.answers = [answer(items)]
            response = await client.get("/api/zotero/items", params={"library": "users/0"})
            assert (response.status_code, response.json()["code"]) == (502, "zotero_unavailable")
        # An item, or its attachments, of another shape: the import fails, never "no attachments"
        for first, second in ((b'{"data": 1}', None), (b'{"data": {"key": "BBBB3333"}}', None),
                              (None, b'{"data": []}'), (None, b'[{"data": "x"}]'), (None, b'[{"key": "AAAA222Z"}]')):
            mock.answers = [answer(first)] if first else [None, answer(second)]  # or the item as it is, then its children
            row = await imported(client, project, KEYS[:1])
            assert (row["status"], row["result"]["reason"]) == ("failed", "zotero_unavailable"), (first, second)
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]


async def test_a_trashed_item_is_not_imported(tmp_path):
    mock = library(tmp_path, pdfs=False)
    mock.items["users/0", KEYS[0]]["data"]["deleted"] = True
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        row = await imported(client, project, KEYS[:2])
        assert (row["result"]["not_found"], row["result"]["imported"]) == (1, 1)


async def test_cancel_while_a_pdf_is_read_writes_nothing_for_it(tmp_path, monkeypatch):
    mock = library(tmp_path)
    reading, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    real = zotero.read_attachment

    def slow(text, **kwargs):
        loop.call_soon_threadsafe(reading.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(10)
        return real(text, **kwargs)

    monkeypatch.setattr(zotero, "read_attachment", slow)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        run = await start(client, project, KEYS[:1])
        await asyncio.wait_for(reading.wait(), 10)
        cancelling = asyncio.create_task(client.post(f"/api/runs/{run}/cancel"))
        await asyncio.sleep(0.3)
        # The read is still going: the run does not end before it (nothing of it outlasts the run's record).
        assert (await client.get("/api/activity", params={"run_id": run})).json()["runs"][0]["status"] == "running"
        release.set()
        assert (await cancelling).status_code == 200
        row = await run_finished(client, run)
        assert (row["status"], row["cancel_reason"]) == ("cancelled", "researcher")
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]
        assert await rows(client, "SELECT count(*) FROM content_files") == [(0,)]  # read to its end, never stored


# Harold's decision of 2026-10-17: an arXiv ID from Zotero's archiveID, in its exact form only


async def test_an_archive_id_of_the_exact_form_is_looked_up_in_the_imports_one_batch(tmp_path):
    mock = library(tmp_path, pdfs=False)
    preprint = mock.item("PPPP2222", "A Synthetic Preprint", extra={"number": "arXiv:2401.99999"})
    preprint["data"]["archiveID"] = " arXiv:2401.00002v3\n"
    for key, near in (("QQQQ2222", "arXiv: 2401.00003"), ("RRRR2222", "arxiv:2401.00004"), ("SSSS2222", "2401.00005"),
                      ("TTTT2222", "arXiv:2401.00006 (v2)"), ("UUUU2222", "arXiv:https://arxiv.org/abs/2401.00007")):
        mock.item(key, f"A Near Miss {key}")["data"]["archiveID"] = near
    async with started(tmp_path / "data", provider(mock, openalex={DOI: openalex_work(DOI, "Resolved")},
                                                    arxiv={"2401.00002": "A Synthetic Preprint, as arXiv has it"})) as client:
        project = await project_of(client, level="local_only")
        keys = [KEYS[0], "PPPP2222", "QQQQ2222", "RRRR2222", "SSSS2222", "TTTT2222", "UUUU2222"]
        row = await imported(client, project, keys)
        assert row["result"]["imported"] == 7 and row["result"]["left_out"] == 0  # a near miss is ignored, not counted
        [ask] = await asks_of(client, project)  # one question for the import: the DOI and the arXiv ID
        assert ask["params"] == {"services": ["arxiv", "crossref", "openalex"], "identifiers": 2, "batch": "zotero"}
        found = await rows(client, "SELECT source_key, json_extract(csl, '$.arxiv') FROM materials WHERE source = 'zotero'")
        assert dict(found) == {f"users/0/items/{KEYS[0]}": None, "users/0/items/PPPP2222": "2401.00002v3",
                               **{f"users/0/items/{k}": None for k in keys[2:]}}
        assert (await answer(client, ask, "lookup")).status_code == 200
        await background_idle(client, 30)
        sent = [(host, path) for host, path, _ in client.provider.scholarly.requests]
        assert ("export.arxiv.org", "/api/query?id_list=2401.00002&max_results=1") in sent
        assert not any(near in path for _, path in sent for near in ("2401.00003", "2401.00004", "2401.00005",
                                                                      "2401.00006", "2401.00007", "2401.99999"))
        [preprint_paper] = [m for m in await settled(client, project) if m["source_key"] == "users/0/items/PPPP2222"]
        assert preprint_paper["title"] == "A Synthetic Preprint" and preprint_paper["lookup"]["source"] == "arxiv"


# gpt-6-astra review 1 (PR 33)


async def test_a_lookup_for_a_doi_the_record_no_longer_gives_applies_nothing(tmp_path):
    other = "10.5555/scholia.zotero.other"
    mock = library(tmp_path, pdfs=False)
    scholarly = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A", retracted=True)})
    scholarly.hold = asyncio.Event()
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=scholarly)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[:1])
        await asyncio.wait_for(scholarly.started.wait(), 10)  # A's lookup is under way, its answer held
        mock.items["users/0", KEYS[0]]["csljson"]["DOI"] = other  # Zotero's record now names B
        row = await imported(client, project, KEYS[:1])
        assert row["result"]["updated"] == 1
        scholarly.hold.set()
        await background_idle(client, 30)
        [paper] = (await papers(client, project)).values()
        assert paper["csl"]["DOI"] == other
        assert "container-title" not in paper["csl"] and paper["retraction"] != "retracted" and paper["resolved_at"] is None
        steps = await lookup_steps(client)
        assert {(s["identifier"], s["outcome"]) for s in steps} == {(f"doi:{DOI}", "replaced"), (f"doi:{other}", "not_found")}


async def test_deleting_a_paper_revokes_every_import_of_its_item_even_one_admitted_before_it_existed(tmp_path,
                                                                                                    monkeypatch):
    mock = library(tmp_path, pdfs=False)
    real, calls, inside, both, later = zotero._fetch_item, [], asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def fetch(harness, active, *args):
        calls.append(active.run_id)
        if len(calls) == 2:
            inside.set()
        await (both if len(calls) == 1 else later).wait()
        return await real(harness, active, *args)

    monkeypatch.setattr(zotero, "_fetch_item", fetch)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        runs = [await start(client, project, KEYS[:1]), await start(client, project, KEYS[:1])]
        await asyncio.wait_for(inside.wait(), 10)  # both imports are in the fetch, so the first of them is known
        both.set()  # both admitted while the paper did not exist: the first goes on
        first = await run_finished(client, calls[0])
        assert first["status"] == "succeeded"
        [(paper,)] = await rows(client, "SELECT id FROM materials")
        assert (await client.delete(f"/api/materials/{paper}")).status_code == 200
        later.set()
        second = await run_finished(client, next(r for r in runs if r != calls[0]))
        assert (second["status"], second["cancel_reason"]) == ("cancelled", "revoked")
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]


async def test_an_import_has_one_lookup_batch_and_one_question_however_long_it_takes(tmp_path, monkeypatch):
    monkeypatch.setattr(materials_module, "BATCH_IDLE_SECONDS", 0.2)
    mock = library(tmp_path, pdfs=False)
    for n, key in enumerate(KEYS[1:], start=2):
        mock.items["users/0", key]["csljson"]["DOI"] = f"10.5555/scholia.zotero.00{n}"
    real = zotero._fetch_item

    async def slow(harness, active, client, library_id, key, *args):
        if key != KEYS[0]:
            await asyncio.sleep(0.8)  # each later item past the drop batch's idle time
        return await real(harness, active, client, library_id, key, *args)

    monkeypatch.setattr(zotero, "_fetch_item", slow)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client, level="local_only")
        row = await imported(client, project)
        assert row["result"]["imported"] == 3
        [ask] = await asks_of(client, project)
        assert ask["params"]["identifiers"] == 3 and ask["params"]["batch"] == "zotero"
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'lookup'") == [(1,)]


# GitHub connector threads on PR 33


@pytest.mark.parametrize("failure", ["unanswered", "redirect", "over the bound"])
async def test_a_failed_file_url_request_stops_the_import_and_never_loses_the_pdf(tmp_path, failure, monkeypatch):
    import httpx
    mock = library(tmp_path)
    attachment = f"items/{KEYS[1][:7]}Z/file/view/url"
    real = mock.__call__

    async def failing(request):
        if attachment in request.url.path:
            mock.requests.append(("GET", request.url.raw_path.decode(), {}))
            if failure == "unanswered":
                return httpx.Response(503)
            if failure == "redirect":
                return httpx.Response(302, headers={"Location": "file:///etc/passwd"})
            return httpx.Response(200, content=b"x" * (zotero.MAX_ANSWER + 1))
        return await real(request)

    monkeypatch.setattr(mock, "__call__", failing)
    async with started(tmp_path / "data", MockProvider(zotero=failing, scholarly=MockScholarly())) as client:
        project = await project_of(client)
        run = await start(client, project, KEYS[1:2])
        row = await run_finished(client, run)
        assert (row["status"], row["result"]["reason"]) == ("failed", "zotero_unavailable")
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]
        # not done (read again by the next import): no step of it, and its ended run keeps no item key
        assert await rows(client, "SELECT count(*) FROM run_events WHERE run_id = ? AND type = 'step_finished'", run) == [(0,)]
        assert "done" not in json.loads((await rows(client, "SELECT inputs FROM runs WHERE id = ?", run))[0][0])


@pytest.mark.parametrize("answer", [400, 404, "false", ""])  # "": getLocalFileURL's false, as Zotero's server sends it
async def test_zoteros_own_no_file_answers_import_the_details_with_their_reason(tmp_path, answer):
    mock = library(tmp_path)
    mock.files["users/0", KEYS[1][:7] + "Z"] = answer
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        row = await imported(client, project, KEYS[1:2])
        assert (row["status"], row["result"]["imported"], row["result"]["pdf"]) == ("succeeded", 1, {"pdf_missing": 1})


async def test_an_import_that_changes_the_project_brings_it_first_in_the_list(tmp_path):
    mock = library(tmp_path, pdfs=False)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        other = await project_of(client, "Later")
        assert (await client.get("/api/projects")).json()["projects"][1]["id"] == other
        [(before,)] = await rows(client, "SELECT updated_at FROM projects WHERE id = ?", project)
        await imported(client, project, KEYS[:1])
        [(after,)] = await rows(client, "SELECT updated_at FROM projects WHERE id = ?", project)
        assert after > before and (await client.get("/api/projects")).json()["projects"][1]["id"] == project
        await imported(client, project, KEYS[:1])  # nothing changed: the project keeps its place
        assert await rows(client, "SELECT updated_at FROM projects WHERE id = ?", project) == [(after,)]


# Internal review 3


async def test_a_record_without_an_identifier_is_looked_up_by_its_attached_files_doi(tmp_path):
    import base64
    from test_reference_import import ris
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Resolved From the File")})
    async with started(tmp_path / "data", MockProvider(scholarly=records)) as client:
        project = await project_of(client)
        await imported_references(client, project, ris(("A Record Without a DOI", "PY  - 2020\n")))
        [paper] = (await listing(client, project))["materials"]
        response = await client.post(f"/api/projects/{project}/materials", json={
            "files": [{"name": "attach.md", "data": base64.b64encode(f"# Attached\n\nDOI: {DOI}\n".encode()).decode()}],
            "material_id": paper["id"], "replaces": paper["version"]["id"]})
        assert response.status_code == 201
        await background_idle(client, 30)
        steps = await lookup_steps(client)
        assert (steps[-1]["identifier"], steps[-1]["outcome"]) == (f"doi:{DOI}", "resolved")
        assert ("api.openalex.org", f"/works/doi:{DOI}") in [(h, p) for h, p, _ in records.requests]


async def test_a_lookup_for_a_doi_the_record_dropped_applies_nothing(tmp_path):
    mock = library(tmp_path, pdfs=False)
    scholarly = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A", retracted=True)})
    scholarly.hold = asyncio.Event()
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=scholarly)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[:1])
        await asyncio.wait_for(scholarly.started.wait(), 10)
        del mock.items["users/0", KEYS[0]]["csljson"]["DOI"]
        await imported(client, project, KEYS[:1])
        scholarly.hold.set()
        await background_idle(client, 30)
        [paper] = (await papers(client, project)).values()
        assert "DOI" not in paper["csl"] and "container-title" not in paper["csl"] and paper["retraction"] != "retracted"


async def test_collections_of_a_library_zotero_does_not_know_are_not_found(tmp_path):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        mock.answers = [404]
        response = await client.get("/api/zotero/collections", params={"library": "groups/99"})
        assert (response.status_code, response.json()["code"]) == (404, "not_found")


# gpt-6-astra recheck 2 (PR 33)


@pytest.mark.parametrize("where, body", [("item", b"null"), ("item", b'[{"data": {}}]'), ("children", b"null"),
                                         ("csljson", None), ("csljson", [])])
async def test_an_answer_of_json_null_or_another_shape_is_never_read_as_not_found(tmp_path, where, body):
    import httpx
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        if where == "csljson":
            mock.items["users/0", KEYS[1]]["csljson"] = body
        else:
            answer = lambda request: httpx.Response(200, content=body, headers={"Zotero-API-Version": "3"})  # noqa: E731
            mock.answers = [answer] if where == "item" else [None, answer]
        row = await imported(client, project, KEYS[1:2])
        assert (row["status"], row["result"]["reason"]) == ("failed", "zotero_unavailable")
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]
        mock.answers = [404]  # only an actual 404 is an item gone from Zotero
        mock.items["users/0", KEYS[1]]["csljson"] = {"title": "Back", "type": "article-journal"}
        assert (await imported(client, project, KEYS[1:2]))["result"]["not_found"] == 1


async def test_an_identifier_only_in_the_imported_pdf_is_looked_up_in_the_imports_one_question(tmp_path):
    mock = library(tmp_path)
    mock.item("PDFD2222", "A Record Without Its DOI", pdf=pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI",
                                                                   doi=DOI))
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Resolved From the PDF", venue="Journal of PDFs")})
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=records)) as client:
        project = await project_of(client, level="local_only")
        await imported(client, project, ["PDFD2222", KEYS[1]])  # KEYS[1]: a PDF and record with no identifier
        [ask] = await asks_of(client, project)
        assert ask["params"] == {"services": ["crossref", "openalex"], "identifiers": 1, "batch": "zotero"}
        assert records.requests == []  # nothing before the answer
        assert (await answer(client, ask, "lookup")).status_code == 200
        await background_idle(client, 60)
        assert ("api.openalex.org", f"/works/doi:{DOI}") in [(h, p) for h, p, _ in records.requests]
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert paper["csl"]["container-title"] == "Journal of PDFs" and paper["lookup"]["source"] == "openalex"
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'lookup'") == [(1,)]


@pytest.mark.parametrize("later", ["arXiv:2401.00009", None])
async def test_a_changed_or_dropped_archive_id_takes_the_old_resolution_with_it(tmp_path, later):
    mock = MockZotero()
    mock.item("ARXV2222", "A Synthetic Preprint")["data"]["archiveID"] = "arXiv:2401.00002"
    records = MockScholarly(arxiv={"2401.00002": "A Synthetic Preprint, as arXiv has it"})
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=records)) as client:
        project = await project_of(client)
        await imported(client, project, ["ARXV2222"])
        await background_idle(client, 30)
        assert (await papers(client, project))["users/0/items/ARXV2222"]["resolved_at"] is not None
        if later is None:
            del mock.items["users/0", "ARXV2222"]["data"]["archiveID"]
        else:
            mock.items["users/0", "ARXV2222"]["data"]["archiveID"] = later
        await imported(client, project, ["ARXV2222"])
        await background_idle(client, 30)
        paper = (await papers(client, project))["users/0/items/ARXV2222"]
        assert paper["resolved_at"] is None and paper["csl"].get("arxiv") == (later and later.removeprefix("arXiv:"))


# Internal review 4


async def test_a_reimport_with_no_title_and_a_new_pdf_keeps_the_details_and_adds_the_file(tmp_path):
    mock = library(tmp_path)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        await imported(client, project, KEYS[1:2])
        mock.items["users/0", KEYS[1]]["csljson"]["title"] = "   "
        pdf_file(tmp_path, "two.pdf", "A Changed File", doi=None)
        row = await imported(client, project, KEYS[1:2])
        assert (row["status"], row["result"]["updated"], row["result"]["versions"]) == ("succeeded", 1, 1)
        assert (await papers(client, project))[f"users/0/items/{KEYS[1]}"]["title"] == "合成数据中的最低工资"


async def test_a_record_change_looks_a_pdf_identified_paper_up_again(tmp_path):
    mock = MockZotero()
    mock.item("PDFD2222", "A Record Without Its DOI", pdf=pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI",
                                                                   doi=DOI))
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Resolved From the PDF", venue="Journal of PDFs")})
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=records)) as client:
        project = await project_of(client)
        await imported(client, project, ["PDFD2222"])
        await background_idle(client, 60)
        assert (await papers(client, project))["users/0/items/PDFD2222"]["csl"]["container-title"] == "Journal of PDFs"
        mock.items["users/0", "PDFD2222"]["csljson"]["title"] = "A Record Without Its DOI, Retitled"
        assert (await imported(client, project, ["PDFD2222"]))["result"]["updated"] == 1
        await background_idle(client, 60)
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert paper["title"] == "A Record Without Its DOI, Retitled" and paper["csl"]["container-title"] == "Journal of PDFs"
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'lookup'") == [(2,)]



# gpt-6-astra recheck 3 (PR 33)


async def test_a_new_pdf_with_another_doi_takes_the_old_lookups_fields_with_it(tmp_path):
    other = "10.5555/scholia.zotero.other"
    mock = MockZotero()
    mock.item("PDFD2222", "A Record Without Its DOI", pdf=pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI",
                                                                   doi=DOI))
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A"),
                                      other: openalex_work(other, "Record B", venue="Journal of B", retracted=True)})
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=records)) as client:
        project = await project_of(client)
        await imported(client, project, ["PDFD2222"])
        await background_idle(client, 60)
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert (paper["csl"]["DOI"], paper["csl"]["container-title"], paper["retraction"]) == (DOI, "Journal of A", "none")
        pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI", doi=other)  # the same record, another PDF
        assert (await imported(client, project, ["PDFD2222"]))["result"]["versions"] == 1
        await background_idle(client, 60)
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert (paper["csl"]["DOI"], paper["csl"]["container-title"], paper["retraction"]) == (other, "Journal of B",
                                                                                                "retracted")
        assert paper["title"] == "A Record Without Its DOI"  # the record's own fields stay


async def test_a_new_pdf_keeps_the_researchers_edits(tmp_path):
    mock = MockZotero()
    mock.item("PDFD2222", "A Record Without Its DOI", pdf=pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI",
                                                                   doi=DOI))
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A")})
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=records)) as client:
        project = await project_of(client)
        await imported(client, project, ["PDFD2222"])
        await background_idle(client, 60)
        [paper] = (await papers(client, project)).values()
        assert (await client.patch(f"/api/materials/{paper['id']}", json={"venue": "My Venue"})).status_code == 200
        pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI", doi="10.5555/scholia.zotero.other")
        await imported(client, project, ["PDFD2222"])
        await background_idle(client, 60)
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert (paper["csl"]["container-title"], paper["csl"]["DOI"], paper["checked_by"]) == ("My Venue", DOI, "researcher")



async def test_a_new_pdf_with_a_record_change_also_takes_the_old_resolution_with_it(tmp_path):
    mock = MockZotero()
    mock.item("PDFD2222", "A Record Without Its DOI", pdf=pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI",
                                                                   doi=DOI))
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A", retracted=True)})
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=records)) as client:
        project = await project_of(client)
        await imported(client, project, ["PDFD2222"])
        await background_idle(client, 60)
        assert (await papers(client, project))["users/0/items/PDFD2222"]["retraction"] == "retracted"
        mock.items["users/0", "PDFD2222"]["csljson"]["title"] = "A Record Without Its DOI, Retitled"
        pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI", doi="10.5555/scholia.zotero.unknown")
        await imported(client, project, ["PDFD2222"])
        await background_idle(client, 60)  # the new file's DOI has no record anywhere
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert paper["title"] == "A Record Without Its DOI, Retitled" and "container-title" not in paper["csl"]
        assert (paper["retraction"], paper["resolved_at"]) == ("unknown", None)


# gpt-6-astra recheck 4, Z17: every caller that gives a paper another file forgets the old file's lookup


async def replace_file(client, paper, data, name="b.pdf"):
    import base64
    response = await client.post(f"/api/projects/{paper['project_id']}/materials", json={
        "files": [{"name": name, "data": base64.b64encode(data).decode()}], "material_id": paper["id"],
        "replaces": paper["version"]["id"]})
    assert response.status_code == 201, response.text


async def test_replace_file_on_a_zotero_paper_takes_the_old_files_lookup_with_it(tmp_path):
    other = "10.5555/scholia.zotero.other"
    mock = MockZotero()
    mock.item("PDFD2222", "A Record Without Its DOI", pdf=pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI",
                                                                   doi=DOI))
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A"),
                                      other: openalex_work(other, "Record B", venue="Journal of B", retracted=True)})
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=records)) as client:
        project = await project_of(client)
        await imported(client, project, ["PDFD2222"])
        await background_idle(client, 60)
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert (paper["csl"]["DOI"], paper["csl"]["container-title"]) == (DOI, "Journal of A")
        await replace_file(client, paper, synthetic.paper_pdf("A Record Without Its DOI", doi=other))
        await background_idle(client, 60)
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert (paper["csl"]["DOI"], paper["csl"]["container-title"], paper["retraction"]) == (other, "Journal of B",
                                                                                                "retracted")


async def test_replace_file_on_an_upload_forgets_the_old_files_lookup(tmp_path):
    import base64
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A", retracted=True)})
    async with started(tmp_path / "data", MockProvider(scholarly=records)) as client:
        project = await project_of(client)
        response = await client.post(f"/api/projects/{project}/materials", json={"files": [
            {"name": "a.pdf", "data": base64.b64encode(synthetic.paper_pdf("An Upload", doi=DOI)).decode()}]})
        assert response.status_code == 201
        await background_idle(client, 60)
        [paper] = (await listing(client, project))["materials"]
        assert (paper["checked_by"], paper["retraction"], paper["csl"]["container-title"]) == ("lookup", "retracted",
                                                                                               "Journal of A")
        await replace_file(client, paper, synthetic.paper_pdf("An Upload", doi="10.5555/scholia.zotero.unknown"))
        await background_idle(client, 60)
        [paper] = (await listing(client, project))["materials"]
        assert (paper["retraction"], paper["resolved_at"], paper["checked_by"]) == ("unknown", None, None)
        assert "container-title" not in paper["csl"]


async def test_replace_file_keeps_a_record_given_identifiers_lookup(tmp_path):
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A")})
    async with started(tmp_path / "data", MockProvider(scholarly=records)) as client:
        project = await project_of(client)
        await imported_references(client, project, ris(("A Referenced Paper", f"DO  - {DOI}\n")))
        await background_idle(client, 60)
        [paper] = (await listing(client, project))["materials"]
        assert paper["csl"]["container-title"] == "Journal of A" and paper["resolved_at"] is not None
        await replace_file(client, paper, synthetic.paper_pdf("A Referenced Paper", doi="10.5555/scholia.zotero.other"))
        await background_idle(client, 60)
        [paper] = (await listing(client, project))["materials"]
        assert (paper["csl"]["DOI"], paper["csl"]["container-title"]) == (DOI, "Journal of A")
        assert paper["resolved_at"] is not None


async def test_replace_file_keeps_the_researchers_edits(tmp_path):
    mock = MockZotero()
    mock.item("PDFD2222", "A Record Without Its DOI", pdf=pdf_file(tmp_path, "doi-in-text.pdf", "A Record Without Its DOI",
                                                                   doi=DOI))
    records = MockScholarly(openalex={DOI: openalex_work(DOI, "Record A", venue="Journal of A")})
    async with started(tmp_path / "data", MockProvider(zotero=mock, scholarly=records)) as client:
        project = await project_of(client)
        await imported(client, project, ["PDFD2222"])
        await background_idle(client, 60)
        [paper] = (await papers(client, project)).values()
        assert (await client.patch(f"/api/materials/{paper['id']}", json={"venue": "My Venue"})).status_code == 200
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        await replace_file(client, paper, synthetic.paper_pdf("A Record Without Its DOI", doi="10.5555/scholia.zotero.other"))
        await background_idle(client, 60)
        paper = (await papers(client, project))["users/0/items/PDFD2222"]
        assert (paper["csl"]["container-title"], paper["csl"]["DOI"], paper["checked_by"]) == ("My Venue", DOI, "researcher")


# Z13 (Harold, 2026-10-17): one checked reader for every value read from a Zotero answer


def child_of(mock, key):
    return mock.items["users/0", key]["children"][0]["data"]


IMPORT_FIELDS = [  # (what is changed, how), each a value of another type than Zotero gives
    ("child itemType", lambda m: child_of(m, KEYS[1]).__setitem__("itemType", [])),
    ("child contentType", lambda m: child_of(m, KEYS[1]).__setitem__("contentType", [])),
    ("child linkMode", lambda m: child_of(m, KEYS[1]).__setitem__("linkMode", 5)),
    ("child dateAdded", lambda m: child_of(m, KEYS[1]).__setitem__("dateAdded", 7)),
    ("child key", lambda m: child_of(m, KEYS[1]).__setitem__("key", 5)),
    ("child data", lambda m: m.items["users/0", KEYS[1]]["children"][0].__setitem__("data", "x")),
    ("item key", lambda m: m.items["users/0", KEYS[1]]["data"].__setitem__("key", 5)),
    ("item itemType", lambda m: m.items["users/0", KEYS[1]]["data"].__setitem__("itemType", None)),
    ("item deleted", lambda m: m.items["users/0", KEYS[1]]["data"].__setitem__("deleted", "yes")),
    ("item archiveID", lambda m: m.items["users/0", KEYS[1]]["data"].__setitem__("archiveID", 5)),
    ("item csljson", lambda m: m.items["users/0", KEYS[1]].__setitem__("csljson", "a record")),
    ("file URL null", lambda m: m.files.__setitem__(("users/0", KEYS[1][:7] + "Z"), "null")),
    ("file URL object", lambda m: m.files.__setitem__(("users/0", KEYS[1][:7] + "Z"), "{}")),
    ("file URL a word", lambda m: m.files.__setitem__(("users/0", KEYS[1][:7] + "Z"), "nothing")),
    # Z19: only the whole URL in the form Zotero writes is read; no URL parser mends one first
    ("file URL a broken host", lambda m: m.files.__setitem__(("users/0", KEYS[1][:7] + "Z"), "file://[broken/path.pdf")),
    ("file URL a host", lambda m: m.files.__setitem__(("users/0", KEYS[1][:7] + "Z"), "file://nas.example/share/x.pdf")),
    ("file URL a newline", lambda m: m.files.__setitem__(
        ("users/0", KEYS[1][:7] + "Z"), m.files["users/0", KEYS[1][:7] + "Z"].replace("two.pdf", "tw\no.pdf"))),
    ("file URL a trailing newline", lambda m: m.files.__setitem__(
        ("users/0", KEYS[1][:7] + "Z"), m.files["users/0", KEYS[1][:7] + "Z"] + "\n")),
    ("collection parent true", None),  # browse only: see BROWSE_FIELDS
]
IMPORT_FIELDS = [(f, c) for f, c in IMPORT_FIELDS if c]


@pytest.mark.parametrize("field, change", IMPORT_FIELDS, ids=[f for f, _ in IMPORT_FIELDS])
async def test_every_value_an_import_reads_of_another_type_fails_it(tmp_path, field, change):
    mock = library(tmp_path)
    change(mock)
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        row = await imported(client, project, KEYS[1:2])
        assert (row["status"], row["result"]["reason"]) == ("failed", "zotero_unavailable"), field
        assert await rows(client, "SELECT count(*) FROM materials") == [(0,)]


BROWSE_FIELDS = [  # (endpoint, what is changed, how)
    ("status", "group id", lambda m: setattr(m, "groups", [("1", "A Group")])),
    ("status", "group name", lambda m: setattr(m, "groups", [(1, 5)])),
    ("collections", "name", lambda m: m.collections.__setitem__("users/0", [{"key": "COL00001", "name": 5}])),
    ("collections", "parent", lambda m: m.collections.__setitem__("users/0", [{"key": "COL00001", "name": "A",
                                                                               "parent": 5}])),
    ("collections", "parent true", lambda m: m.collections.__setitem__("users/0", [{"key": "COL00001", "name": "A",
                                                                                    "parent": True}])),
    ("items", "itemType", lambda m: m.items["users/0", KEYS[0]]["data"].__setitem__("itemType", [])),
    ("items", "title", lambda m: m.items["users/0", KEYS[0]]["data"].__setitem__("title", 5)),
    ("items", "meta", lambda m: m.items["users/0", KEYS[0]].__setitem__("meta", "x")),
    ("items", "creatorSummary", lambda m: m.items["users/0", KEYS[0]]["meta"].__setitem__("creatorSummary", 5)),
    ("items", "parsedDate", lambda m: m.items["users/0", KEYS[0]]["meta"].__setitem__("parsedDate", 2024)),
]


@pytest.mark.parametrize("endpoint, field, change", BROWSE_FIELDS, ids=[f"{e} {f}" for e, f, _ in BROWSE_FIELDS])
async def test_every_value_the_browser_reads_of_another_type_fails_its_request(tmp_path, endpoint, field, change):
    mock = library(tmp_path, groups=[(4711, "A Group")])
    change(mock)
    async with started(tmp_path / "data", provider(mock)) as client:
        if endpoint == "status":
            assert (await client.get("/api/zotero/status")).json() == {"state": "error"}
        else:
            response = await client.get(f"/api/zotero/{endpoint}", params={"library": "users/0"})
            assert (response.status_code, response.json()["code"]) == (502, "zotero_unavailable"), field


async def test_optional_values_zotero_leaves_out_are_read_as_absent(tmp_path):
    mock = library(tmp_path)
    for name in ("contentType", "linkMode", "dateAdded"):  # a note child, say, has none of these
        child_of(mock, KEYS[0]).pop(name)
    mock.items["users/0", KEYS[2]]["meta"] = None  # JSON null: absent
    async with started(tmp_path / "data", provider(mock)) as client:
        project = await project_of(client)
        listed = (await client.get("/api/zotero/items", params={"library": "users/0"})).json()["items"]
        assert [i["creators"] for i in listed if i["key"] == KEYS[2]] == [None]
        row = await imported(client, project, KEYS[:1])
        assert (row["status"], row["result"]["imported"], row["result"]["pdf"]) == ("succeeded", 1, {})


# The S1-14 follow-up's reading (3), after its merge: a merge into a Zotero paper queues no lookup


async def test_a_reference_files_merge_into_a_zotero_paper_queues_no_lookup(tmp_path):
    mock = MockZotero()
    mock.item("NODO2222", "A Zotero Paper Without a DOI", year=2020)
    async with started(tmp_path / "data", provider(mock, openalex={DOI: openalex_work(DOI, "Resolved")})) as client:
        project = await project_of(client)
        await imported(client, project, ["NODO2222"])
        await imported_references(client, project, ris(("A Zotero Paper Without a DOI", f"PY  - 2020\nDO  - {DOI}\n")))
        [ask] = await merge_asks(client, project)
        assert (await answer(client, ask, "merge")).status_code == 200
        await run_finished(client, ask["run_id"])
        await background_idle(client, 30)
        [paper] = (await listing(client, project))["materials"]
        assert (paper["source"], paper["csl"]["DOI"]) == ("zotero", DOI)  # merged into the Zotero paper
        assert await rows(client, "SELECT count(*) FROM runs WHERE workflow = 'lookup'") == [(0,)]
        assert client.provider.scholarly.requests == []


async def test_a_zotero_item_type_holding_half_a_surrogate_pair_still_lists(tmp_path):
    # Design review AA: Zotero's item type (the one text field its reader does not clean) reached the items answer as
    # it came, and half a pair in it failed the list. Decoded through backend/whole_json.py, it is the replacement
    # character
    import json

    import httpx

    class Escaping(MockZotero):  # sends its JSON with escapes, as a server can send half a pair
        def _answer(self, status, body=None, total=None):
            response = super()._answer(status, None if isinstance(body, (dict, list)) else body, total)
            if not isinstance(body, (dict, list)):
                return response
            return httpx.Response(status, content=json.dumps(body).encode(),
                                  headers={**dict(response.headers), "content-type": "application/json"})

    mock = Escaping()
    mock.item("ITM00000", "Item 0", item_type="journal\ud83dArticle")
    async with started(tmp_path / "data", provider(mock)) as client:
        response = await client.get("/api/zotero/items", params={"library": "users/0"})
        assert response.status_code == 200, response.text
        assert [item["type"] for item in response.json()["items"]] == ["journal\ufffdArticle"]
