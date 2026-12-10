"""Where a full backup or a project export may go: outside the data folder, told by identity however the folder is
spelled or reached, and outside any other folder that holds an entry named scholia.sqlite3 (another data folder).
Inside one, the app's own clean-up (a launch, a restore, Delete everywhere, a project's deletion) would remove the file
after the app said it was saved. What the check cannot read, or what changes while it looks, is refused, never
admitted, and the run checks again once it holds the backups lock."""

import asyncio
import errno
import json
import logging
import os
import shutil
import time
import unicodedata
import zipfile
from pathlib import Path

import pytest

from backend import backups
from backend.db import DB_NAME, Database, new_id
from backend.db.database import STAGING
from scholia_app import run_finished, started

IN_DATA, IN_OTHER = "destination_in_data_folder", "destination_in_other_data_folder"
UNREADABLE, NOT_FOUND = "destination_not_writable", "destination_not_found"

WHY_NONE = {
    "case": "the temporary folder's volume is case-sensitive, so another case names another folder",
    "unicode": "the temporary folder's volume tells Unicode normalization forms apart",
    "firmlink": "no /System/Volumes/Data firmlink leads to the temporary folder (macOS 10.15 or later, data volume)",
    "volfs": "no /.vol path names the temporary folder (macOS volfs)",
    "private": "the temporary folder is not under /private, so /var does not lead to it",
    "dotdot": "/System/Volumes/Data/Users/.. does not lead to / here (macOS 10.15 or later)",
}


def respelled(path, how):
    """path spelled another way that names the same folder on this machine, or None: its name in another case (on a
    case-insensitive volume), its text in Unicode's decomposed form (on a normalization-insensitive one), through
    macOS's /System/Volumes/Data firmlink, by device and inode under /.vol, or without /private."""
    path = Path(path)
    if how == "case":
        other = path.with_name(path.name.swapcase())
    elif how == "unicode":
        other = Path(unicodedata.normalize("NFD", str(path)))
    elif how == "firmlink":
        other = Path("/System/Volumes/Data" + str(path.resolve()))
    elif how == "volfs":
        info = os.stat(path)
        other = Path(f"/.vol/{info.st_dev}/{info.st_ino}")
    else:
        resolved = str(path.resolve())
        other = Path(resolved[len("/private"):] if resolved.startswith("/private/") else resolved)
    try:
        return other if str(other) not in (str(path), str(path.resolve())) and os.path.samefile(other, path) else None
    except OSError:
        return None


def missing(reason):
    """What this machine lacks for a case: skipped here, a failure on CI, whose macOS runners have every one."""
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


@pytest.fixture(autouse=True)
def nothing_named_like_the_database_above_the_temporary_folder(tmp_path):
    """Each admission here assumes no folder above pytest's temporary folder holds what the check takes for another
    data folder's mark: an entry named scholia.sqlite3 that is not a folder (a folder of that name marks nothing)."""
    above = [str(folder) for folder in {*tmp_path.parents, *tmp_path.resolve().parents}
             if os.path.lexists(folder / DB_NAME) and not os.path.isdir(folder / DB_NAME)
             or os.path.islink(folder / DB_NAME)]
    if above:
        pytest.fail(f"a folder above the temporary folder holds an entry named {DB_NAME}, which these tests cannot "
                    f"tell from another data folder: {above}")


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


def logged(caplog, kind, code):
    """The one line the check logged for an error it met: its kind and errno, never a path nor a traceback."""
    records = [record for record in caplog.records if record.name == "backend.backups"]
    assert [record.getMessage() for record in records] == [f"a destination could not be checked ({kind}, errno {code})"]
    assert all(record.exc_info is None and record.exc_text is None and record.stack_info is None for record in records)
    assert all("/" not in record.getMessage() and "/" not in str(record.args) for record in records)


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


def test_a_folder_reached_through_a_link_inside_the_data_folder_is_refused(tmp_path):
    """The data folder's projects folder moved away and linked there while the app runs: a project's folder named
    through the link resolves outside, but deleting that project would remove what is in it through the link."""
    data, elsewhere = tmp_path / "data", tmp_path / "ProjectFiles"
    project = Path(a_data_folder(data)[7]).name
    (data / "projects").rename(elsewhere)
    (data / "projects").symlink_to(elsewhere)
    assert answer(data / "projects" / project, data) == IN_DATA
    assert answer(data / "projects" / project / "a" / "b", data) == IN_DATA
    assert answer(elsewhere / project, data) is None  # named by its own path: the stated limit


def test_a_path_typed_through_the_data_folder_and_out_by_dotdot_is_refused_though_it_ends_outside(tmp_path):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    a_data_folder(data)
    outside.mkdir()
    assert answer(f"{data}/../chosen", data) == IN_DATA  # pinned as it is: the path as given passes through it
    assert answer(f"{tmp_path}/elsewhere/../chosen", data) == NOT_FOUND  # as before: a step that is not there


@pytest.mark.parametrize("kind", ["a file", "a link to a file", "a link to a folder", "a dangling link", "a FIFO"])
def test_any_entry_named_scholia_sqlite3_but_a_folder_marks_another_data_folder(tmp_path, kind):
    data, disk, target = tmp_path / "data", tmp_path / "usb", tmp_path / "target"
    a_data_folder(data)
    (disk / "Scholia backups" / "2026").mkdir(parents=True)
    target.mkdir()
    (target / "file").write_bytes(b"")
    entry = disk / DB_NAME  # a copy, an empty file, another program's, or not a file: looked up without following it
    {"a file": lambda: entry.write_bytes(b""), "a link to a file": lambda: entry.symlink_to(target / "file"),
     "a link to a folder": lambda: entry.symlink_to(target),
     "a dangling link": lambda: entry.symlink_to(tmp_path / "nowhere"), "a FIFO": lambda: os.mkfifo(entry)}[kind]()
    assert answer(disk, data) == IN_OTHER
    assert answer(disk / "Scholia backups" / "2026", data) == IN_OTHER


