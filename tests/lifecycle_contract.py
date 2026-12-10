"""The run-lifecycle contract (M3 G1a): one entry for each kind of run and workflow, saying how it may differ.

Every run shows the same behaviours, from its record's first commit to its final one (slice-1 spec 6.1, F11, sections
10 and 14): L1 it reads running until its final record and that status after; L2 Stop; L3 deleting an owner or a
record in its scope; L4 tightening the project (a stricter level, or the review lock); L5 a result that arrives late;
L6 a crash, then a launch; L7 cost; L8 its final write, in one transaction; L9 what it holds only while it runs.
tests/test_lifecycle_census.py checks that every kind the backend writes or runs has exactly one entry here, and that
the hand-kept lists agree with the entries. Later PRs run shared scenarios over the entries (`driver`, G1b and G1c) and
kill a launch at each one's points (`kill`, G1d).

The contract checks behaviour at structures M2 built, rather than building them again:
- backend/runs.py `may_dispatch`: the one dispatch check, guarded by tests/test_dispatch_path.py.
- backend/runs.py `Harness.record_background`, `Harness.start_local`, `Harness.record_in` and the answer's commit
  (`Harness._commit_answer`, its title and memory runs, M3 G1f): a run is held before its record commits (but one
  `record_in` records while the app is closing, which is recorded unheld: a resume's kick starts it if it reads it,
  and if that transaction commits after the kick has read, a later kick does, or the next launch, which ends an index
  run so left interrupted and records a fresh one, backend/search.py `open_index`, unless the index cannot be opened:
  then the old one is started and ends failed, as the index entry's L6 says); `Harness._ended` marks it
  finished in the commit of its final record, but a background run whose stop write in `Harness._background`
  records it cancelled is marked once that write has returned, while it is still held (one whose stop write left it
  running for a shutdown, and whose Cancel then came, is recorded through `_ended`, marked in that commit).
- The four terminal writes, each writing the final status and the settled cost, with any effect, in one transaction:
  backend/runs.py `Harness._commit_answer` and `Harness._finish_turn` (turns), `Harness._finish_background` (runs that
  call a model) and `Harness._finish_local` (local work).
- Recovery after a crash: backend/runs.py `Harness.recover` (turns and child runs) and `Harness._background` (the four
  recovery rules of spec 6.1); backend/search.py `open_index` (left-over index runs).
- What a run holds only while it runs (`inputs.held`) is let go at every ending (backend/runs.py `_let_go`) and at a
  deletion (backend/db/deletion.py `_revoke`).

The fields of an entry:
- kind: the run's `runs.kind` ("turn", "child" or "background").
- owners: the rows whose deletion takes the run or makes its dispatch check fail: its project, and a turn's or child
  run's conversation, or detached work's source turn (spec section 10, "Owners, by kind of run"; `may_dispatch`).
- sends: whether it may send something off this Mac; a run that may is revoked by a tightening. The others are
  backend/governance.py `UNSENT_WORKFLOWS`.
- restart: what a launch after a crash does with it unfinished: "interrupted" (it ends interrupted), "rules" (spec 6.1's
  four rules, `Harness._background`), "inputs" (its handler starts again from its inputs) or "fresh" (it ends
  interrupted and a fresh run of its project is recorded). Whichever it is, one revoked in its record ends cancelled
  instead (backend/runs.py:590 for turns and child runs, backend/runs.py:2802 for background runs), and so does a
  background run of a kind whose restart is "rules" or "inputs" stopped in its record: its Stop is recorded
  (backend/runs.py `Harness.cancel`), the other kinds' (`STOP_NOT_RECORDED`, tests/test_lifecycle_census.py) is not.
- pays: whether it opens budget reservations.
- path: the terminal writes a live run of it ends through. Recovery's own writes are not among them.
- ending: whether its workflow has an ending in `Harness.endings`.
- details: what the background-run list adds to it (backend/materials.py `run_details`): "materials" (a workflow in
  `_WORKFLOWS`), "other" (another module's, through `_other`) or None.
- label: its key in the background-run list's labels (frontend/src/components/Settings.jsx `WORKFLOWS`), or None.
- records: the input keys that name records it works on, each read by a deletion's scope link
  (backend/db/deletion.py `SCOPE_LINKS`).
- effect_outside: whether its effect is a file it publishes outside the data folder before its final record, so a Stop
  that comes after the file is published leaves it succeeded (`Harness._finish_local`).
- differs: {behaviour: "reason (file:line)"} for any other way it differs; "writer" for a kind no backend module
  writes yet.
- driver: its driver of the shared scenarios (tests/lifecycle_drivers.py; G1b, G1c), on every entry but the child run's.
- kill: the points a launch is killed at by SIGKILL with the run unfinished (G1d, tests/test_lifecycle_kill.py), on
  every entry but the child run's: "hold", its driver's hold point (for index and Zotero runs, which commit as they go,
  past their first commit); "committed", for a kind whose driver offers that hold, a run that commits as it goes past
  its first commit (a lookup of two identifiers); "recorded", a run that calls a model at its terminal write, its
  steps recorded; "stopped", once a Stop on its held run has been answered, for every kind whose Stop is recorded.
  NO_KILL_ONCE_STOPPED says why the others have no "stopped".
Where a value is None for the child run, nothing in the code says it yet: no backend module writes one.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Kind:
    kind: str
    owners: tuple
    sends: bool
    restart: str
    pays: bool | None
    path: tuple | None
    ending: bool
    details: str | None
    label: str | None
    records: tuple
    effect_outside: bool
    differs: dict
    driver: str | None = None  # G1b: the scenario driver in tests/lifecycle_drivers.py
    kill: tuple = ()  # G1d: its kill points


_TURN = ("_commit_answer", "_finish_turn")
_MODEL = ("_finish_background",)
# A local run that Stop or a revocation ends before its handler began, or whose handler a cancellation ends, ends
# through _finish_background (backend/runs.py Harness._background).
_LOCAL = ("_finish_local", "_finish_background")
_DETACHED = ("project", "source_turn")
_RULES_KILLS = ("hold", "recorded", "stopped")
_INPUTS_KILLS = ("hold", "stopped")
# The kinds with no "stopped" kill point, and why: their Stop is not written into their record, so none of it outlives
# the process for the launch after to honour.
NO_KILL_ONCE_STOPPED = {
    "agent": "a turn's Stop is written with its final record only (backend/runs.py Harness.cancel), and a launch ends"
             " a turn left running interrupted, or cancelled if it was revoked (backend/runs.py Harness.recover)",
    "index": "its Stop is not recorded (backend/runs.py STOP_NOT_RECORDED): a launch ends an index run left running"
             " interrupted and records a fresh run of its project (backend/search.py open_index), or, when the index"
             " cannot be opened, starts it again (the entry's L6 difference)",
    "full_backup": "its Stop is not recorded (backend/runs.py STOP_NOT_RECORDED): a launch ends an archive left running"
                   " interrupted, its passphrase held in memory only (backend/backups.py register)",
    "project_export": "its Stop is not recorded (backend/runs.py STOP_NOT_RECORDED): a launch ends an archive left"
                      " running interrupted, its passphrase held in memory only (backend/backups.py register)",
}

# Keyword arguments: a second entry under one name does not compile, so each name has exactly one.
CONTRACT = dict(
    agent=Kind(kind="turn", owners=("project", "conversation"), sends=True, restart="interrupted", pays=True,
               path=_TURN, ending=False, details=None, label=None,
               records=("material_ids", "memory_ids", "summary_memory"), effect_outside=False, differs={},
               driver="Agent", kill=("hold", "recorded")),
    child=Kind(kind="child", owners=("project", "conversation"), sends=True, restart="interrupted", pays=None,
               path=None, ending=False, details=None, label=None, records=(), effect_outside=False, differs={
                   "writer": "no backend module writes a child run yet (S1-27): recovery ends one with the turns"
                             " (backend/runs.py:587-590) and the dispatch check reads its conversation as a turn's"
                             " (backend/runs.py:412); a tightening revokes it, as a run with no workflow"
                             " (backend/governance.py:327)"}),
    title=Kind(kind="background", owners=_DETACHED, sends=True, restart="rules", pays=True, path=_MODEL, ending=False,
               details=None, label="settings.workflowTitle", records=(), effect_outside=False, differs={},
               driver="Title", kill=_RULES_KILLS),
    memory=Kind(kind="background", owners=_DETACHED, sends=True, restart="rules", pays=True, path=_MODEL,
                ending=False, details=None, label="settings.workflowMemory", records=("material_ids", "memory_ids"),
                effect_outside=False, differs={}, driver="Memory", kill=_RULES_KILLS),
    citation_check=Kind(kind="background", owners=_DETACHED, sends=True, restart="rules", pays=True, path=_MODEL,
                        ending=False, details=None, label="settings.workflowCitationCheck", records=("material_ids",),
                        effect_outside=False, differs={}, driver="CitationCheck", kill=_RULES_KILLS),
    extract=Kind(kind="background", owners=("project",), sends=False, restart="inputs", pays=False, path=_LOCAL,
                 ending=False, details="materials", label="settings.workflowExtract", records=("material_ids",),
                 effect_outside=False, differs={}, driver="Reading", kill=_INPUTS_KILLS),
    lookup=Kind(kind="background", owners=("project",), sends=True, restart="inputs", pays=False, path=_LOCAL,
                ending=False, details="materials", label="settings.workflowLookup", records=("material_ids",),
                effect_outside=False,
                differs={"L6": "a launch after a crash looks its identifiers up from the first again: one whose"
                               " outcome committed before the crash is asked for again (its request and its outbound"
                               " audit row again) and its outcome recorded again, and its paper's resolved_at,"
                               " updated_at and retraction_checked_at are written again, later, with what the source"
                               " answers (the test's, unchanged, fills nothing more); a graceful restart at the same"
                               " point repeats it too, its run left running by the shutdown"
                               " (backend/materials.py:637-649,"
                               " backend/materials.py:682-701, backend/materials.py:883-885,"
                               " backend/materials.py:915-921, backend/outbound_gate.py:1020, backend/runs.py:2839)"},
                driver="Lookup", kill=("hold", "committed", "stopped")),
    index=Kind(kind="background", owners=("project",), sends=False, restart="fresh", pays=False, path=_LOCAL,
               ending=True, details="materials", label="settings.workflowIndex", records=(), effect_outside=False,
               differs={"L1": "a launch, and a restore once its database is in place, record the index runs a project"
                              " needs held by nothing (backend/search.py:182-205) until the kick that starts background"
                              " work holds them; nothing reads them meanwhile: a launch serves no request before that"
                              " kick, and a restore answers every request but health, the backups list and itself 503"
                              " restoring until its own (backend/backups.py:187-191, backend/backups.py:775-783)",
                        "L2": "a Stop ends it for now, its rerun dropped: the next launch asks a fresh run of its"
                              " project for the passages it left without embeddings (backend/search.py:474-478,"
                              " backend/search.py:196-204)",
                        "L3": "deleting one of its project's papers does not revoke it: its inputs name no paper, and"
                              " each embedding request's check refuses that paper's passages instead"
                              " (backend/search.py:506-511)",
                        "L6": "when the index cannot be opened at launch, a left-over run is not ended: the launch starts"
                              " it again and it ends failed, index_unavailable (backend/search.py:139-146,"
                              " backend/search.py:525-527)"},
               driver="Index", kill=("hold",)),
    model_offer=Kind(kind="background", owners=("project",), sends=True, restart="inputs", pays=False, path=_LOCAL,
                     ending=False, details="materials", label="settings.workflowModelOffer", records=(),
                     effect_outside=False, differs={}, driver="Offer", kill=_INPUTS_KILLS),
    merge=Kind(kind="background", owners=("project",), sends=False, restart="inputs", pays=False, path=_LOCAL,
               ending=False, details="other", label="settings.workflowMerge", records=("material_ids",),
               effect_outside=False,
               differs={"L4": "it goes on, but its question, asked under the earlier policy, is withdrawn and asked"
                              " again under the current one (backend/references.py:308-321)"},
               driver="Merge", kill=_INPUTS_KILLS),
    zotero_import=Kind(kind="background", owners=("project",), sends=False, restart="inputs", pays=False, path=_LOCAL,
                       ending=True, details="other", label="settings.workflowZotero", records=("items", "material_ids"),
                       effect_outside=False, differs={}, driver="ZoteroImport", kill=_INPUTS_KILLS),
    full_backup=Kind(kind="background", owners=("project",), sends=False, restart="interrupted", pays=False,
                     path=_LOCAL, ending=True, details=None, label="settings.workflowFullBackup", records=(),
                     effect_outside=True, differs={
                         "L3": "its project is the General project, which deletion refuses"
                               " (backend/db/deletion.py:325-326)",
                         "L4": "it sends nothing, yet a stricter level or the review lock on any project stops one"
                               " written without a passphrase: its file is removed and it ends failed,"
                               " passphrase_required (backend/backups.py:620, backend/backups.py:1970-1971)"},
                     driver="FullBackup", kill=("hold",)),
    project_export=Kind(kind="background", owners=("project",), sends=False, restart="interrupted", pays=False,
                        path=_LOCAL, ending=True, details=None, label="settings.workflowExport", records=(),
                        effect_outside=True, differs={
                            "L3": "deleting its project as the researcher does by default first takes the backups"
                                  " lock, for the backup made before a deletion, which it holds while it writes"
                                  " (backend/app.py:833-838, backend/backups.py:574): the deletion waits until it has"
                                  " ended, succeeded with its file published, then takes its run with the project,"
                                  " and the file, outside the data folder, stays. Delete everywhere (purge_backups)"
                                  " takes that lock only once the deletion has committed (backend/app.py:851-852,"
                                  " backend/app.py:860-864): it is revoked at once and leaves no file",
                            "L4": "it sends nothing, yet a stricter level or the review lock on its project stops one"
                                  " written without a passphrase: its file is removed and it ends failed,"
                                  " passphrase_required (backend/backups.py:1547, backend/backups.py:1970-1971)"},
                        driver="ProjectExport", kill=("hold",)),
)
