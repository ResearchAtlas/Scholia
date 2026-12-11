// Backups, restore, export and deletion as the interface asks for them (src/backups.js), and
// the catalog entries the components name.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import en from '../src/i18n/en.json' with { type: 'json' };
import zhCN from '../src/i18n/zh-CN.json' with { type: 'json' };
import { loadLanguage, makeT } from '../src/i18n/index.js';
import { deletePath, deletionNotices, fileSize, folderPicker, needsPassphrase, restoreBody, restoreNotes }
  from '../src/backups.js';
import { errorText } from '../src/text.js';
import { runOutcome } from '../src/runs.js';
import { get, post } from '../src/api.js';

await loadLanguage('zh-CN'); // a part of its own (i18n/index.js), loaded before Chinese is drawn

test('a deletion asks for the backups and the trace only when chosen', () => {
  assert.equal(deletePath('conversation', 'c1'), '/api/conversations/c1');
  assert.equal(deletePath('project', 'p1', { everywhere: true }), '/api/projects/p1?purge_backups=true');
  assert.equal(deletePath('project', 'p1', { removeAllTrace: true }), '/api/projects/p1?remove_all_trace=true');
  assert.equal(deletePath('conversation', 'a/b', { everywhere: true, removeAllTrace: true }),
    '/api/conversations/a%2Fb?purge_backups=true&remove_all_trace=true');
  // M2 audit area 4, item 6: Forget names the version shown
  assert.equal(deletePath('memory', 'm1', { version: 3 }), '/api/memory/m1?version=3');
  assert.equal(deletePath('memory', 'm1', { version: 3, everywhere: true }), '/api/memory/m1?version=3&purge_backups=true');
});

test('a deletion that succeeded says what it could not finish', () => {
  assert.deepEqual(deletionNotices({ ok: true }), []);
  assert.deepEqual(deletionNotices({ ok: true, files_left: true }), ['delete.filesLeft']);
  assert.deepEqual(deletionNotices({ ok: true, purge_failed: true, files_left: true }),
    ['delete.purgeFailed', 'delete.filesLeft']);
  assert.deepEqual(deletionNotices({ ok: true, purged_backups: 3, staging_left: true }), ['delete.stagingLeft']);
  for (const key of deletionNotices({ purge_failed: true, staging_left: true, files_left: true })) {
    assert.ok(Object.hasOwn(en, key), key);
    assert.ok(Object.hasOwn(zhCN, key), key);
  }
});

test('a restore that was done says what it could not record', () => {
  assert.deepEqual(restoreNotes({ ok: true, not_recorded: [] }), []);
  assert.deepEqual(restoreNotes({ ok: true }), []);
  assert.deepEqual(restoreNotes({ ok: true, not_recorded: ['journal', 'missing_files', 'audit', 'schema_version'] }),
    ['backups.notRecordedJournal', 'backups.notRecordedMissingFiles', 'backups.notRecordedAudit']);
  for (const key of restoreNotes({ not_recorded: ['journal', 'missing_files', 'audit'] })) {
    assert.ok(Object.hasOwn(en, key) && Object.hasOwn(zhCN, key), key);
  }
});

test('a restore names one automatic backup, or a file with its passphrase when there is one', () => {
  assert.deepEqual(restoreBody({ generation: 'daily/20261003T030000000000Z', file: 'ignored' }),
    { generation: 'daily/20261003T030000000000Z' });
  assert.deepEqual(restoreBody({ file: ' /Users/r/b.zip ', passphrase: '' }), { file: '/Users/r/b.zip' });
  assert.deepEqual(restoreBody({ file: '/Users/r/b.zip', passphrase: 'p' }), { file: '/Users/r/b.zip', passphrase: 'p' });
});

test('a Private or Local only project needs a passphrase', () => {
  assert.equal(needsPassphrase([{ sensitivity: 'normal' }, { kind: 'general', sensitivity: 'normal' }]), false);
  assert.equal(needsPassphrase([{ sensitivity: 'normal' }, { sensitivity: 'private' }]), true);
  assert.equal(needsPassphrase([{ sensitivity: 'local_only' }]), true);
  assert.equal(needsPassphrase([]), false);
});

test('sizes read in the interface language', () => {
  assert.equal(fileSize(512, 'en'), '0.5 kB');
  assert.equal(fileSize(1_234_567, 'en'), '1.2 MB');
  assert.equal(fileSize(5_000_000_000, 'en'), '5 GB');
  assert.match(fileSize(1_234_567, 'zh-CN'), /^1\.2\s?MB$/);
  assert.equal(fileSize(undefined, 'en'), '0 kB');
});

test('the folder picker is the window\'s, and there is none in a browser', async () => {
  assert.equal(folderPicker({}), null);
  assert.equal(folderPicker({ pywebview: { api: {} } }), null);
  const pick = folderPicker({ pywebview: { api: { choose_folder: async () => '/Users/r/Backups' } } });
  assert.equal(await pick(), '/Users/r/Backups');
});