def test_what_the_rule_for_other_data_folders_cannot_see_is_admitted(tmp_path):
    data, fresh, named = tmp_path / "data", tmp_path / "fresh", tmp_path / "named"
    a_data_folder(data)
    (fresh / "backups" / STAGING).mkdir(parents=True)  # a data folder chosen and never opened: no database yet
    (named / DB_NAME / "sub").mkdir(parents=True)  # a folder named like the database marks nothing
    assert answer(fresh / "backups" / STAGING, data) is None
    assert answer(named / DB_NAME / "sub", data) is None


def failing(monkeypatch, name, fails, code=errno.EACCES, once=False):
    """os.<name> raising OSError code (PermissionError by default) for each path fails(path) is true for (once: only
    the first such call); every other call as it was."""
    real, failed = getattr(os, name), []

    def call(path, *args, **kwargs):
        if fails(os.fspath(path)) and not (once and failed):
            failed.append(path)
            raise OSError(code, os.strerror(code), os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, name, call)


@pytest.mark.parametrize("where", ["a folder above", "the data folder", "the database's name"])
def test_a_check_that_cannot_stat_refuses_an_otherwise_admissible_folder(tmp_path, monkeypatch, caplog, where):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    a_data_folder(data)
    outside.mkdir()
    assert answer(outside, data) is None
    above = tmp_path.resolve()  # the folder above the destination, as the check walks its resolved path
    name, fails = {"a folder above": ("stat", lambda path: path == str(above)),
                   "the data folder": ("stat", lambda path: path == str(data)),
                   "the database's name": ("lstat", lambda path: os.path.basename(path) == DB_NAME)}[where]
    failing(monkeypatch, name, fails)
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        assert answer(outside, data) == UNREADABLE
    logged(caplog, "PermissionError", errno.EACCES)


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT], ids=["ENOSPC", "EDQUOT"])
def test_a_full_disks_errno_inside_the_check_is_its_own_refusal_not_disk_full(tmp_path, monkeypatch, caplog, code):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    a_data_folder(data)
    outside.mkdir()
    above = tmp_path.resolve()
    failing(monkeypatch, "stat", lambda path: path == str(above), code)  # injected: no stat is known to give these
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        assert answer(outside, data) == UNREADABLE
    logged(caplog, "OSError", code)


@pytest.mark.parametrize("code", [errno.ELOOP, errno.EBADF], ids=["ELOOP", "EBADF"])
def test_an_error_at_the_first_look_other_than_not_there_is_refused_as_unreadable(tmp_path, monkeypatch, caplog,
                                                                                  code):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    a_data_folder(data)
    outside.mkdir()
    failing(monkeypatch, "stat", lambda path: path == str(outside), code, once=True)  # the first look only
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        assert answer(outside, data) == UNREADABLE
    logged(caplog, "OSError", code)


def test_a_path_through_more_links_than_the_system_follows_is_refused_as_unreadable(tmp_path, caplog):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    a_data_folder(data)
    outside.mkdir()
    (tmp_path / "l").symlink_to(".")  # each step through it is one more link followed
    looping = Path(str(tmp_path / "l") + "/l" * 40) / "chosen"
    try:
        os.stat(looping)
        pytest.fail("40 links on the way do not make this system's stat fail with ELOOP")
    except OSError as error:
        if error.errno != errno.ELOOP:
            pytest.fail(f"40 links on the way gave errno {error.errno} here, not ELOOP")
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        assert answer(looping, data) == UNREADABLE
    logged(caplog, "OSError", errno.ELOOP)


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


def test_a_link_on_the_way_that_cannot_be_read_refuses(tmp_path, monkeypatch, caplog):
    data = tmp_path / "data"
    staging = data / a_data_folder(data)[2]
    link = tmp_path.resolve() / "in"
    link.symlink_to(staging)
    failing(monkeypatch, "readlink", lambda path: path == str(link))
    with caplog.at_level(logging.WARNING, logger="backend.backups"):
        assert answer(link, data) == UNREADABLE  # never left unresolved, where no folder above it is the data folder
    logged(caplog, "PermissionError", errno.EACCES)


def changing(monkeypatch, change):
    """change() run once, after the identity pass and before the first lookup of the database's name."""
    real, done = backups._holds_database, []

    def holds(folder):
        if not done:
            done.append(change())
        return real(folder)

    monkeypatch.setattr(backups, "_holds_database", holds)


def test_a_folder_that_becomes_a_link_into_the_staging_folder_during_the_check_is_refused(tmp_path, monkeypatch):
    data, chosen = tmp_path / "data", tmp_path / "chosen"
    staging = data / a_data_folder(data)[2]
    chosen.mkdir()

    def into_staging():
        chosen.rename(tmp_path / "chosen-moved")
        chosen.symlink_to(staging)

    changing(monkeypatch, into_staging)
    assert answer(chosen, data) == UNREADABLE


