// Design review AG: every place that asks the backend for something to show says why an answer asked for one thing (a
// project, a scope, a conversation, a page) is never shown, continued or said under another. Three rules close it by
// construction: HOOK (read through libraryRead.js: shown only under its key and generation, and a reload kept from another
// key reads nothing), KEYED (a component drawn with a React key made of everything its requests depend on, so another
// key is another reader and the old one's answers go nowhere), and NONE (it asks for nothing that can change under it).
// Anything else says its own guard in words. A new read fails here until it is listed; a listed one that is gone fails
// too; a KEYED component drawn anywhere without a key fails. This is a declaration check, in the manner of
// holders.test.mjs: it makes a read say its rule; the scenarios named beside a rule hold it. What it does not see (the
// batch K review): a second read inside a function already listed (one entry per top-level function, not per call); a
// read written as anything but get( or getBlob( (api.get, a POST used as a read, api(); what a key names (only
// that one is there: the scenarios hold what it must name); a key written after an arrow function in the same tag; a read
// under a top-level class, function*, export default function or let, counted as the function above it (a top-level
// scope starts only at a function, async function or const written at the line's start: TOP).
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const SRC = join(dirname(fileURLToPath(import.meta.url)), '..', 'src');
const HOOK = 'HOOK';
const NONE = 'NONE';
const KEYED = (component, by) => ({ component, by });
const READS = {
  'App.jsx: App': NONE,
  'api.js: saveNow': 'a save\'s own read of the hash it saves against, in the press that saves',
  'components/Backups.jsx: BackupsSection': NONE,
  'components/ConversationView.jsx: ConversationView': KEYED('ConversationView', 'the visit (Shell.jsx); within a visit only the newest read asked in the current papers generation is shown (newest, readGuard)'),
  'components/ConversationView.jsx: useMention': HOOK,
  'components/FollowUp.jsx: BudgetBar': 'in the conversation\'s view (KEYED by the visit); each read is its effect\'s, dropped once the effect is',
  'components/Governance.jsx: PrivateAllowlist': NONE,
  'components/Governance.jsx: AuditPages': KEYED('AuditPages', 'the log shown and each change to it (AuditLog); tests/ag scenarios'),
  'components/Library.jsx: useLibrary': HOOK,
  'components/LocalHelper.jsx: useHelperStatus': NONE,
  'components/ModelPicker.jsx: readChoice': NONE,
  'components/ModelPicker.jsx: useCatalog': 'in the conversation\'s view (KEYED by the visit); only the newest load of a picker still drawn is shown',
  'components/Providers.jsx: Providers': NONE,
  'components/Settings.jsx: useOfferedModels': NONE,
  'components/Settings.jsx: BackgroundRuns': NONE,
  'components/Shell.jsx: Shell': 'the two lists: HOOK; the project\'s record: by its id, one chain per project; its panel setting: decides only what is not decided, in the visit it was asked in (design review U)',
  'components/Trace.jsx: Attempt': 'a press on one attempt of one turn (rows keyed by run), shown in that row',
  'followup.js: followUpMode': NONE,
  'library.js: retitleChosen': 'applied only in the generation it was asked in, to the same project\'s chosen papers',
  'library.js: readAsks': 'only the newest read asked is shown (newest); what is shown is cleared when the conversation changes',
  'library.js: passageStretch': 'each stretch its own reader (KEYED by the paper, then by its index), dropped with its effect',
  'library.js: pagePart': 'each page its own reader (KEYED by the paper, then by its number), dropped with its effect',
  'library.js: pageImage': 'as pagePart',
  'live.js: recheck': 'by conversation id, in the module\'s own store (holders.test.mjs)',
  'live.js: drain': 'by conversation id, in the module\'s own store (holders.test.mjs)',
  'memory.js: readLeftOff': 'in the conversation\'s view (KEYED by the visit); what is shown is dropped when the project changes (readGuard)',
  'memory.js: readMemory': KEYED('MemoryViews', 'the project (Memory.jsx MemorySection), which draws none while the open project\'s record is not known'),
  'runs.js: followRun': 'a run\'s id, followed by the action that started it only while its view is drawn: a follow without alive() is refused (TypeError), and once it is false nothing more is asked and a read under way is dropped; every caller is listed with how it stops (run_followers.test.mjs)',
  'search.js: indexStatus': 'the Library\'s: only the newest read, cleared when the project changes, in a Library KEYED by project; This project\'s: KEYED by project (ThisProject)',
  'settings.js: useSettingsFile': KEYED('ThisProject', 'the project, where a project is named; elsewhere the personal file (NONE)'),
  'settings.js: useInstructions': KEYED('ThisProject', 'the project, where a project is named; elsewhere the personal file (NONE)'),
  'settings.js: useInstructionsBeside': HOOK,
  'settings.js: loadModels': 'a listing by provider and project in the module\'s own store (holders.test.mjs); each reader keeps only its newest read',
  'trace.js: readTrace': 'a turn\'s Details (rows keyed by run): its effect\'s read, dropped with it and at every papers change',
  'zotero.js: zoteroStatus': NONE,
  'zotero.js: zoteroCollections': 'its effect\'s read, dropped when the library changes',
  'zotero.js: zoteroItems': 'a page is added only to the list it was asked for (appendPage: library, collection, generation, cursor)',
};