test('every new error code reads in each language, never as the backend\'s message', () => {
  const codes = ['passphrase_required', 'wrong_passphrase', 'backup_busy', 'database_damaged', 'database_unavailable',
    'closing', 'backup_failed', 'write_failed', 'disk_full', 'destination_not_writable', 'destination_not_found',
    'destination_in_data_folder', 'destination_in_other_data_folder', 'invalid_destination', 'not_a_backup',
    'backup_damaged', 'backup_unreadable',
    'newer_schema', 'restore_failed', 'safety_copy_failed', 'data_folder_problem', 'data_folder_synced',
    'data_folder_not_empty', 'data_folder_not_found', 'data_folder_unsafe', 'data_folder_invalid',
    'restore_interrupted', 'restoring', 'work_running', 'data_folder_foreign', 'data_folder_newer',
    'data_folder_unchecked', 'data_folder_not_writable', 'restart_required'];
  for (const language of ['en', 'zh-CN']) {
    const t = makeT(language);
    for (const code of codes) assert.notEqual(errorText(t, code), t('errors.internal'), `${language}: ${code}`);
  }
  for (const code of codes) assert.match(errorText(makeT('zh-CN'), code), /\p{Script=Han}/u, code); // Chinese, not English
  assert.equal(errorText(makeT('zh-CN'), 'disk_full'), zhCN['errors.disk_full']);
});

test('a folder refused as another data folder reads its own text, at the request and on a failed run', () => {
  for (const [language, catalog] of [['en', en], ['zh-CN', zhCN]]) {
    const t = makeT(language);
    const own = catalog['errors.destination_in_other_data_folder'];
    assert.match(own, /scholia\.sqlite3/, language); // says what the rule knows: a file of that name
    assert.equal(errorText(t, 'destination_in_other_data_folder'), own, language); // the request's refusal
    const outcome = runOutcome({ status: 'failed', result: { reason: 'destination_in_other_data_folder' } });
    assert.equal(errorText(t, outcome.code), own, language); // the run's, when the run checks again
    assert.notEqual(own, catalog['errors.destination_in_data_folder'], language);
  }
});

test('the backup and export descriptions say what is left out of their settings files', () => {
  for (const key of ['backups.fullHint', 'export.hint']) {
    assert.match(en[key], /left out/, key);
    assert.match(zhCN[key], /不会包含在内/, key);
  }
});

test('every catalog key a component names is in the catalog', () => {
  const src = fileURLToPath(new URL('../src/', import.meta.url));
  const missing = readdirSync(src, { recursive: true })
    .filter((name) => /\.(jsx|js)$/.test(name))
    .flatMap((name) => [...readFileSync(join(src, name), 'utf8').matchAll(/\bt\('([\w.]+)'/g)]
      .map((match) => match[1]).filter((key) => !Object.hasOwn(en, key)).map((key) => `${name}: ${key}`));
  assert.deepEqual(missing, []);
});

test('a request that finds the app limited tells the window, so it can offer the restore', async (t) => {
  const seen = [];
  globalThis.dispatchEvent = (event) => seen.push(event.type);
  t.after(() => { delete globalThis.dispatchEvent; });
  let answer = { status: 503, code: 'database_damaged' };
  t.mock.method(globalThis, 'fetch', async () => Response.json({ code: answer.code }, { status: answer.status }));
  await assert.rejects(get('/api/projects'), (error) => error.code === 'database_damaged');
  answer = { status: 409, code: 'settings_changed' };
  await assert.rejects(get('/api/settings'), (error) => error.code === 'settings_changed');
  answer = { status: 503, code: 'restoring' }; // a restore under way is not a limited app
  await assert.rejects(get('/api/projects'));
  answer = { status: 409, code: 'database_damaged' }; // Back up now, whose check found the damage first
  await assert.rejects(post('/api/backups'));
  answer = { status: 409, code: 'restart_required' }; // a close failed: the window says to open Scholia again
  await assert.rejects(post('/api/backups/restore', {}));
  assert.deepEqual(seen, ['scholia:limited', 'scholia:limited', 'scholia:limited']);
  const app = readFileSync(fileURLToPath(new URL('../src/App.jsx', import.meta.url)), 'utf8');
  assert.match(app, /restart=\{state\.health\?\.limited === 'restart_required'\}/);
  // each limited answer reads health again, so a failed restore's restore_interrupted gives way to its
  // restart_required (the backend ranks it first) and the window shows the restart screen
  assert.match(app, /if \(health\.database_damaged\) setState\(\{ phase: 'damaged', health \}\)/);
  for (const key of ['backups.restartTitle', 'backups.restartBody']) {
    for (const catalog of [en, zhCN]) assert.ok(key in catalog, key);
  }
});