def test_a_folder_moved_into_the_staging_folder_during_the_check_and_still_named_by_its_link_is_refused(
        tmp_path, monkeypatch):
    """The same folder (same device and inode) at the end, but no longer where the check walked."""
    data, chosen, link = tmp_path / "data", tmp_path / "a" / "chosen", tmp_path / "link"
    staging = data / a_data_folder(data)[2]
    chosen.mkdir(parents=True)
    link.symlink_to(chosen)

    def moved():
        chosen.rename(staging / "chosen")
        link.unlink()
        link.symlink_to(staging / "chosen")

    changing(monkeypatch, moved)
    assert answer(link, data) == UNREADABLE


def test_a_destination_whose_folder_above_vanishes_during_the_check_is_refused_as_not_there(tmp_path, monkeypatch):
    data, chosen = tmp_path / "data", tmp_path / "parent" / "chosen"
    a_data_folder(data)
    chosen.mkdir(parents=True)
    changing(monkeypatch, lambda: shutil.rmtree(chosen.parent))
    assert answer(chosen, data) == NOT_FOUND


def test_a_destination_the_check_cannot_reach_is_refused_and_one_not_there_answers_as_before(tmp_path, caplog):
    data, locked = tmp_path / "data", tmp_path / "locked"
    a_data_folder(data)
    (locked / "inner").mkdir(parents=True)
    long_name = tmp_path / ("a" * 300)
    if os.pathconf(tmp_path, "PC_NAME_MAX") >= 300:
        pytest.fail("a name of 300 bytes fits this volume, so it cannot stand for one that is too long")
    os.chmod(locked, 0)
    try:
        if os.access(locked / "inner", os.F_OK):
            pytest.fail("mode 000 does not stop this account reaching a folder inside (run as root?)")
        with caplog.at_level(logging.WARNING, logger="backend.backups"):
            assert answer(locked / "inner", data) == UNREADABLE
        logged(caplog, "PermissionError", errno.EACCES)
    finally:
        os.chmod(locked, 0o700)
    assert answer(long_name, data) == UNREADABLE  # a name longer than the file system takes
    assert answer("chosen", data) == "invalid_destination"
    assert answer(tmp_path / "nowhere", data) == NOT_FOUND
    assert answer(f"{tmp_path}\0x", data) == NOT_FOUND
    (tmp_path / "a-file").write_bytes(b"")
    assert answer(tmp_path / "a-file", data) == NOT_FOUND


def test_a_truly_different_folder_is_admitted_and_what_is_refused_today_stays_refused(tmp_path):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    staging = data / a_data_folder(data)[2]
    outside.mkdir()
    (tmp_path / "data-exports").mkdir()  # its name begins with the data folder's
    (tmp_path / "to-outside").symlink_to(outside)
    (tmp_path / "in").symlink_to(staging)  # a link outside that leads in
    admitted = [outside, tmp_path, tmp_path / "data-exports", tmp_path / "to-outside"]
    assert {str(path): answer(path, data) for path in admitted} == {str(path): None for path in admitted}
    assert {str(path): answer(path, data) for path in (staging, tmp_path / "in")} == {
        str(staging): IN_DATA, str(tmp_path / "in"): IN_DATA}


@pytest.mark.parametrize("how, code", [("firmlink of outside", None), ("case below the data folder", IN_DATA),
                                       ("without /private", IN_DATA)])
def test_spellings_that_are_kept_as_they_were(tmp_path, how, code):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    staging = data / a_data_folder(data)[2]
    outside.mkdir()
    destination = {"firmlink of outside": lambda: spelled(outside, "firmlink"),
                   "case below the data folder": lambda: spelled(data / "backups", "case") / STAGING,
                   "without /private": lambda: spelled(staging, "private")}[how]()
    assert answer(destination, data) == code


FIRMLINK_DOTDOT = "/System/Volumes/Data/Users/.."


@pytest.mark.parametrize("after", ["", "/System", "/usr", "/System/Volumes/Data{outside}"])
def test_a_firmlink_followed_by_dotdot_naming_another_folder_than_the_system_reaches_is_refused(tmp_path, after):
    """The system takes /System/Volumes/Data/Users/.. as /, the text's resolution as /System/Volumes/Data: where the
    two name different folders (or the text's is not there), the check refuses rather than take the other folder."""
    outside, data = tmp_path / "chosen", tmp_path / "data"
    a_data_folder(data)
    outside.mkdir()
    if not (os.path.isdir(FIRMLINK_DOTDOT) and os.path.samefile(FIRMLINK_DOTDOT, "/")):
        missing(WHY_NONE["dotdot"])
    typed = FIRMLINK_DOTDOT + after.format(outside=outside.resolve())
    assert os.path.isdir(typed)
    assert answer(typed, data) == UNREADABLE


def test_a_firmlink_followed_by_dotdot_naming_the_same_folder_both_ways_is_admitted(tmp_path):
    outside, data = tmp_path / "chosen", tmp_path / "data"
    a_data_folder(data)
    outside.mkdir()
    if not (os.path.isdir(FIRMLINK_DOTDOT) and os.path.samefile(FIRMLINK_DOTDOT, "/")):
        missing(WHY_NONE["dotdot"])
    typed = FIRMLINK_DOTDOT + str(outside.resolve())  # /private is a firmlink too: one folder either way
    if not os.path.isdir("/System/Volumes/Data" + str(outside.resolve())):
        missing(WHY_NONE["firmlink"])
    assert os.path.samefile(typed, outside)
    assert answer(typed, data) is None


# Through the app's own requests


async def archive_audit(client):
    return await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
        "SELECT data FROM audit_log WHERE event IN ('full_backup', 'project_export') ORDER BY seq").fetchall())