function files(dir, under = '') {
  return readdirSync(join(dir, under), { withFileTypes: true }).flatMap((entry) => (entry.isDirectory()
    ? (under === 'components' && entry.name === 'ui' ? [] : files(dir, join(under, entry.name)))
    : /\.jsx?$/.test(entry.name) ? [join(under, entry.name)] : []));
}
const TOP = /^(?:export )?(?:async )?function (\w+)|^(?:export )?const (\w+) = /;
const READ = /(?<![.\w])(?:get|getBlob)\(|\bread = get\b/; // a GET asked, or handed on as a reader (trace.js)
const sources = Object.fromEntries(files(SRC).map((file) => [file, readFileSync(join(SRC, file), 'utf8')]));
// Each top-level function of a file with a line (not a comment) that matches pattern, as `file: function`.
function callers(file, text, pattern) {
  const found = new Set();
  let top = '(module)';
  for (const line of text.split('\n')) {
    const match = TOP.exec(line);
    if (match) top = match[1] ?? match[2];
    if (!/^\s*\/\//.test(line) && pattern.test(line)) found.add(`${file}: ${top}`);
  }
  return [...found];
}

// Design review AH (rider R): a read callback that depends on something (a useCallback or useMemo with a dependency, in
// whose body a read is asked) can be kept by whoever it was handed to (a save under way, a timer, a listener) and asked
// again after what it depends on changed: it would then ask for the earlier thing. Each one found says why it cannot:
// KEYED (it is drawn for one key, so one kept from another key belongs to a reader that is gone), or its dependencies,
// named here, are not what it asks for (a guard, a counter, a callback). A read through the hook is not found here: its
// reload is the hook's (rule H). A new one, or a new dependency of a listed one, fails until it is looked at. What this
// does not see: a callback that is a plain function of its draw (asked in the press that drew it, or carrying what it
// asks for: ZoteroBrowser's more, AuditLog's export), a read asked through a function not named in READS or WRAPPED,
// and a callback not assigned to a const; it counts parentheses, so a stray one in a string or a comment fails it (a
// stray '(' says the parentheses do not balance; a stray ')' ends the callback early, which then has no dependency
// list), and a pair split between a string and a comment, which still balance, could mislead it.
const WRAPPED = ['readGuardedAsks', 'searchProject']; // functions that ask a read named in READS
const CALLBACKS = {
  'App.jsx: App: load': ['launchLanguage'],
  'components/ConversationView.jsx: useConversationAsks: load': KEYED('ConversationView', 'the visit; within it only null (not made yet: nothing is asked) then its id'),
  'components/ConversationView.jsx: ConversationView: load': KEYED('ConversationView', 'the visit; within it only null (not made yet: nothing is asked) then its id'),
  'components/Governance.jsx: AuditPages: fetchPage': KEYED('AuditPages', 'the log shown'),
  'components/LeftOff.jsx: LeftOff: load': KEYED('ConversationView', 'the visit: one project'),
  'components/Library.jsx: useIndex: load': KEYED('Library', 'the project'),
  'components/Memory.jsx: MemoryViews: load': KEYED('MemoryViews', 'the project'),
  'components/ModelPicker.jsx: useCatalog: load': KEYED('ConversationView', 'the visit: one project'),
  'components/Providers.jsx: PerModel: load': KEYED('ProviderCard', 'the provider'),
  'components/SearchIndex.jsx: IndexSection: load': KEYED('ThisProject', 'the project'),
  'components/Settings.jsx: BackgroundRuns: load': ['guard'],
  'components/Shell.jsx: Shell: left': ['removals', 'lost', 'setOpen'],
  'components/Shell.jsx: Shell: askProject': ['gone', 'lost'],
  'settings.js: useSettingsFile: saver': KEYED('ThisProject', 'the project, where one is named'),
  'settings.js: useInstructions: reload': KEYED('ThisProject', 'the project, where one is named: the personal file\'s size with the open project\'s is read through the hook'),
};

test('every read says why another key\'s answer is not shown under it', () => {
  const found = Object.entries(sources).flatMap(([file, text]) => callers(file, text, READ))
    .filter((key) => !key.startsWith('api.js: ') || key === 'api.js: saveNow'); // api.js's others define the reads
  assert.deepEqual(found.sort(), Object.keys(READS).sort());
  const asks = new RegExp(`${READ.source}|(?<![.\\w])(?:${[...Object.keys(READS).map((key) => key.split(': ')[1]), ...WRAPPED].join('|')})\\(`);
  const kept = {};
  for (const [file, text] of Object.entries(sources)) {
    for (const made of text.matchAll(/const (\w+) = use(?:Callback|Memo)\(/g)) {
      let end = made.index + made[0].length;
      for (let depth = 1; depth > 0; end += 1) {
        assert.ok(end < text.length, `${file}: ${made[1]}: its parentheses do not balance (one in a string or a comment?)`);
        depth += { '(': 1, ')': -1 }[text[end]] ?? 0;
      }
      const call = text.slice(made.index + made[0].length, end - 1).split('\n').filter((line) => !/^\s*\/\//.test(line)).join('\n');
      const depends = /,\s*\[([^[\]]*)\]\s*$/.exec(call)?.[1].split(',').map((name) => name.trim()).filter(Boolean);
      assert.ok(depends, `${file}: ${made[1]} has no dependency list`);
      const top = text.slice(0, made.index).split('\n').map((line) => TOP.exec(line)).filter(Boolean).at(-1);
      if (depends.length && asks.test(call)) kept[`${file}: ${top[1] ?? top[2]}: ${made[1]}`] = depends;
    }
  }
  assert.deepEqual(Object.keys(kept).sort(), Object.keys(CALLBACKS).sort());
  for (const [name, rule] of Object.entries(CALLBACKS)) if (Array.isArray(rule)) assert.deepEqual(kept[name], rule, name);
  for (const rule of [...Object.values(READS), ...Object.values(CALLBACKS)]) {
    if (typeof rule !== 'object' || Array.isArray(rule)) continue;
    const drawn = Object.values(sources).flatMap((text) => text.match(new RegExp(`<${rule.component}\\b[^>]*`, 'g')) ?? []);
    assert.ok(drawn.length > 0, `${rule.component} is drawn nowhere`);
    for (const use of drawn) assert.match(use, /\bkey=/, `${rule.component} is drawn without a key: ${use}`);
  }
});

// Design review B2 (PR 52 cycle 4): every request that starts a turn leaves through live.js send, which refuses it there
// when Stop was pressed since, a stream is under way in the conversation here, or the conversation is known deleted. A
// call of the streamed-request helper (api.js stream) in a top-level function not listed here fails until it is listed
// with its rule; a listed one that no longer calls it fails too. What it does not see: the helper asked under another
// name (an alias, api.stream), written stream ( or stream?.(, passed on by reference (.map(stream)) or loaded by a
// dynamic import; a call in a file that is not .js or .jsx, or under components/ui; a turn started by a POST to a stream
// route without the helper; and, as READS, a call under a top-level class, function*, export default function or let
// placed after send in live.js, which is counted as send's.
const STREAM = /(?<![.\w]|function )stream\(/; // a call, not the helper's own definition
const STREAMS = {
  'live.js: send': 'the one place a turn starts (a message, a waiting message\'s Send, Continue, the drain): Stop pressed since, a stream under way here, or the conversation known deleted refuses it before its request',
};
const streamsIn = (texts) => Object.entries(texts).flatMap(([file, text]) => callers(file, text, STREAM)).sort();

test('a turn\'s stream is asked from live.js send alone', () => {
  assert.deepEqual(streamsIn(sources), Object.keys(STREAMS).sort());
});

test('the stream check finds a stream asked outside send, and not the helper\'s own definition', () => {
  const planted = {
    'api.js': 'export async function stream(path, body, onEvent, signal) {\n  const response = await fetch(path);\n}',
    'live.js': 'export function send(conversationId, path, body) {\n  return stream(path, body, (event) => apply(event));\n}',
    'components/Card.jsx': 'export function Card() {\n  const ask = () => stream(\'/api/cards\', {}, show);\n}',
  };
  assert.deepEqual(streamsIn(planted), ['components/Card.jsx: Card', 'live.js: send']);
  delete planted['components/Card.jsx'];
  assert.deepEqual(streamsIn(planted), Object.keys(STREAMS));
});

// Harold, 2026-10-21 (no client-held derived state), and the M2 audit's area 1: what a read shows may be a paper's or a
// memory record's, or follow from one, and a change to either (library.js libraryChanged, memory.js memoryChanged: one
// change event) must not leave it on screen. Every read in READS says what such a change does to what it shows.
// DROPPED: the file where it is dropped and read again, which hears the change event (libraryEvents' 'changed', or
// through useLibraryRead or watchLibrary) or guards its reads with readGuard. In words: why such a change alters nothing
// it shows, or what reads it again while it is shown. GAP: a change alters what it shows and nothing drops it or reads
// it again: a possible defect, reported, which the todo test below lists until it is decided. A read in READS with no
// statement fails, and so does a statement for a read no longer there. A declaration check, as READS: it makes a read
// say what a change does; of a DROPPED it checks only that its file hears the change, and it does not prove the rest. A
// mention on a line that does not start with // counts as hearing: an unused import does, and so does one in a comment
// after code, in a block comment (/* readGuard */, a JSDoc * line, JSX's {/* */}) or in a string ('useLibraryRead').
const DROPPED = (file, how) => ({ file, how });
const GAP = (how) => ({ gap: how });
const HEARS = /\blibraryEvents\.addEventListener\('changed'|\b(useLibraryRead|watchLibrary|readGuard)\b/;
const uncommented = (text = '') => text.split('\n').filter((line) => !/^\s*\/\//.test(line)).join('\n');
const AFTER_A_CHANGE = {
  'App.jsx: App': 'health, the setup and the language setting: nothing of a paper or a memory record',
  'api.js: saveNow': 'nothing shown: a settings file\'s hash, read for the save that follows',
  'components/Backups.jsx: BackupsSection': GAP('the automatic backups (when, kind, size), listed when drawn and after Back up now: a memory record forgotten everywhere from the memory views on the same page (Settings, Advanced) deletes every older backup and takes a fresh one (backend/backups.py purge), and the list still shows the deleted ones, and not the fresh one, until the page is drawn again; a Restore of one is refused (not_found)'),
  'components/ConversationView.jsx: ConversationView': DROPPED('components/ConversationView.jsx', 'a change of its project or of any (null), memory\'s too: the turns go at once and are read again, no read asked before it is shown (readGuard), and the waiting messages, the researcher\'s own words, stay until that read answers; the attached files\' lookup is watched for its end alone'),
  'components/ConversationView.jsx: useMention': DROPPED('components/ConversationView.jsx', 'through useLibraryRead: a papers change moves the generation, so nothing read before it is offered, and the papers are read again while an @ is typed; a memory change alters no paper\'s title'),
  'components/FollowUp.jsx: BudgetBar': DROPPED('components/ConversationView.jsx', 'drawn only while the turns are shown: a change that drops the turns takes the bar with them, and the bar drawn again once they are read again reads the spend anew'),
  'components/Governance.jsx: PrivateAllowlist': 'the Private allowlist\'s routes and their dates: nothing of a paper or a memory record',
  'components/Governance.jsx: AuditPages': 'what happened, never content (backend/governance.py record): a change adds entries and alters none shown, and the log is read again when it is drawn again',
  'components/Library.jsx: useLibrary': DROPPED('components/Library.jsx', 'through useLibraryRead: a papers change moves the generation, so nothing read before it is shown, and the papers are read again at once; a memory change alters nothing in the listing'),
  'components/LocalHelper.jsx: useHelperStatus': 'the local helper\'s state and its models: nothing of a paper or a memory record',
  'components/ModelPicker.jsx: readChoice': 'the model kept as the personal choice: nothing of a paper or a memory record',
  'components/ModelPicker.jsx: useCatalog': 'the models offered, the settings and the project\'s protection: nothing of a paper or a memory record',
  'components/Providers.jsx: Providers': 'the providers and their keys\' state: nothing of a paper or a memory record',
  'components/Settings.jsx: useOfferedModels': 'model names, for suggestions: nothing of a paper or a memory record',
  'components/Settings.jsx: BackgroundRuns': DROPPED('components/Settings.jsx', 'the list names each run\'s papers: any change, memory\'s too, drops it at once and reads it again, and no read asked before it is shown (readGuard)'),
  'components/Shell.jsx: Shell': GAP('the projects are listed by their last change (backend/app.py list_projects: updated_at), which adding papers moves (backend/materials.py, zotero.py, references.py put the project first), and the list is read again only at a removal, a creation, a project\'s own change or a failed read: the order shown stays the last read\'s. Nothing else it shows changes with papers or memory: the projects (names, kinds, protections), the conversations (titles, whether each runs), a project\'s record (asked for its 404 alone), its panel setting'),
  'components/Trace.jsx: Attempt': DROPPED('components/Trace.jsx', 'the text an attempt sent, which a paper\'s deletion removes: any change drops the trace and every attempt with it; drawn again under a new key, an attempt holds no text until it is asked for again'),
  'followup.js: followUpMode': 'nothing shown: the follow-up setting, read as a message is sent',
  'library.js: retitleChosen': DROPPED('library.js', 'the papers change\'s own step (libraryChanged): the chosen papers lose their titles at once, and once it answers those deleted are dropped and the others retitled; a memory change alters no title'),
  'library.js: readAsks': DROPPED('components/ConversationView.jsx', 'useConversationAsks: a change of its project or of any (null), memory\'s too: the questions shown go at once and are read again, and no read asked before it is shown (readGuard)'),
  'library.js: passageStretch': DROPPED('components/Library.jsx', 'a paper\'s page is drawn only while the listing has the paper: a papers change drops the listing (useLibraryRead), and with it the page, its passages and its images; drawn again from the new listing (a deleted paper is not), it reads them again. Memory alters none'),
  'library.js: pagePart': DROPPED('components/Library.jsx', 'as passageStretch'),
  'library.js: pageImage': DROPPED('components/Library.jsx', 'as passageStretch'),
  'live.js: recheck': 'nothing shown: a held conversation\'s record, asked for its 404 alone',
  'live.js: drain': 'nothing shown: the conversation\'s record, read to decide whether its next waiting message starts',
  'memory.js: readLeftOff': DROPPED('components/LeftOff.jsx', 'a change of its project or of any (null), memory\'s too: dropped at once and read again, and no read asked before it is shown (readGuard)'),
  'memory.js: readMemory': DROPPED('components/Memory.jsx', 'any change, memory\'s too: dropped at once and read again, and no read asked before it is shown (readGuard)'),
  'runs.js: followRun': 'a run\'s state as its follower says it (progress, an outcome, counts), never a paper\'s or a memory record\'s text, read every 700 ms until the run ends or its view goes; a run gone with its project reads as ended (GONE)',
  'search.js: indexStatus': DROPPED('components/Library.jsx', 'counts by paper, never a paper\'s text: the Library\'s lines go with the listing a papers change drops, and it asks again at each new listing and every 1.5 or 5 seconds (indexPoll); This project\'s totals (SearchIndex.jsx) are read again every 1.5 or 5 seconds while shown'),
  'settings.js: useSettingsFile': 'a settings file\'s values (whether memory is on is a setting, not a record): nothing of a paper or a memory record',
  'settings.js: useInstructions': 'an AGENTS.md file: nothing of a paper or a memory record',
  'settings.js: useInstructionsBeside': 'the size of a project\'s AGENTS.md: nothing of a paper or a memory record',
  'settings.js: loadModels': 'each provider\'s models: nothing of a paper or a memory record',
  'trace.js: readTrace': DROPPED('components/Trace.jsx', 'a turn\'s Details: any change, memory\'s too, drops the trace at once and reads it again, and no read asked before it is shown (readGuard)'),
  'zotero.js: zoteroStatus': 'Zotero\'s own state, read from Zotero: nothing of Scholia\'s papers or memory',
  'zotero.js: zoteroCollections': 'Zotero\'s collections, read from Zotero: nothing of Scholia\'s papers or memory',
  'zotero.js: zoteroItems': 'Zotero\'s items (title, creators, year), read from Zotero: nothing of Scholia\'s papers or memory',
};
// What a statement map gets wrong against the reads: reads it says nothing of, statements of no read, and a DROPPED
// whose file does not hear the change.
const afterErrors = (said, reads, texts) => ({
  unsaid: reads.filter((key) => !said[key]),
  stale: Object.keys(said).filter((key) => !reads.includes(key)),
  unheard: Object.keys(said).filter((key) => said[key].file && !HEARS.test(uncommented(texts[said[key].file]))),
});

test('every read says what a papers or memory change does to what it shows', () => {
  assert.deepEqual(afterErrors(AFTER_A_CHANGE, Object.keys(READS), sources), { unsaid: [], stale: [], unheard: [] });
});

test('the change check finds a read with no statement, one left behind, and a drop in a file deaf to the change', () => {
  const planted = {
    'components/Card.jsx': '// readGuard is not used here: a comment hears nothing\n'
      + 'libraryEvents.addEventListener(\'open\', take); // another event of the same target',
    'components/Deck.jsx': 'const guard = useRef(readGuard());',
  };
  const reads = ['cards.js: readCard', 'decks.js: readDeck', 'notes.js: readNote'];
  assert.deepEqual(afterErrors({ 'cards.js: readCard': DROPPED('components/Card.jsx', 'dropped'),
    'notes.js: readNote': DROPPED('components/Gone.jsx', 'dropped'), 'old.js: readOld': 'nothing of a paper' }, reads, planted),
  { unsaid: ['decks.js: readDeck'], stale: ['old.js: readOld'], unheard: ['cards.js: readCard', 'notes.js: readNote'] });
  assert.deepEqual(afterErrors({ 'cards.js: readCard': DROPPED('components/Deck.jsx', 'dropped'),
    'decks.js: readDeck': 'nothing of a paper', 'notes.js: readNote': GAP('shown stale') }, reads, planted),
  { unsaid: [], stale: [], unheard: [] });
});

// Kept as todo: it runs, and is red while a gap is listed (reported 2026-12-05, not decided yet).
test('no read keeps showing what a papers or memory change altered', { todo: 'gaps reported 2026-12-05, not decided yet' }, () => {
  assert.deepEqual(Object.keys(AFTER_A_CHANGE).filter((key) => AFTER_A_CHANGE[key].gap), []);
});
