"""Where a full backup or a project export may go: outside the data folder, told by identity however the folder is
spelled, and outside any other folder that holds a file named scholia.sqlite3 (another data folder). Inside one, the
app's own clean-up (a launch, a restore, Delete everywhere, a project's deletion) would remove the file after the app
said it was saved. What the check cannot read is refused, never admitted, and the run checks again once it holds the
backups lock."""

import asyncio
import errno
import json
import os
import unicodedata
import zipfile
from pathlib import Path

import pytest

from backend import backups
from backend.db import DB_NAME, Database, new_id
from backend.db.database import STAGING
from scholia_app import run_finished, started

IN_DATA, IN_OTHER = "destination_in_data_folder", "destination_in_other_data_folder"
UNREADABLE = "destination_not_writable"

WHY_NONE = {
    "case": "the temporary folder's volume is case-sensitive, so another case names another folder",
    "unicode": "the temporary folder's volume tells Unicode normalization forms apart",
    "firmlink": "no /System/Volumes/Data firmlink leads to the temporary folder (macOS 10.15 or later, data volume)",
    "volfs": "no /.vol path names the temporary folder (macOS volfs)",
}


def respelled(path, how):
    """path spelled another way that names the same folder on this machine, or None: its name in another case (on a
    case-insensitive volume), its text in Unicode's decomposed form (on a normalization-insensitive one), through
    macOS's /System/Volumes/Data firmlink, or by device and inode under /.vol."""
    path = Path(path)
    if how == "case":
        other = path.with_name(path.name.swapcase())
    elif how == "unicode":
        other = Path(unicodedata.normalize("NFD", str(path)))
    elif how == "firmlink":
        other = Path("/System/Volumes/Data" + str(path.resolve()))
    else:
        info = os.stat(path)
        other = Path(f"/.vol/{info.st_dev}/{info.st_ino}")
    try:
        return other if str(other) != str(path) and os.path.samefile(other, path) else None
    except OSError:
        return None


def missing(reason):
    """A spelling this machine lacks: skipped here, a failure on CI, whose macOS runners have every one."""
    (pytest.fail if os.environ.get("CI") else pytest.skip)(reason)


def spelled(path, how):
    other = respelled(path, how)
    if other is None:
        missing(WHY_NONE[how])
    return other


def any_spelling(path):
    """path in another case, else through the firmlink: a spelling the text of path does not show as path."""
    other = respelled(path, "case") or respelled(path, "firmlink")
    if other is None:
        missing(f"{WHY_NONE['case']}; {WHY_NONE['firmlink']}")
    return other


# The check alone


def answer(text, data_dir):
    """The check's answer for text: None when it admits it, else its refusal's code, always a 400. Anything else it
    raises escapes and fails the test (the endpoint would answer 500)."""
    try:
        backups._destination(str(text), data_dir)
    except backups.BackupError as error:
        assert error.status == 400, (error.status, error.code)
        return error.code
    return None


GENERATION = "20260101T000000000000Z"
INSIDE = ("", "backups", f"backups/{STAGING}", f"backups/daily/{GENERATION}", f"backups/weekly/{GENERATION}",
          "backups/damaged", "content", "projects/{project}", "projects/{project}/a/b/c")


def a_data_folder(path, database=True):
    """A data folder with the folders the app empties or removes from: its staging folder, automatic backups (each
    holding a file named scholia.sqlite3, as one does), the copies a restore set aside, the content store, a project's
    folder and a folder deep inside it. database: its own scholia.sqlite3 at its top. Returns INSIDE's paths in it."""
    path.mkdir(parents=True, exist_ok=True)
    if database:
        Database(path).close()
    project = new_id()
    inside = [relative.format(project=project) for relative in INSIDE]
    for relative in inside:
        (path / relative).mkdir(parents=True, exist_ok=True)
    for kind in ("daily", "weekly"):
        (path / "backups" / kind / GENERATION / DB_NAME).write_bytes(b"")
    return inside


SPELLINGS = {"case": IN_DATA, "case_above": IN_DATA, "unicode": IN_DATA, "firmlink": IN_DATA, "record": IN_DATA,
             "other": IN_OTHER, "other_case": IN_OTHER}


@pytest.mark.parametrize("how", SPELLINGS)
@pytest.mark.parametrize("target", range(len(INSIDE)),
                         ids=[relative.replace("{project}", "<id>") or "itself" for relative in INSIDE])