async def archive_into(client, archive, destination, project=None):
    """Ask for a full backup, or an export of project (a new one when None), into destination. The refusal as
    (status, code), with no archive recorded at all, or the file its finished run says it saved, which is there."""
    if archive == "full_backup":
        path = "/api/backups/full"
    else:
        project = project or (await client.post("/api/projects", json={"name": "Thesis"})).json()["id"]
        path = f"/api/projects/{project}/export"
    audited = await archive_audit(client)
    response = await client.post(path, json={"destination": str(destination)})
    if response.status_code != 202:
        assert await archive_audit(client) == audited
        return response.status_code, response.json()["code"]
    run = await run_finished(client, response.json()["run_id"])
    assert run["status"] == "succeeded", run
    file = Path(run["result"]["file"])
    assert file.is_file(), file
    return file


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
async def test_an_export_into_a_project_folder_reached_through_a_link_in_the_data_folder_is_refused(tmp_path):
    """Its projects folder moved away and linked while the app runs; deleting the project would remove the export."""
    data, elsewhere = tmp_path / "data", tmp_path / "ProjectFiles"
    async with started(data) as client:
        kept = (await client.post("/api/projects", json={"name": "Kept"})).json()["id"]
        doomed = (await client.post("/api/projects", json={"name": "Doomed"})).json()["id"]
        (data / "projects").rename(elsewhere)
        (data / "projects").symlink_to(elsewhere)
        before = listing(elsewhere / doomed)
        assert await archive_into(client, "project_export", data / "projects" / doomed, kept) == (400, IN_DATA)
        assert listing(elsewhere / doomed) == before


@pytest.mark.asyncio
async def test_what_the_check_cannot_read_is_a_400_at_the_request_never_a_500_nor_an_admission(tmp_path):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    outside.mkdir()
    async with started(data) as client:
        assert isinstance(await archive_into(client, "full_backup", outside), Path)
        assert await archive_into(client, "full_backup", "/" + "a" * 3999) == (400, UNREADABLE)


@pytest.mark.asyncio
async def test_a_vol_spelling_inside_or_outside_is_refused_as_unreadable_where_an_outside_one_was_admitted(tmp_path):
    """Pinned as it is: /.vol/<device> cannot be walked, so the check cannot tell where such a path is. No folder
    dialog gives one. Before this check an outside folder by /.vol was admitted."""
    data, outside = tmp_path / "data", tmp_path / "chosen"
    outside.mkdir()
    async with started(data) as client:
        assert isinstance(await archive_into(client, "full_backup", outside), Path)  # leaves backups/.staging
        staging = data / "backups" / STAGING
        for destination in (spelled(staging, "volfs"), spelled(outside, "volfs")):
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


class SignalledLock(asyncio.Lock):
    """The backups lock, which says when something waits for it."""

    def __init__(self):
        super().__init__()
        self.waited = asyncio.Event()

    async def acquire(self):
        if self.locked():
            self.waited.set()
        return await super().acquire()


@pytest.mark.asyncio
@pytest.mark.parametrize("archive", ["full_backup", "project_export"])
@pytest.mark.parametrize("change, code", [("a link to the data folder", IN_DATA), ("gone", NOT_FOUND),
                                          ("a closed data folder", IN_OTHER), ("a link to another folder", None)])
async def test_a_folder_changed_while_its_run_waits_is_checked_again_before_anything_is_written(
        tmp_path, monkeypatch, archive, change, code):
    data, outside, tree, another = tmp_path / "data", tmp_path / "outside", tmp_path / "tree", tmp_path / "another"
    chosen = tree / "backups" / STAGING  # an ordinary folder, admitted: no data folder holds it yet
    outside.mkdir()
    chosen.mkdir(parents=True)
    (another / "backups" / STAGING).mkdir(parents=True)
    written, write = [], backups._write_zip

    def writer(destination, *args, **kwargs):
        written.append(Path(destination))
        return write(destination, *args, **kwargs)

    monkeypatch.setattr(backups, "_write_zip", writer)
    async with started(data) as client:
        assert isinstance(await archive_into(client, "full_backup", outside), Path)  # leaves backups/.staging
        if archive == "full_backup":
            path = "/api/backups/full"
        else:
            path = f"/api/projects/{(await client.post('/api/projects', json={'name': 'Thesis'})).json()['id']}/export"
        written.clear()
        lock = client.state["backups_lock"] = SignalledLock()
        audited = await archive_audit(client)
        async with lock:  # another archive is being written: this one waits
            response = await client.post(path, json={"destination": str(chosen)})
            assert response.status_code == 202, response.text
            await asyncio.wait_for(lock.waited.wait(), 10)  # the run is at the lock: only now does the folder change
            os.rename(tree, tmp_path / "tree-moved")
            if change == "a link to the data folder":
                tree.symlink_to(data)  # the admitted path now leads into its staging folder
            elif change == "a closed data folder":  # put where the tree was, its staging at the admitted path
                await asyncio.to_thread(lambda: Database(tree).close())
                chosen.mkdir(parents=True)
            elif change == "a link to another folder":
                tree.symlink_to(another)
        run = await run_finished(client, response.json()["run_id"])
        if code is None:  # written where the second check's answer leads, and named by it
            new = (another / "backups" / STAGING).resolve()
            assert run["status"] == "succeeded", run
            assert written == [new] and Path(run["result"]["file"]).parent == new
            assert Path(run["result"]["file"]).is_file() and len(await archive_audit(client)) == len(audited) + 1
        else:  # refused before the attempt is recorded or anything is written
            assert (run["status"], run["result"]["reason"]) == ("failed", code)
            assert written == [] and await archive_audit(client) == audited
            assert not chosen.is_dir() or listing(chosen) == []  # nor in what took its place (its staging folder)
    assert listing(data / "backups" / STAGING) == [] and listing(tmp_path / "tree-moved" / "backups" / STAGING) == []


