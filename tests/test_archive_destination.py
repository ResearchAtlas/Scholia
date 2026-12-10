"""Where a full backup or a project export may go: a folder outside every Scholia data folder, however the folder is
spelled. Inside one, the app's own clean-up (a launch, a restore, Delete everywhere, a project's deletion) can remove
the file after the app said it was saved."""

import asyncio
import json
import os
import unicodedata
from pathlib import Path

import pytest

from backend import backups
from backend.db import Database, new_id
from backend.db.database import STAGING
from scholia_app import run_finished, started

WHY_NONE = {
    "case": "the temporary folder's volume is case-sensitive, so another case names another folder",
    "unicode": "the temporary folder's volume tells Unicode normalization forms apart",
    "firmlink": "no /System/Volumes/Data firmlink leads to the temporary folder (macOS 10.15 or later, data volume)",
}


def respelled(path, how):
    """path spelled another way that names the same folder on this machine, or None: its name in another case (on a
    case-insensitive volume), its text in Unicode's decomposed form (on a normalization-insensitive one), or through
    macOS's /System/Volumes/Data firmlink."""
    path = Path(path)
    other = {"case": lambda: path.with_name(path.name.swapcase()),
             "unicode": lambda: Path(unicodedata.normalize("NFD", str(path))),
             "firmlink": lambda: Path("/System/Volumes/Data" + str(path.resolve()))}[how]()
    try:
        return other if str(other) != str(path) and os.path.samefile(other, path) else None
    except OSError:
        return None


def spelled(path, how):
    other = respelled(path, how)
    if other is None:
        pytest.skip(WHY_NONE[how])
    return other


def any_spelling(path):
    """path in another case, else through the firmlink: one spelling the destination check does not see as path."""
    other = respelled(path, "case") or respelled(path, "firmlink")
    if other is None:
        pytest.skip(f"{WHY_NONE['case']}; {WHY_NONE['firmlink']}")
    return other


# The check alone


class Admitted(AssertionError):
    """The destination check let a folder inside a data folder through."""


GENERATION = "20260101T000000000000Z"
INSIDE = ("", "backups", f"backups/{STAGING}", f"backups/daily/{GENERATION}", "backups/damaged", "projects/{project}")


def a_data_folder(path):
    """A data folder with a database and the folders the app empties or removes from: its staging folder, an automatic
    backup, the copies a restore set aside, a project's folder. Returns INSIDE's paths in it."""
    Database(path).close()
    project = new_id()
    for relative in INSIDE:
        (path / relative.format(project=project)).mkdir(parents=True, exist_ok=True)
    return [relative.format(project=project) for relative in INSIDE]


def admits(text, data_dir):
    try:
        backups._destination(text, data_dir)
    except backups.BackupError as error:
        assert (error.status, error.code) == (400, "destination_in_data_folder"), error.code
        return False
    return True


@pytest.mark.parametrize("how", ["case", "case_above", "unicode", "firmlink", "record", "other"])
@pytest.mark.parametrize("target", range(len(INSIDE)),
                         ids=[relative.replace("{project}", "<id>") or "itself" for relative in INSIDE])
@pytest.mark.xfail(strict=True, raises=Admitted, reason="the destination check compares spellings: another spelling"
                   " of the data folder, or another data folder, passes it")
def test_no_spelling_of_a_folder_inside_a_data_folder_passes_the_destination_check(tmp_path, how, target):
    data = tmp_path / ("données" if how == "unicode" else "data")
    relative = a_data_folder(data)[target]
    if how == "other":  # another Scholia data folder, as the canonical path names it
        destination, data_dir = tmp_path / "other" / a_data_folder(tmp_path / "other")[target], data
    elif how == "record":  # the data folder recorded in another case; the destination as the folder dialog gives it
        destination, data_dir = data / relative, spelled(data, "case")
    elif how == "case_above":  # a folder above the data folder in another case
        destination, data_dir = spelled(tmp_path, "case") / data.name / relative, data
    else:
        destination, data_dir = spelled(data, how) / relative, data
    assert os.path.isdir(destination)
    if admits(str(destination), data_dir):
        raise Admitted(f"{destination} admitted for the data folder {data_dir}")


def test_the_destination_check_still_refuses_what_it_refuses_and_admits_a_neighbour(tmp_path):
    data = tmp_path / "data"
    staging = data / a_data_folder(data)[2]
    (tmp_path / "link").symlink_to(staging)  # a link outside leading in
    refused = [staging, tmp_path / "link", data / "BACKUPS" / STAGING]
    if str(tmp_path.resolve()).startswith("/private/"):  # /var and /tmp lead to /private on macOS
        refused.append(Path(str(tmp_path.resolve())[len("/private"):]) / "data" / "backups" / STAGING)
    (tmp_path / "data-exports").mkdir()  # its name begins with the data folder's
    admitted = [tmp_path / "data-exports", tmp_path]
    assert [str(path) for path in refused if os.path.isdir(path) and admits(str(path), data)] == []
    assert [str(path) for path in admitted if not admits(str(path), data)] == []