def test_no_spelling_of_a_folder_inside_a_data_folder_passes_the_destination_check(tmp_path, how, target):
    data = tmp_path / ("données" if how == "unicode" else "data")
    relative, data_dir = a_data_folder(data)[target], data
    if how in ("other", "other_case"):  # another Scholia data folder, as its canonical path names it, or not
        other = tmp_path / "other"
        relative = a_data_folder(other)[target]
        destination = (spelled(other, "case") if how == "other_case" else other) / relative
    elif how == "record":  # the data folder recorded in another case; the destination as the folder dialog gives it
        destination, data_dir = data / relative, spelled(data, "case")
    elif how == "case_above":  # a folder above the data folder in another case
        destination = spelled(tmp_path, "case") / data.name / relative
    else:
        destination = spelled(data, how) / relative
    assert os.path.isdir(destination)
    assert answer(destination, data_dir) == SPELLINGS[how]


def test_this_data_folder_without_its_database_file_is_still_refused_in_another_spelling(tmp_path):
    data = tmp_path / "data"
    inside = a_data_folder(data, database=False)
    assert not (data / DB_NAME).exists()
    for relative in ("", f"backups/{STAGING}", inside[-1]):
        assert answer(any_spelling(data) / relative, data) == IN_DATA, relative


def test_a_folder_at_or_below_a_file_named_scholia_sqlite3_is_refused_as_another_data_folder(tmp_path):
    data, disk = tmp_path / "data", tmp_path / "usb"
    a_data_folder(data)
    (disk / "Scholia backups" / "2026").mkdir(parents=True)
    (disk / DB_NAME).write_bytes(b"")  # a copy, an empty file or another program's: the rule knows the name only
    assert answer(disk, data) == IN_OTHER
    assert answer(disk / "Scholia backups" / "2026", data) == IN_OTHER


def test_what_the_rule_for_other_data_folders_cannot_see_is_admitted(tmp_path):
    data, fresh, named = tmp_path / "data", tmp_path / "fresh", tmp_path / "named"
    a_data_folder(data)
    (fresh / "backups" / STAGING).mkdir(parents=True)  # a data folder chosen and never opened: no database yet
    (named / DB_NAME / "sub").mkdir(parents=True)  # a folder merely named like the database
    assert answer(fresh / "backups" / STAGING, data) is None
    assert answer(named / DB_NAME / "sub", data) is None


def failing(monkeypatch, name, fails, code=errno.EACCES):
    """os.<name> raising OSError code (PermissionError by default) for each path fails(path) is true for; every other
    call as it was."""
    real = getattr(os, name)

    def call(path, *args, **kwargs):
        if fails(os.fspath(path)):
            raise OSError(code, os.strerror(code), os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, name, call)


@pytest.mark.parametrize("where", ["a folder above", "the data folder", "the database's name"])
def test_a_check_that_cannot_stat_refuses_an_otherwise_admissible_folder(tmp_path, monkeypatch, where):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    a_data_folder(data)
    outside.mkdir()
    assert answer(outside, data) is None
    above = tmp_path.resolve()  # the folder above the destination, as the check walks its resolved path
    failing(monkeypatch, "stat", {"a folder above": lambda path: path == str(above),
                                  "the data folder": lambda path: path == str(data),
                                  "the database's name": lambda path: os.path.basename(path) == DB_NAME}[where])
    assert answer(outside, data) == UNREADABLE


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT], ids=["ENOSPC", "EDQUOT"])
def test_a_full_disks_errno_inside_the_check_is_its_own_refusal_not_disk_full(tmp_path, monkeypatch, code):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    a_data_folder(data)
    outside.mkdir()
    above = tmp_path.resolve()
    failing(monkeypatch, "stat", lambda path: path == str(above), code)  # injected: no stat is known to give these
    assert answer(outside, data) == UNREADABLE


def test_a_folder_above_reporting_the_data_folders_inode_on_another_device_is_admitted(tmp_path, monkeypatch):
    """Injected stat results: inode numbers repeat across volumes, so only device and inode together are the data
    folder."""
    data, outside = tmp_path / "data", tmp_path / "chosen"
    a_data_folder(data)
    outside.mkdir()
    above, real = tmp_path.resolve(), os.stat
    own = real(data)

    def stat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if os.fspath(path) != str(above):
            return info
        fields = list(info)
        fields[1], fields[2] = own.st_ino, own.st_dev + 1  # st_ino, st_dev
        return os.stat_result(fields)

    monkeypatch.setattr(os, "stat", stat)
    assert os.stat(above).st_ino == own.st_ino and os.stat(above).st_dev != own.st_dev
    assert answer(outside, data) is None