# The check is a check at a moment, made at the request and again in the run once it holds the backups lock, before
# anything is written. Each scenario below changes the folder at one named moment of one call of the check, or of the
# run, and says what the product gives: refused where the check still sees the change; where it cannot, the limit,
# pinned as it is (the run says saved, by the name where the writer put the file).


def hooked(monkeypatch, call, point, change):
    """change() run once, in call number `call` of the check (1 the request, 2 the run under the lock), at `point`:
    "before the markers" (after the identity pass), "after the markers" (before the last look), "inside the last look"
    (after its first look), "on return" (the check has answered). Returns its state."""
    state = {"call": 0, "folder": 0, "fired": False}
    real_destination, real_folder, real_holds = backups._destination, backups._folder, backups._holds_database

    def fire(at):
        if state["call"] == call and point == at and not state["fired"]:
            state["fired"] = True
            change()

    def destination(text, data_dir):
        state["call"] += 1
        state["folder"] = 0
        result = real_destination(text, data_dir)
        fire("on return")
        return result

    def holds(folder):
        fire("before the markers")
        return real_holds(folder)

    def folder(path):
        state["folder"] += 1
        if state["folder"] == 2:
            fire("after the markers")
        info = real_folder(path)
        if state["folder"] == 2:
            fire("inside the last look")
        return info

    monkeypatch.setattr(backups, "_destination", destination)
    monkeypatch.setattr(backups, "_folder", folder)
    monkeypatch.setattr(backups, "_holds_database", holds)
    return state


async def prepared(client, archive, outside):
    """The app with a staging folder (a first full backup leaves one) and the request's path for archive."""
    assert isinstance(await archive_into(client, "full_backup", outside), Path)
    if archive == "full_backup":
        return "/api/backups/full"
    return f"/api/projects/{(await client.post('/api/projects', json={'name': 'Thesis'})).json()['id']}/export"


async def archived(client, path, destination):
    """One archive asked for and run to its end: (what the researcher is told, how many archive audit rows it added)."""
    audited = await archive_audit(client)
    response = await client.post(path, json={"destination": str(destination)})
    if response.status_code != 202:
        return ("refused", response.json()["code"]), len(await archive_audit(client)) - len(audited)
    run = await run_finished(client, response.json()["run_id"])
    told = ("saved", run["result"]["file"]) if run["status"] == "succeeded" else (run["status"],
                                                                                 run["result"].get("reason"))
    return told, len(await archive_audit(client)) - len(audited)


async def launched(folder):
    """A launch of the data folder at folder, which empties its staging folder."""
    async with started(folder, setup=False):
        pass


def zips(folder):
    """The archives (finished or temporary) in folder, or None when it is not there."""
    return sorted(name for name in os.listdir(folder) if ".zip" in name) if os.path.isdir(folder) else None


def a_closed_data_folder_at(tree, chosen):
    Database(tree).close()
    chosen.mkdir(parents=True, exist_ok=True)


BOTH = pytest.mark.parametrize("archive", ["full_backup", "project_export"])


@pytest.mark.asyncio
@BOTH
async def test_another_data_folders_staging_at_the_same_path_inside_the_runs_last_look_is_refused(tmp_path, monkeypatch,
                                                                                                    archive):
    """No link: the tree moved aside and a closed data folder put at its name, between the last look's two calls of the
    run's check, which compares both by identity."""
    data, outside, tree = tmp_path / "data", tmp_path / "outside", tmp_path / "tree"
    chosen = tree / "backups" / STAGING
    outside.mkdir()
    chosen.mkdir(parents=True)

    def swapped():
        os.rename(tree, tmp_path / "tree-moved")
        a_closed_data_folder_at(tree, chosen)

    async with started(data) as client:
        path = await prepared(client, archive, outside)
        state = hooked(monkeypatch, 2, "inside the last look", swapped)
        told = await archived(client, path, chosen)
    assert state["fired"] and told == (("failed", UNREADABLE), 0)
    assert zips(chosen) == [] and zips(tmp_path / "tree-moved" / "backups" / STAGING) == []


@pytest.mark.asyncio
@BOTH
async def test_the_chosen_name_becoming_a_link_into_staging_during_the_runs_check_is_refused(tmp_path, monkeypatch,
                                                                                               archive):
    data, outside, chosen = tmp_path / "data", tmp_path / "outside", tmp_path / "chosen"
    staging = data / "backups" / STAGING
    outside.mkdir()
    chosen.mkdir()

    def into_staging():
        chosen.rename(tmp_path / "chosen-moved")
        chosen.symlink_to(staging)

    async with started(data) as client:
        path = await prepared(client, archive, outside)
        state = hooked(monkeypatch, 2, "before the markers", into_staging)
        told = await archived(client, path, chosen)
    assert state["fired"] and told == (("failed", UNREADABLE), 0)
    assert zips(staging) == [] and zips(tmp_path / "chosen-moved") == []