# The whole chain, through the app's own requests


class ArchiveDeleted(AssertionError):
    """A full backup or an export the app said it saved is gone, removed by the app's own clean-up."""


async def archive_into(client, archive, destination, project=None):
    """Ask for a full backup, or an export of project (a new one when None), into destination. The refusal as
    (status, code), or the file its finished run says it saved."""
    if archive == "full_backup":
        path = "/api/backups/full"
    else:
        project = project or (await client.post("/api/projects", json={"name": "Thesis"})).json()["id"]
        path = f"/api/projects/{project}/export"
    response = await client.post(path, json={"destination": str(destination)})
    if response.status_code != 202:  # refused: nothing recorded as going there either
        audited = await asyncio.to_thread(client.state["db"].read, lambda conn: conn.execute(
            "SELECT data FROM audit_log WHERE event IN ('full_backup', 'project_export')").fetchall())
        assert not any(json.loads(data)["file"].startswith(str(destination)) for (data,) in audited)
        return response.status_code, response.json()["code"]
    run = await run_finished(client, response.json()["run_id"])
    assert run["status"] == "succeeded", run
    return Path(run["result"]["file"])


def refused_untouched(outcome, folder, before):
    """The fixed outcome: the destination refused with the existing reason, and nothing written in folder."""
    assert outcome == (400, "destination_in_data_folder")
    assert sorted(path.name for path in folder.iterdir()) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("archive", ["full_backup", "project_export"])
@pytest.mark.parametrize("how", ["case", "record", "firmlink", "other"])
@pytest.mark.xfail(strict=True, raises=ArchiveDeleted, reason="a backup or export admitted into a staging folder is"
                   " removed by the next launch of its data folder, after the app said it was saved")
async def test_an_archive_said_saved_into_a_staging_folder_is_still_there_after_the_next_launch(tmp_path, archive,
                                                                                                 how):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    outside.mkdir()
    owner = tmp_path / "other" if how == "other" else data  # the data folder whose launch empties the staging folder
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
        destination = {"case": spelled(data, "case") / "backups" / STAGING, "firmlink": spelled(staging, "firmlink"),
                       "record": staging, "other": staging}[how]
        before = sorted(path.name for path in staging.iterdir())
        outcome = await archive_into(client, archive, destination)
    if isinstance(outcome, tuple):
        return refused_untouched(outcome, staging, before)
    assert outcome.is_file() and os.path.samefile(outcome.parent, staging)  # said saved, and saved there
    async with started(launched if owner == data else owner, setup=False):
        pass  # the next launch of the data folder that holds it
    if not outcome.exists():
        raise ArchiveDeleted(f"{outcome.name}, said saved, is gone after the next launch")


@pytest.mark.asyncio
@pytest.mark.parametrize("folder, clean_up", [("staging", "restore"), ("staging", "delete_everywhere"),
                                              ("daily", "delete_everywhere"), ("project", "delete_project"),
                                              ("project", "restore")])
@pytest.mark.xfail(strict=True, raises=ArchiveDeleted, reason="an export admitted into a folder inside the data"
                   " folder is removed by the app's own clean-up, after the app said it was saved")
async def test_an_archive_said_saved_inside_the_data_folder_outlives_the_apps_own_clean_up(tmp_path, folder,
                                                                                            clean_up):
    data, outside = tmp_path / "data", tmp_path / "chosen"
    outside.mkdir()
    async with started(data) as client:
        assert isinstance(await archive_into(client, "full_backup", outside), Path)  # leaves backups/.staging
        kept = (await client.post("/api/projects", json={"name": "Kept"})).json()["id"]
        other = (await client.post("/api/projects", json={"name": "Other"})).json()["id"]
        generation = (await client.post("/api/backups")).json()["id"]  # an automatic backup: backups/daily/<stamp>
        target = {"staging": data / "backups" / STAGING, "daily": data / "backups" / generation,
                  "project": data / "projects" / other}[folder]
        before = sorted(path.name for path in target.iterdir())
        outcome = await archive_into(client, "project_export", any_spelling(data) / target.relative_to(data), kept)
        if isinstance(outcome, tuple):
            return refused_untouched(outcome, target, before)
        assert outcome.is_file() and os.path.samefile(outcome.parent, target)  # said saved, and saved there
        if clean_up == "restore":
            response = await client.post("/api/backups/restore", json={"generation": generation})
        else:  # deleting the other project, everywhere including backups or not
            response = await client.delete(f"/api/projects/{other}",
                                           params={"purge_backups": clean_up == "delete_everywhere"})
        assert response.status_code == 200, response.text
    if not outcome.exists():
        raise ArchiveDeleted(f"{outcome.name}, said saved in {folder}, is gone after the {clean_up}")
