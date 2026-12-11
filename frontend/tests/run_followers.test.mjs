// The window-state guard's G2b: following a background run needs a way to stop, and each place that follows a run's
// state stops when its view goes. runs.js followRun refuses a follow without alive() before it asks anything
// (library.test.mjs), and once alive() is false it asks nothing more and drops a read under way (the scenarios below).
// FOLLOWERS lists every file under src, runs.js aside, with a line (not a comment) that calls followRun( or names
// /api/activity, and says how it stops: a new one fails until it is listed, and a listed one that no longer does either
// fails too. A declaration check, as reads.test.mjs: it makes a follower say how it stops, and does not prove it; the
// scenarios below hold SearchIndex's and Backups'. What it does not see: followRun asked under another name (an alias),
// written followRun ( or passed by reference, or loaded by a dynamic import; the route written in pieces; a mention in a
// block comment, a JSX comment or a string, which counts as a follow (so a listing can outlive its follow); and the
// reads of other routes that carry a run's state (a project's index status, a paper's reading, a conversation's
// questions), which it does not list.
import test, { after } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { loader } from './harness/load.mjs';

const SRC = fileURLToPath(new URL('../src/', import.meta.url));
const FOLLOWERS = {
  'components/Backups.jsx': 'a full backup or an export (useArchiveRun; ProjectExport.jsx draws it too), while its form is drawn (shown: set in its effect\'s setup, cleared in its cleanup): once it goes nothing more is asked and its start resolves false; its wait also refuses a turn once it has gone',
  'components/ConversationView.jsx': 'the attached files\' lookup, read by its effect\'s interval until the run has ended: the cleanup clears it when the lookup changes or the view goes, a view KEYED by the visit (Shell.jsx)',
  'components/SearchIndex.jsx': 'a rebuild\'s run, and for one asked while another index run ran the run that one\'s end records, while the section is drawn (drawn: set in its effect\'s setup, cleared in its cleanup): once it goes nothing more is asked or set',
  'components/Settings.jsx': 'the background-run list (BackgroundRuns), read by its effect\'s interval while Settings is open on Advanced: the cleanup clears it when that page goes; a read asked before a papers or memory change is dropped (readGuard)',
  'components/ZoteroBrowser.jsx': 'an import, while the browser is mounted (mounted: set in its effect\'s setup, cleared in its cleanup): kept mounted with its dialog closed once opened (Parts.jsx), it stops when the Library\'s Add menu goes; its finally still tells the Library the papers changed',
};
const FOLLOWS = /\bfollowRun\(|\/api\/activity\b/;
// The files that follow a run's state, by a line that is not a comment; runs.js, where followRun is, aside.
const followers = (texts) => Object.keys(texts).filter((file) => file !== 'runs.js'
  && texts[file].split('\n').some((line) => !/^\s*\/\//.test(line) && FOLLOWS.test(line))).sort();
const sources = Object.fromEntries(readdirSync(SRC, { recursive: true }).filter((file) => /\.jsx?$/.test(file))
  .map((file) => [file, readFileSync(join(SRC, file), 'utf8')]));

test('every place that follows a run\'s state says how it stops', () => {
  assert.deepEqual(followers(sources), Object.keys(FOLLOWERS).sort());
});

test('the follower check finds a new follow and a new reader of the run list, and not an import or a comment', () => {
  const planted = {
    'runs.js': 'export async function followRun(runId, onProgress, wait, alive) {\n  get(`/api/activity?run_id=${runId}`);\n}',
    'components/Card.jsx': 'import { followRun } from \'../runs.js\';\nconst row = await followRun(id, show, undefined, () => drawn.current);',
    'components/Deck.jsx': 'const { runs } = await get(\'/api/activity\');',
    'components/Note.jsx': 'import { followRun } from \'../runs.js\';\n  // followRun( and /api/activity, in a comment',
  };
  assert.deepEqual(followers(planted), ['components/Card.jsx', 'components/Deck.jsx']);
  delete planted['components/Card.jsx'];
  assert.deepEqual(followers(planted), ['components/Deck.jsx']);
});

// The scenarios: the real IndexSection, BackupsSection and ProjectExportSection drawn alone on the stand-in
// (harness/standin.mjs), as unsent_text.test.mjs's partWorld draws a part. Each request is held until the scenario
// answers it (the reads in gets are answered at once), and each timer until tick() runs it: no sleeps.
const load = await loader();
after(() => load.close());

const one = (found, what) => { if (found.length !== 1) throw new Error(`${what}: ${found.length} found`); return found[0]; };
async function world({ mount, jsx }, strict, gets = {}) {
  const asked = []; const held = []; const timers = new Map(); let ids = 0;
  const response = (status, body) => ({ ok: status < 400, status, json: async () => body });
  globalThis.fetch = (path, init = {}) => {
    const said = `${init.method ?? 'GET'} ${path}`;
    asked.push(said);
    if (said in gets) return Promise.resolve(response(200, structuredClone(gets[said])));
    return new Promise((resolve) => held.push({ said, answer: (body, status = 200) => resolve(response(status, body)) }));
  };
  globalThis.setTimeout = (fn) => { timers.set(++ids, fn); return ids; };
  globalThis.clearTimeout = (id) => { timers.delete(id); };
  globalThis.window = { addEventListener() {}, removeEventListener() {} };
  globalThis.document = { addEventListener() {}, removeEventListener() {} };
  const ui = mount([], { strict });
  const elements = () => { const out = []; const stack = [];
    for (const h of ui.hosts()) {
      if (h.props) { const e = { type: h.type, props: h.props, text: [], up: [...stack] }; out.push(e); stack.push(e); }
      else if (h.end) stack.pop(); else for (const e of stack) e.text.push(h.text);
    }
    return out.map((e) => ({ ...e, text: e.text.join(' ') })); };
  const act = async (fn) => { fn(); await ui.settle(); }; // a handler's own promise is not waited for: its answer may be held
  const s = {
    asked, jsx, settle: () => ui.settle(),
    show: async (element) => { ui.show(element ? [element] : []); await ui.settle(); },
    draw: async (file, name, props = {}) => s.show(jsx((await load.component(file))[name], props)),
    gone: () => s.show(null), // the section or form is no longer drawn: its page left, Settings closed
    // answers the first request held that was asked as said
    release: async (said, body, status) => {
      const i = held.findIndex((r) => r.said === said);
      if (i < 0) throw new Error(`${said} is not asked: ${held.map((r) => r.said).join(', ')}`);
      await act(() => held.splice(i, 1)[0].answer(body, status));
    },
    // the timers due run: a follow's next turn, and a poll's
    tick: () => act(() => { const due = [...timers.values()]; timers.clear(); due.forEach((fn) => fn()); }),
    says: (role) => elements().filter((e) => e.props.role === role).map((e) => e.text),
    button: (label) => one(elements().filter((e) => e.type === 'ui:Button' && e.props.onClick && e.text.trim() === label), label),
    press: (label) => act(() => s.button(label).props.onClick({ preventDefault() {} })),
    // the folder typed into the form whose text has heading, then the form sent
    send: async (heading, folder) => {
      const form = () => one(elements().filter((e) => e.type === 'form' && e.text.includes(heading)), heading);
      await act(() => one(elements().filter((e) => e.type === 'ui:Input' && e.props.type !== 'password'
        && e.up.some((x) => x.props === form().props)), 'the folder').props.onChange({ target: { value: folder } }));
      await act(() => form().props.onSubmit({ preventDefault() {} }));
    },
  };
  return s;
}

const READ = (runId) => `GET /api/activity?run_id=${runId}`;
const running = (runId, progress = null) => ({ runs: [{ run_id: runId, status: 'running', progress }] });
const ended = (runId, status, result = null) => ({ runs: [{ run_id: runId, status, result }] });
const REBUILD = 'POST /api/projects/p1/index/rebuild';
const STATUS = 'GET /api/projects/p1/index';
const INDEX = { state: 'ready', mode: 'hybrid', reason: null, passages: { indexed: 3, embedded: 3, embeddable: 3 }, run: null };
const indexWorld = async (w, strict) => {
  const s = await world(w, strict, { [STATUS]: INDEX });
  s.section = () => s.draw('SearchIndex', 'IndexSection', { project: { id: 'p1', sensitivity: 'normal' } });
  await s.section();
  return s;
};
const REBUILT = 'Rebuilt.';
const STOPPED = 'The rebuild did not finish. Rebuild again to finish it.';
const FULL = { file: 'Backups', name: 'BackupsSection', props: {}, gets: { 'GET /api/backups': { backups: [] } },
  heading: 'Full backup', start: 'POST /api/backups/full' };
const EXPORT = { file: 'ProjectExport', name: 'ProjectExportSection', props: { project: { id: 'p1', sensitivity: 'normal' } },
  gets: {}, heading: 'Export to this folder', start: 'POST /api/projects/p1/export' };

// A full backup's or an export's form: followed while drawn; gone during its follow, or before it, it asks nothing more.
async function archiveFollowedOnlyWhileDrawn(w, strict, form) {
  const s = await world(w, strict, form.gets);
  await s.draw(form.file, form.name, form.props);
  await s.send(form.heading, '/backups');
  await s.release(form.start, { run_id: 'a1' });
  await s.release(READ('a1'), running('a1', { done: 1, total: 4 }));
  assert.ok(s.says('status').some((text) => text.includes('Writing… 25%')), 'followed while its form is drawn');
  let since = s.asked.length;
  await s.gone();
  await s.tick();
  assert.deepEqual(s.asked.slice(since), [], 'asked once the form went during its follow');
  await s.draw(form.file, form.name, form.props);
  await s.send(form.heading, '/backups');
  since = s.asked.length;
  await s.gone();
  await s.release(form.start, { run_id: 'a2' });
  await s.tick();
  assert.deepEqual(s.asked.slice(since), [], 'asked once the form went before its follow');
  return s;
}

const scenarios = {
  // A rebuild's run, and a pending rebuild's second run, followed while the section is drawn: once it goes (This
  // project left, Settings closed), the follow's next turn asks nothing, and a read answered after it went asks nothing.
  async aRebuildIsFollowedOnlyWhileItsSectionIsDrawn(w, strict) {
    const s = await indexWorld(w, strict);
    await s.press('Rebuild');
    await s.release(REBUILD, { run_id: 'r1', rebuild_pending: false });
    await s.release(READ('r1'), running('r1'));
    let since = s.asked.length;
    await s.gone();
    await s.tick();
    assert.deepEqual(s.asked.slice(since), [], 'asked once the section went');
    // gone while a read is under way: its answer asks nothing
    await s.section();
    await s.press('Rebuild');
    await s.release(REBUILD, { run_id: 'r2', rebuild_pending: false });
    since = s.asked.length;
    await s.gone();
    await s.release(READ('r2'), running('r2'));
    await s.tick();
    assert.deepEqual(s.asked.slice(since), [], 'asked once the section went while a read was under way');
    // asked while another index run ran: the rebuild is the run that one's end records, followed the same way
    await s.section();
    await s.press('Rebuild');
    await s.release(REBUILD, { run_id: 'r3', rebuild_pending: true });
    await s.release(READ('r3'), ended('r3', 'succeeded'));
    await s.release(`${STATUS}?after=r3`, { ...INDEX, last_rebuild: { run_id: 'r4', status: 'running', after: 'r3' } });
    await s.release(READ('r4'), running('r4'));
    since = s.asked.length;
    await s.gone();
    await s.tick();
    assert.deepEqual(s.asked.slice(since), [], 'asked once the section went during the pending rebuild\'s run');
    // asked while another index run ran, gone during that run: nothing is asked of what its end records
    await s.section();
    await s.press('Rebuild');
    await s.release(REBUILD, { run_id: 'r5', rebuild_pending: true });
    await s.release(READ('r5'), running('r5'));
    since = s.asked.length;
    await s.gone();
    await s.tick();
    assert.deepEqual(s.asked.slice(since), [], 'asked once the section went during the run a pending rebuild waits for');
  },
  // A rebuild whose start is refused (its project gone: 404) while the section stays drawn: the press ends without
  // throwing, nothing is followed, and the refusal is said beside Rebuild, as useAction says a failed request.
  async aRefusedRebuildFollowsNothing(w, strict) {
    const s = await indexWorld(w, strict);
    const since = s.asked.length;
    const pressed = s.button('Rebuild').props.onClick({ preventDefault() {} });
    await s.settle();
    await s.release(REBUILD, { code: 'not_found' }, 404);
    await pressed; // throws nothing
    await s.tick();
    assert.ok(!s.asked.slice(since).some((said) => said.startsWith('GET /api/activity')), 'a refused rebuild followed a run');
    assert.deepEqual(s.says('alert'), ['This item no longer exists.']);
    assert.ok(!s.button('Rebuild').props.disabled && !s.says('status').some((text) => [REBUILT, STOPPED].includes(text)));
  },
  // A rebuild whose section went while its start was under way: once the start answers, nothing is asked.
  async aRebuildWhoseSectionWentBeforeItStartedAsksNothing(w, strict) {
    const s = await indexWorld(w, strict);
    await s.press('Rebuild');
    const since = s.asked.length;
    await s.gone();
    await s.release(REBUILD, { run_id: 'r1', rebuild_pending: false });
    await s.tick();
    assert.deepEqual(s.asked.slice(since), [], 'asked once the section went before the rebuild started');
  },
  // A rebuild asked while another index run ran, whose section went while that run's end was looked up: whether the end
  // records no rebuild (a Cancel dropped it) or one, nothing is asked once the answer comes.
  async aPendingRebuildWhoseSectionWentWhileItsRunWasLookedUpAsksNothing(w, strict) {
    const s = await indexWorld(w, strict);
    for (const record of [INDEX, { ...INDEX, last_rebuild: { run_id: 'r2', status: 'running', after: 'r1' } }]) {
      await s.section();
      await s.press('Rebuild');
      await s.release(REBUILD, { run_id: 'r1', rebuild_pending: true });
      await s.release(READ('r1'), ended('r1', 'succeeded'));
      const since = s.asked.length;
      await s.gone();
      await s.release(`${STATUS}?after=r1`, record);
      await s.tick();
      assert.deepEqual(s.asked.slice(since), [], `asked once the section went, the end recording ${record.last_rebuild ? 'a rebuild' : 'none'}`);
    }
  },
  // While the section is drawn: "Rebuilt" only once the run has succeeded, the requests as before; "Rebuild stopped" for
  // a run that failed or that is no longer listed (its project deleted).
  async aRebuildEndsSayingRebuiltOnceItsRunSucceeded(w, strict) {
    const s = await indexWorld(w, strict);
    const since = s.asked.length;
    await s.press('Rebuild');
    await s.release(REBUILD, { run_id: 'r1', rebuild_pending: false });
    await s.release(READ('r1'), running('r1', { done: 1, total: 3 }));
    assert.ok(!s.says('status').includes(REBUILT), 'said while its run still ran');
    await s.tick();
    await s.release(READ('r1'), ended('r1', 'succeeded'));
    assert.ok(s.says('status').includes(REBUILT), 'not said once its run succeeded');
    assert.deepEqual(s.asked.slice(since), [REBUILD, STATUS, READ('r1'), STATUS, STATUS, READ('r1'), STATUS]);
    for (const [answer, what] of [[ended('r2', 'failed', { reason: 'internal' }), 'failed'], [{ runs: [] }, 'no longer listed']]) {
      await s.press('Rebuild');
      await s.release(REBUILD, { run_id: 'r2', rebuild_pending: false });
      assert.ok(!s.says('status').includes(STOPPED), `said before the run that ${what} ended`);
      await s.release(READ('r2'), answer);
      assert.ok(s.says('status').includes(STOPPED) && !s.says('status').includes(REBUILT), `a run that ${what}`);
    }
  },
  // A rebuild asked while another index run ran: nothing is said when that run ends; the rebuild its end records is
  // followed, and "Rebuilt" is said once that one has succeeded.
  async aPendingRebuildFollowsTheRunItsEndRecords(w, strict) {
    const s = await indexWorld(w, strict);
    await s.press('Rebuild');
    await s.release(REBUILD, { run_id: 'r1', rebuild_pending: true });
    await s.release(READ('r1'), ended('r1', 'succeeded'));
    await s.release(`${STATUS}?after=r1`, { ...INDEX, last_rebuild: { run_id: 'r2', status: 'running', after: 'r1' } });
    await s.release(READ('r2'), running('r2'));
    assert.ok(!s.says('status').includes(REBUILT), 'said when the other run ended');
    await s.tick();
    await s.release(READ('r2'), ended('r2', 'succeeded'));
    assert.ok(s.says('status').includes(REBUILT), 'not said once the rebuild its end recorded succeeded');
  },
  // The full backup's form; then the hook both forms use, whose start resolves false once the form went, before its
  // follow or during it.
  async aFullBackupIsFollowedOnlyWhileItsFormIsDrawn(w, strict) {
    const s = await archiveFollowedOnlyWhileDrawn(w, strict, FULL);
    const { useArchiveRun } = await load.component('Backups');
    let archive = null;
    const Form = () => { archive = useArchiveRun(); return null; };
    for (const when of ['before', 'during']) {
      await s.show(s.jsx(Form, {}));
      const started = archive.start('/api/backups/full', { destination: '/backups' });
      await s.settle();
      if (when === 'during') {
        await s.release(FULL.start, { run_id: 'a3' });
        await s.release(READ('a3'), running('a3'));
      }
      const since = s.asked.length;
      await s.gone();
      if (when === 'before') await s.release(FULL.start, { run_id: 'a3' });
      await s.tick();
      assert.deepEqual(s.asked.slice(since), [], `asked once the form went ${when} its follow`);
      assert.equal(await started, false, `its start, the form gone ${when} its follow`);
    }
  },
  async anExportIsFollowedOnlyWhileItsFormIsDrawn(w, strict) {
    await archiveFollowedOnlyWhileDrawn(w, strict, EXPORT);
  },
  // "Saved" only once the run has succeeded; a run that failed says why.
  async aFullBackupSaysSavedOnlyOnceItsRunSucceeded(w, strict) {
    const s = await world(w, strict, FULL.gets);
    await s.draw(FULL.file, FULL.name);
    await s.send(FULL.heading, '/backups');
    await s.release(FULL.start, { run_id: 'a1' });
    await s.release(READ('a1'), running('a1', { done: 1, total: 4 }));
    assert.ok(!s.says('status').some((text) => text.includes('Saved as')), 'saved while its run still ran');
    await s.tick();
    await s.release(READ('a1'), ended('a1', 'succeeded', { file: '/backups/scholia.zip' }));
    assert.ok(s.says('status').includes('Saved as /backups/scholia.zip.'), 'not saved once its run succeeded');
    await s.send(FULL.heading, '/backups');
    await s.release(FULL.start, { run_id: 'a2' });
    await s.release(READ('a2'), ended('a2', 'failed', { reason: 'disk_full' }));
    assert.deepEqual(s.says('alert'), ['The disk is full.']);
    assert.ok(!s.says('status').some((text) => text.includes('Saved as')), 'saved after its run failed');
  },
  // A folder refused as another data folder (backend/backups.py _destination) says so in either form: at the request,
  // and when the run's own check refuses it.
  async aFullBackupRefusedForAnotherDataFolderSaysWhy(w, strict) {
    await refusedForAnotherDataFolder(w, strict, FULL);
  },
  async anExportRefusedForAnotherDataFolderSaysWhy(w, strict) {
    await refusedForAnotherDataFolder(w, strict, EXPORT);
  },
};

const OTHER_DATA_FOLDER = 'That folder is, or is inside, a folder that holds a file named scholia.sqlite3, which '
  + 'Scholia treats as a data folder. Choose a folder outside it.';
async function refusedForAnotherDataFolder(w, strict, form) {
  const s = await world(w, strict, form.gets);
  await s.draw(form.file, form.name, form.props);
  await s.send(form.heading, '/Volumes/Backups');
  await s.release(form.start, { code: 'destination_in_other_data_folder', message: 'refused' }, 400);
  assert.deepEqual(s.says('alert'), [OTHER_DATA_FOLDER], 'the request refused');
  await s.send(form.heading, '/Volumes/Backups');
  await s.release(form.start, { run_id: 'a1' });
  await s.release(READ('a1'), ended('a1', 'failed', { reason: 'destination_in_other_data_folder' }));
  assert.deepEqual(s.says('alert'), [OTHER_DATA_FOLDER], 'the run refused');
  assert.ok(!s.says('status').some((text) => text.includes('Saved as')), 'saved after it was refused');
}

const only = process.env.ONLY ? process.env.ONLY.split(',') : null;
for (const [name, run] of Object.entries(scenarios)) {
  if (only && !only.includes(name)) continue;
  for (const strict of [false, true]) {
    test(`${name}${strict ? ' (StrictMode)' : ''}`, async () => {
      const names = ['fetch', 'setTimeout', 'clearTimeout', 'window', 'document'];
      const kept = Object.fromEntries(names.map((n) => [n, Object.getOwnPropertyDescriptor(globalThis, n)]));
      try {
        await run(await load.fresh(), strict);
      } finally {
        for (const [n, d] of Object.entries(kept)) { if (d) Object.defineProperty(globalThis, n, d); else delete globalThis[n]; }
      }
    });
  }
}