@pytest.mark.asyncio
@BOTH
async def test_a_run_refused_under_the_lock_leaves_no_file_no_audit_row_and_the_lock_free(tmp_path, monkeypatch,
                                                                                            archive):
    data, outside, chosen = tmp_path / "data", tmp_path / "outside", tmp_path / "chosen"
    staging = data / "backups" / STAGING
    outside.mkdir()
    chosen.mkdir()

    def into_staging():
        chosen.rename(tmp_path / "chosen-moved")
        chosen.symlink_to(staging)

    async with started(data) as client:
        path = await prepared(client, archive, outside)
        hooked(monkeypatch, 2, "before the markers", into_staging)
        audited = await archive_audit(client)
        response = await client.post(path, json={"destination": str(chosen)})
        run = await run_finished(client, response.json()["run_id"])
        assert (run["status"], run["result"]["reason"]) == ("failed", UNREADABLE)
        [(stored,)] = await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT status FROM runs WHERE id = ?", (response.json()["run_id"],)).fetchall())
        assert stored == "failed" and await archive_audit(client) == audited  # the record; no attempt recorded
        assert zips(staging) == [] and zips(tmp_path / "chosen-moved") == []
        assert not client.state["backups_lock"].locked()
        again, _ = await archived(client, path, outside)  # the same session: the next archive is saved
    assert again[0] == "saved" and Path(again[1]).is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("point, told", [("before the markers", (("failed", NOT_FOUND), 0)),
                                         ("inside the last look", (("failed", UNREADABLE), 0)),
                                         ("on return", (("failed", "write_failed"), 1))])
async def test_the_folder_above_vanishes_and_the_run_is_never_said_saved(tmp_path, monkeypatch, point, told):
    data, outside, chosen = tmp_path / "data", tmp_path / "outside", tmp_path / "parent" / "chosen"
    outside.mkdir()
    chosen.mkdir(parents=True)
    async with started(data) as client:
        path = await prepared(client, "full_backup", outside)
        state = hooked(monkeypatch, 2, point, lambda: shutil.rmtree(chosen.parent))
        assert await archived(client, path, chosen) == told
    assert state["fired"]


@pytest.mark.asyncio
async def test_limit_an_export_named_by_its_own_path_behind_a_link_in_the_data_folder_goes_with_its_project(tmp_path):
    """Pinned as a limit: the check would have to know every link inside the data folder. Named through the link, the
    same folder is refused."""
    data, elsewhere = tmp_path / "data", tmp_path / "ProjectFiles"
    async with started(data) as client:
        kept = (await client.post("/api/projects", json={"name": "Kept"})).json()["id"]
        doomed = (await client.post("/api/projects", json={"name": "Doomed"})).json()["id"]
        (data / "projects").rename(elsewhere)
        (data / "projects").symlink_to(elsewhere)
        export = f"/api/projects/{kept}/export"
        assert await archived(client, export, data / "projects" / doomed) == (("refused", IN_DATA), 0)
        told, audits = await archived(client, export, elsewhere / doomed)
        assert told[0] == "saved" and Path(told[1]).is_file() and audits == 1
        assert (await client.delete(f"/api/projects/{doomed}")).status_code == 200
        assert not Path(told[1]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["renamed, its name left vacant", "a file at its name", "a link to another folder"])
async def test_after_the_runs_check_the_folder_is(tmp_path, monkeypatch, change):
    """What a researcher can do in Finder while the database is copied (the first two), and a harmless retarget."""
    data, outside, chosen, another = tmp_path / "data", tmp_path / "outside", tmp_path / "chosen", tmp_path / "another"
    outside.mkdir()
    chosen.mkdir()
    another.mkdir()

    def changed():
        chosen.rename(tmp_path / "chosen-moved")
        if change == "a file at its name":
            chosen.write_bytes(b"")
        elif change == "a link to another folder":
            chosen.symlink_to(another)

    async with started(data) as client:
        path = await prepared(client, "full_backup", outside)
        state = hooked(monkeypatch, 2, "on return", changed)
        told, audits = await archived(client, path, chosen)
    assert state["fired"] and audits == 1
    if change == "a link to another folder":
        assert told[0] == "saved" and Path(told[1]).is_file() and zips(another) == [Path(told[1]).name]
    else:
        assert told == ("failed", "write_failed") and zips(tmp_path / "chosen-moved") == []


def after_reading(monkeypatch, archive, change):
    """change() run once, as the run has read what it writes and before its file is begun: after a full backup's copy
    of the database, after an export's read of its project's records. Returns whether it ran."""
    done = []

    def once():
        if not done:
            done.append(change())

    if archive == "full_backup":
        snapshot = Database.snapshot

        def copied(self, target):
            info = snapshot(self, target)
            once()
            return info

        monkeypatch.setattr(Database, "snapshot", copied)
    else:
        records = backups._project_records

        def read(*args, **kwargs):
            result = records(*args, **kwargs)
            once()
            return result

        monkeypatch.setattr(backups, "_project_records", read)
    return done


def before_naming(monkeypatch, change):
    """change() run once, just before the written file is given its name. Returns whether it ran."""
    publish, done = backups._publish, []

    def named(tmp, final):
        if not done:
            done.append(change())
        return publish(tmp, final)

    monkeypatch.setattr(backups, "_publish", named)
    return done


@pytest.mark.asyncio
async def test_a_tree_renamed_just_before_the_file_is_named_fails_the_naming_and_leaves_its_temporary_file(
        tmp_path, monkeypatch):
    """The tree renamed under the hidden temporary file, a closed data folder put at its name: the naming fails and the
    temporary file stays in the tree moved aside (an existing limit)."""
    data, outside, tree = tmp_path / "data", tmp_path / "outside", tmp_path / "tree"
    chosen = tree / "backups" / STAGING
    outside.mkdir()
    chosen.mkdir(parents=True)

    def swapped():
        os.rename(tree, tmp_path / "tree-moved")
        a_closed_data_folder_at(tree, chosen)

    async with started(data) as client:
        path = await prepared(client, "full_backup", outside)
        done = before_naming(monkeypatch, swapped)
        told = await archived(client, path, chosen)
    assert done and told == (("failed", "write_failed"), 1)
    [left] = zips(tmp_path / "tree-moved" / "backups" / STAGING)
    assert left.startswith(".scholia-") and left.endswith(".zip.tmp") and zips(chosen) == []


