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
    """Each admission here assumes no folder above pytest's temporary folder holds an entry named scholia.sqlite3."""
    above = [str(folder) for folder in {*tmp_path.parents, *tmp_path.resolve().parents}
             if os.path.lexists(folder / DB_NAME)]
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
    """The one line the check logged for an error it met: its kind and errno, never a path."""
    lines = [record.getMessage() for record in caplog.records if record.name == "backend.backups"]
    assert lines == [f"a destination could not be checked ({kind}, errno {code})"], lines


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
    failing(monkeypatch, "stat", lambda path: path == str(outside), code)  # injected at the destination itself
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


def test_a_firmlink_followed_by_dotdot_is_refused_as_unreadable_though_the_folder_is_outside(tmp_path):
    """Pinned as it is: the system takes /System/Volumes/Data/Users/.. as /, the check's resolution as
    /System/Volumes/Data, so the path it would walk is not there. No folder dialog gives such a path."""
    outside, data = tmp_path / "chosen", tmp_path / "data"
    a_data_folder(data)
    outside.mkdir()
    if not (os.path.isdir("/System/Volumes/Data/Users") and os.path.samefile("/System/Volumes/Data/Users/..", "/")):
        missing(WHY_NONE["dotdot"])
    destination = "/System/Volumes/Data/Users/../System/Volumes/Data" + str(outside.resolve())
    assert os.path.samefile(destination, outside)
    assert answer(destination, data) == UNREADABLE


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
    assert listing(data / "backups" / STAGING) == [] and listing(tmp_path / "tree-moved" / "backups" / STAGING) == []