def test_a_link_on_the_way_that_cannot_be_read_refuses(tmp_path, monkeypatch):
    data = tmp_path / "data"
    staging = data / a_data_folder(data)[2]
    link = tmp_path.resolve() / "in"
    link.symlink_to(staging)
    failing(monkeypatch, "readlink", lambda path: path == str(link))
    assert answer(link, data) == UNREADABLE  # never left unresolved, where no folder above it is the data folder


def test_a_destination_the_check_cannot_reach_is_refused_and_one_not_there_answers_as_before(tmp_path):
    data, locked = tmp_path / "data", tmp_path / "locked"
    a_data_folder(data)
    (locked / "inner").mkdir(parents=True)
    os.chmod(locked, 0)
    try:
        assert answer(locked / "inner", data) == UNREADABLE
    finally:
        os.chmod(locked, 0o700)
    assert answer(tmp_path / ("a" * 300), data) == UNREADABLE  # a name longer than the file system takes
    assert answer("chosen", data) == "invalid_destination"
    assert answer(tmp_path / "nowhere", data) == "destination_not_found"
    assert answer(f"{tmp_path}\0x", data) == "destination_not_found"


def test_a_truly_different_folder_is_admitted_and_what_is_refused_today_stays_refused(tmp_path):
    data, outside, elsewhere = tmp_path / "data", tmp_path / "chosen", tmp_path / "elsewhere"
    staging = data / a_data_folder(data)[2]
    outside.mkdir()
    elsewhere.mkdir()
    (tmp_path / "data-exports").mkdir()  # its name begins with the data folder's
    (tmp_path / "to-outside").symlink_to(outside)
    (data / "out").symlink_to(elsewhere)  # a link inside the data folder that leads out
    (tmp_path / "in").symlink_to(staging)  # a link outside that leads in
    admitted = [outside, tmp_path, tmp_path / "data-exports", tmp_path / "to-outside", data / "out",
                respelled(outside, "firmlink")]
    refused = [staging, tmp_path / "in", data / "BACKUPS" / STAGING]
    if str(tmp_path.resolve()).startswith("/private/"):  # /var and /tmp lead to /private on macOS
        refused.append(Path(str(tmp_path.resolve())[len("/private"):]) / "data" / "backups" / STAGING)
    assert {str(path): answer(path, data) for path in admitted if path is not None} == {
        str(path): None for path in admitted if path is not None}
    assert {str(path): answer(path, data) for path in refused if os.path.isdir(path)} == {
        str(path): IN_DATA for path in refused if os.path.isdir(path)}


# Through the app's own requests


async def archive_audit(client):
    return await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
        "SELECT data FROM audit_log WHERE event IN ('full_backup', 'project_export') ORDER BY seq").fetchall())


async def archive_into(client, archive, destination, project=None):
    """Ask for a full backup, or an export of project (a new one when None), into destination. The refusal as
    (status, code), with nothing recorded as going there, or the file its finished run says it saved."""
    if archive == "full_backup":
        path = "/api/backups/full"
    else:
        project = project or (await client.post("/api/projects", json={"name": "Thesis"})).json()["id"]
        path = f"/api/projects/{project}/export"
    response = await client.post(path, json={"destination": str(destination)})
    if response.status_code != 202:
        assert not any(json.loads(data)["file"].startswith(str(destination)) for (data,) in await archive_audit(client))
        return response.status_code, response.json()["code"]
    run = await run_finished(client, response.json()["run_id"])
    assert run["status"] == "succeeded", run
    return Path(run["result"]["file"])