@pytest.mark.asyncio
async def test_a_database_file_above_only_while_the_file_is_written_does_not_fail_the_run(tmp_path, monkeypatch):
    """A mark that is there only while the file is written is never looked at: the run's check was before it."""
    data, outside, tree = tmp_path / "data", tmp_path / "outside", tmp_path / "tree"
    chosen = tree / "exports"
    outside.mkdir()
    chosen.mkdir(parents=True)
    write = backups._write_zip

    def writer(*args, **kwargs):
        (tree / DB_NAME).write_bytes(b"")
        try:
            return write(*args, **kwargs)
        finally:
            (tree / DB_NAME).unlink()

    async with started(data) as client:
        path = await prepared(client, "full_backup", outside)
        monkeypatch.setattr(backups, "_write_zip", writer)
        told, audits = await archived(client, path, chosen)
    assert told[0] == "saved" and Path(told[1]).is_file() and audits == 1


LIMIT_CHANGES = {  # change: (the chosen folder, in tmp_path; the data folder whose launch empties where the file is)
    "another data folder at the tree's name": ("tree/backups/" + STAGING, "tree"),
    "a database file put above": ("tree/backups/" + STAGING, "tree"),
    "a link into this data folder's staging": ("chosen", "data"),
    "moved into staging, a link left": ("chosen", "data"),
}


@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("change, moment", [
    ("a database file put above", "between two looks of the run's check"),
    ("another data folder at the tree's name", "as the run's check returns"),
    ("a database file put above", "as the run's check returns"),
    ("a link into this data folder's staging", "as the run's check returns"),
    ("moved into staging, a link left", "as the run's check returns"),
    ("another data folder at the tree's name", "while the run reads what it writes"),
    ("moved into staging, a link left", "while the run reads what it writes"),
    ("moved into staging, a link left", "just before the file is named"),
])
async def test_limit_a_change_the_runs_check_does_not_see_is_not_seen_and_the_file_is_said_saved(
        tmp_path, monkeypatch, archive, change, moment):
    """Pinned as the limit it is: the check is a check at a moment. A folder changed after the run's check (or between
    two of its looks) so that the path leads into a folder a launch empties: the run says saved, by the name where the
    writer put the file, and that launch removes it."""
    data, outside = tmp_path / "data", tmp_path / "outside"
    relative, emptied = LIMIT_CHANGES[change]
    chosen, tree, staging = tmp_path / relative, tmp_path / "tree", data / "backups" / STAGING
    outside.mkdir()
    chosen.mkdir(parents=True)
    written_at = chosen.resolve()  # the path the run's check returns, where the writer puts the file

    def changed():
        if change == "another data folder at the tree's name":
            os.rename(tree, tmp_path / "tree-moved")
            a_closed_data_folder_at(tree, chosen)
        elif change == "a database file put above":
            Database(tree).close()
        elif change == "a link into this data folder's staging":
            chosen.rename(tmp_path / "chosen-moved")
            chosen.symlink_to(staging)
        else:
            chosen.rename(staging / "chosen")
            chosen.symlink_to(staging / "chosen")

    async with started(data) as client:
        path = await prepared(client, archive, outside)
        if moment == "while the run reads what it writes":
            done = after_reading(monkeypatch, archive, changed)
        elif moment == "just before the file is named":
            done = before_naming(monkeypatch, changed)
        else:
            state = hooked(monkeypatch, 2, "after the markers" if "between" in moment else "on return", changed)
            done = state["fired"]
        told, audits = await archived(client, path, chosen)
        done = done if isinstance(done, list) else state["fired"]
    assert done
    assert told[0] == "saved" and Path(told[1]).parent == written_at and Path(told[1]).is_file() and audits == 1
    await launched(tmp_path / emptied)
    assert not Path(told[1]).exists()


def once_named(monkeypatch, change):
    """change(result) run once, in the writer's thread, right after the writer returns: the file has its name and its
    size was read, and the run still reads running. Returns its state."""
    state = {"fired": False}
    for name in ("_full_backup", "_export"):
        def wrapped(*args, _real=getattr(backups, name), **kwargs):
            result = _real(*args, **kwargs)
            if not state["fired"]:
                state["fired"] = True
                change(result)
            return result

        monkeypatch.setattr(backups, name, wrapped)
    return state


@pytest.mark.asyncio
@BOTH
async def test_a_file_the_run_did_not_write_is_never_deleted_when_its_folder_is_swapped_once_named(tmp_path,
                                                                                                    monkeypatch,
                                                                                                    archive):
    """Once the file is named, its folder is moved aside, and a folder the check would refuse (it holds a file named
    scholia.sqlite3), holding another file of the same name, takes the path. Nothing removes that other file; the run
    says saved at a name that is now the other file (the limit) and its own file is in the folder moved aside."""
    data, outside, chosen, moved = tmp_path / "data", tmp_path / "outside", tmp_path / "chosen", tmp_path / "moved"
    outside.mkdir()
    chosen.mkdir()
    theirs = []

    def swapped(result):
        name = Path(result["file"]).name
        chosen.rename(moved)
        chosen.mkdir()
        (chosen / DB_NAME).write_bytes(b"")
        (chosen / name).write_bytes(b"theirs")
        theirs.append(chosen / name)

    async with started(data) as client:
        path = await prepared(client, archive, outside)
        state = once_named(monkeypatch, swapped)
        told, audits = await archived(client, path, chosen)
    assert state["fired"] and theirs[0].read_bytes() == b"theirs"
    assert told[0] == "saved" and Path(told[1]) == theirs[0] and audits == 1
    assert zips(moved) == [theirs[0].name]


@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("left", ["an empty folder", "a folder with another file of that name"])
async def test_limit_the_folder_goes_into_staging_once_the_file_is_named_and_another_takes_its_path(
        tmp_path, monkeypatch, archive, left):
    """Pinned as the limit it is: the run says saved at a name where its file is not (or where another file is), and
    the next launch removes its file from staging."""
    data, outside, chosen = tmp_path / "data", tmp_path / "outside", tmp_path / "chosen"
    staging = data / "backups" / STAGING
    outside.mkdir()
    chosen.mkdir()

    def moved(result):
        chosen.rename(staging / "chosen")
        chosen.mkdir()
        if left != "an empty folder":
            (chosen / Path(result["file"]).name).write_bytes(b"theirs")

    async with started(data) as client:
        path = await prepared(client, archive, outside)
        state = once_named(monkeypatch, moved)
        told, audits = await archived(client, path, chosen)
    assert state["fired"] and told[0] == "saved" and audits == 1
    name = Path(told[1]).name
    assert zips(staging / "chosen") == [name]
    assert (Path(told[1]).read_bytes() == b"theirs") if left != "an empty folder" else not Path(told[1]).exists()
    await launched(data)
    assert zips(staging / "chosen") is None


@pytest.mark.asyncio
@BOTH
async def test_a_stop_once_the_file_is_named_leaves_the_run_succeeded_with_its_file(tmp_path, monkeypatch, archive):
    """Once the file is named, a file named scholia.sqlite3 is put above its folder and the researcher presses Stop: as
    for any Stop once the archive is published, the run says what the folder holds."""
    data, outside, tree = tmp_path / "data", tmp_path / "outside", tmp_path / "tree"
    chosen = tree / "exports"
    outside.mkdir()
    chosen.mkdir(parents=True)
    loop, actives = asyncio.get_running_loop(), []

    async with started(data) as client:
        path = await prepared(client, archive, outside)
        harness = client.state["harness"]
        work = harness.work

        async def working(active, fn):
            actives.append(active)
            return await work(active, fn)

        def marked_and_stopped(result):
            (tree / DB_NAME).write_bytes(b"")
            loop.call_soon_threadsafe(harness._request_cancel, actives[-1], "researcher")
            deadline = time.monotonic() + 10
            while not actives[-1].cancel_requested.is_set() and time.monotonic() < deadline:
                time.sleep(0.005)

        monkeypatch.setattr(harness, "work", working)
        state = once_named(monkeypatch, marked_and_stopped)
        told, audits = await archived(client, path, chosen)
    assert state["fired"] and actives[-1].cancel_requested.is_set()
    assert told[0] == "saved" and Path(told[1]).is_file() and audits == 1


def test_a_firmlink_followed_by_dotdot_is_refused_whatever_is_above_it():
    """Which refusal it gets depends on what is above it: the data folder's identity or a mark answers first."""
    if not (os.path.isdir(FIRMLINK_DOTDOT) and os.path.samefile(FIRMLINK_DOTDOT, "/")):
        missing(WHY_NONE["dotdot"])
    assert answer(FIRMLINK_DOTDOT, Path("/System/Volumes/Data")) == IN_DATA
    assert answer(FIRMLINK_DOTDOT, Path("/System/Volumes/Data/Users/Shared")) == UNREADABLE


@pytest.mark.asyncio
@BOTH
async def test_an_archive_is_checked_twice_at_the_request_and_under_the_lock(tmp_path, monkeypatch, archive):
    data, outside, chosen = tmp_path / "data", tmp_path / "outside", tmp_path / "chosen"
    outside.mkdir()
    chosen.mkdir()
    async with started(data) as client:
        path = await prepared(client, archive, outside)
        checked, real = [], backups._destination

        def destination(text, data_dir):
            checked.append(str(text))
            return real(text, data_dir)

        monkeypatch.setattr(backups, "_destination", destination)
        told, audits = await archived(client, path, chosen)
    assert told[0] == "saved" and Path(told[1]).is_file() and audits == 1
    assert checked == [str(chosen), str(chosen.resolve())]


def test_a_different_folder_at_the_same_path_between_the_last_looks_two_calls_is_refused(tmp_path, monkeypatch):
    """The same text, another folder: the last look compares by identity, not by resolving the text again."""
    data, tree = tmp_path / "data", tmp_path / "tree"
    chosen = tree / "backups" / STAGING
    a_data_folder(data)
    chosen.mkdir(parents=True)

    def swapped():
        os.rename(tree, tmp_path / "tree-moved")
        chosen.mkdir(parents=True)  # an ordinary folder again, but another one

    state = hooked(monkeypatch, 1, "inside the last look", swapped)
    assert answer(chosen, data) == UNREADABLE and state["fired"]


def test_a_mark_visible_only_above_the_path_as_given_is_refused_as_another_data_folder(tmp_path):
    data, other, elsewhere = tmp_path / "data", tmp_path / "other", tmp_path / "elsewhere"
    a_data_folder(data)
    (elsewhere / "sub").mkdir(parents=True)
    other.mkdir()
    (other / DB_NAME).write_bytes(b"")
    (other / "link").symlink_to(elsewhere)  # resolved, the destination is under elsewhere, which holds no mark
    assert answer(elsewhere / "sub", data) is None
    assert answer(other / "link" / "sub", data) == IN_OTHER