def listing(folder):
    return sorted(path.name for path in folder.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("archive", ["full_backup", "project_export"])
@pytest.mark.parametrize("how", ["case", "record", "firmlink", "other"])
async def test_a_backup_or_export_into_a_staging_folder_a_launch_empties_is_refused(tmp_path, archive, how):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    outside.mkdir()
    owner = tmp_path / "other" if how == "other" else data  # the data folder whose next launch empties that folder
    if how == "other":
        async with started(owner) as client:  # a full backup leaves its staging folder there
            assert isinstance(await archive_into(client, "full_backup", outside), Path)
    launched = data
    if how == "record":  # the data folder recorded in another case than the folder dialog gives
        data.mkdir()
        launched = spelled(data, "case")
    async with started(launched) as client:
        assert isinstance(await archive_into(client, "full_backup", outside), Path)  # leaves backups/.staging
        staging = owner / "backups" / STAGING
        if how == "case":
            destination = spelled(data, "case") / "backups" / STAGING
        elif how == "firmlink":
            destination = spelled(staging, "firmlink")
        else:  # as the folder dialog gives it: in a data folder recorded in another case, or in another one
            destination = staging
        before = listing(staging)
        assert await archive_into(client, archive, destination) == (400, IN_OTHER if how == "other" else IN_DATA)
        assert listing(staging) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", ["staging", "daily", "project"])
async def test_an_export_into_a_folder_the_apps_clean_up_removes_is_refused(tmp_path, folder):
    """A committed restore and Delete everywhere empty the staging folder; Delete everywhere and retention remove an
    automatic backup's folder; deleting a project, or a committed restore, removes a project's folder."""
    data, outside = tmp_path / "data", tmp_path / "chosen"
    outside.mkdir()
    async with started(data) as client:
        assert isinstance(await archive_into(client, "full_backup", outside), Path)  # leaves backups/.staging
        kept = (await client.post("/api/projects", json={"name": "Kept"})).json()["id"]
        other = (await client.post("/api/projects", json={"name": "Other"})).json()["id"]
        generation = (await client.post("/api/backups")).json()["id"]  # an automatic backup: backups/daily/<stamp>
        target = {"staging": data / "backups" / STAGING, "daily": data / "backups" / generation,
                  "project": data / "projects" / other}[folder]
        before = listing(target)
        destination = any_spelling(data) / target.relative_to(data)
        assert await archive_into(client, "project_export", destination, kept) == (400, IN_DATA)
        assert listing(target) == before


@pytest.mark.asyncio
async def test_what_the_check_cannot_read_is_a_400_at_the_request_never_a_500_nor_an_admission(tmp_path):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    outside.mkdir()
    async with started(data) as client:
        assert isinstance(await archive_into(client, "full_backup", outside), Path)  # leaves backups/.staging
        staging = data / "backups" / STAGING
        for destination in (spelled(staging, "volfs"), spelled(outside, "volfs"), "/" + "a" * 3999):
            assert await archive_into(client, "full_backup", destination) == (400, UNREADABLE), destination
        assert listing(staging) == []


@pytest.mark.asyncio
async def test_an_unzipped_full_backup_is_refused_as_another_data_folder_and_an_unzipped_export_admitted(tmp_path):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    outside.mkdir()
    async with started(data) as client:
        unzipped = {}
        for archive in ("full_backup", "project_export"):
            with zipfile.ZipFile(await archive_into(client, archive, outside)) as file:
                file.extractall(unzipped.setdefault(archive, outside / f"unzipped-{archive}"))
        (unzipped["full_backup"] / "notes").mkdir()
        assert (unzipped["full_backup"] / DB_NAME).is_file()
        assert await archive_into(client, "full_backup", unzipped["full_backup"]) == (400, IN_OTHER)  # its cost
        assert answer(unzipped["full_backup"] / "notes", data) == IN_OTHER
        assert answer(unzipped["project_export"], data) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change, code", [("a link to the data folder", IN_DATA), ("gone", "destination_not_found"),
                                          ("a closed data folder", IN_OTHER)])
async def test_a_folder_changed_while_its_run_waits_fails_the_run_before_anything_is_written(tmp_path, change, code):
    data, outside, tree = tmp_path / "data", tmp_path / "outside", tmp_path / "tree"
    chosen = tree / "backups" / STAGING  # an ordinary folder, admitted: no data folder holds it yet
    outside.mkdir()
    chosen.mkdir(parents=True)
    async with started(data) as client:
        assert isinstance(await archive_into(client, "full_backup", outside), Path)  # leaves backups/.staging
        audited = await archive_audit(client)
        async with client.state["backups_lock"]:  # another archive is being written: this one waits
            response = await client.post("/api/backups/full", json={"destination": str(chosen)})
            assert response.status_code == 202, response.text
            os.rename(tree, tmp_path / "tree-moved")
            if change == "a link to the data folder":
                tree.symlink_to(data)  # the admitted path now leads into its staging folder
            elif change == "a closed data folder":  # put where the tree was, its staging at the admitted path
                await asyncio.to_thread(lambda: Database(tree).close())
                chosen.mkdir(parents=True)
        run = await run_finished(client, response.json()["run_id"])
        assert (run["status"], run["result"]["reason"]) == ("failed", code)
        assert await archive_audit(client) == audited  # refused before the attempt is recorded
    assert listing(data / "backups" / STAGING) == [] and listing(tmp_path / "tree-moved" / "backups" / STAGING) == []
    assert not chosen.is_dir() or listing(chosen) == []
