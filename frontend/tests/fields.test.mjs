// Design review X: every text field in the window says which rule keeps what is typed in it from an answer. Either its
// tag makes it read-only (readOnly= or disabled=) while its request is under way, or it is listed below with the reason
// no answer replaces, clears or closes it over newer text. A new text field fails here until it does one or the other.
// Design review AF: a component that draws a text field for others (CommitField, FolderField, Passphrase) is a field at
// each place it is used, since each form decides whether its answer closes it; and a form whose field goes read-only is
// closed, and its fields written, only by its answer: its other buttons are busy with it (design review U's rule C).
// An editable surface is a text field too: any tag with contentEditable (not false), and a rich-text editor's content
// (EditorContent). Neither goes read-only by its tag (a readOnly or disabled on it counts for nothing), so each is listed
// with its rule. What it does not see: contentEditable spread in from a variable ({...props}), given through
// React.createElement or set in code (ref.current.contentEditable = ...), and another editor's content under another
// name (Slate's Editable): such a field is named in FIELDS when it comes. Every .jsx under src is read but the ui kit's;
// a field is named by its file from components/ (one in src/App.jsx is ../App.jsx's).
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const SRC = join(dirname(fileURLToPath(import.meta.url)), '..', 'src');
const DIR = join(SRC, 'components');
const COMMITTED = 'CommitField: its commit\'s answer leaves it drawn, and a saved value replaces its text only if nothing was typed since';
// file: the field's id as written (or its tag's first attribute) -> why no answer changes it over newer text
const OTHER_RULE = {
  'ConversationView.jsx: composer': 'the message box: a failed send is given back in front of what was typed since (Composer.submit)',
  'Backups.jsx: {id}': 'Passphrase\'s own field: each use says its rule',
  'Governance.jsx: {`${name}-venue`}': 'HoldsChoice: inside its fieldset, disabled by the form that draws it while its request is under way',
  'Governance.jsx: allowlist-add': 'cleared after its add only if it still holds what was added',
  'Providers.jsx: {`key-${provider.name}`}': 'cleared after its save only if it still holds the key saved; its card is the same card in every group',
  'Backups.jsx: restore-file': 'no request answers into it: Restore opens the confirmation',
  'Library.jsx: {id}': 'the search field: results never write it',
  'Providers.jsx: {`pick-${provider.name}`}': 'a filter: nothing is sent',
  'Providers.jsx: {`per-model-${provider.name}`}': 'a filter: nothing is sent',
  'Settings.jsx: subagent-add': 'cleared in the press that adds it, never by an answer; nothing is added, or cleared, while a change is saved',
  // each use of a shared field
  'Backups.jsx: <FolderField label={t(\'folder.label\')} v': 'a full backup\'s folder: its form stays; only the researcher\'s own choice in the folder dialog replaces it',
  'ProjectExport.jsx: <FolderField label={t(\'folder.label\')} v': 'an export\'s folder: its form stays; only the researcher\'s own choice in the folder dialog replaces it',
  'Backups.jsx: full-backup-passphrase': 'given back after a refused start unless another was typed since; its form stays',
  'Backups.jsx: restore-passphrase': 'no request answers into it: Restore opens the confirmation',
  'ProjectExport.jsx: export-passphrase': 'given back after a refused start unless another was typed since; sent only while it is shown',
  'Governance.jsx: project-review-venue': COMMITTED,
  'Providers.jsx: {`window-${provider.name}`}': COMMITTED,
  'Providers.jsx: {`w-${provider.name}-${m.id}`}': COMMITTED,
  'Settings.jsx: conversation-budget': COMMITTED,
  'Settings.jsx: subagents-at-once': COMMITTED,
  'Settings.jsx: subagents-tool-calls': COMMITTED,
  'Settings.jsx: subagents-effort-cap': COMMITTED,
  'Settings.jsx: project-name': COMMITTED,
  'Settings.jsx: project-venue': COMMITTED,
  'Settings.jsx: project-citation-style': COMMITTED,
  'Settings.jsx: project-budget': COMMITTED,
  'Settings.jsx: {`${prefix}-${name}`}': COMMITTED,
  'Settings.jsx: {`role-${role}`}': COMMITTED,
};
// file: a button's label -> why it may be pressed while its form's request is under way
const NOT_BUSY = {
  'Memory.jsx: memory.cancel': 'closes an editor the answer\'s reread closes too; Edit is busy, so none opens before the answer',
  // around the form, in the component that draws it (recheck r9)
  'Memory.jsx: Row <Button> memory.cancel': 'the same Cancel, inside its form (above)',
  'Memory.jsx: Proposal <Button> memory.cancel': 'the same Cancel, inside its form (above)',
  'Sidebar.jsx: NewProjectDialog <Dialog>': 'its onOpenChange refuses to close while its request is under way',
  'Sidebar.jsx: RenameDialog <Dialog>': 'its onOpenChange refuses to close while its request is under way',
  'ModelPicker.jsx: ModelPicker <Popover>': 'its onOpenChange refuses to close while a window is saved',
};

// every opening tag of these names, whole, with its line
function tags(source, names) {
  const found = [];
  for (const start of source.matchAll(new RegExp(`<(?:${names})\\b`, 'g'))) {
    let depth = 0; let end = start.index;
    for (; end < source.length; end += 1) {
      const c = source[end];
      if (c === '{') depth += 1; else if (c === '}') depth -= 1;
      else if (c === '>' && depth === 0) break;
    }
    found.push({ tag: source.slice(start.index, end + 1), at: start.index, after: source.slice(end + 1, end + 120),
      line: source.slice(0, start.index).split('\n').length });
  }
  return found;
}
// A shared field component (one that draws a text field for others) is named here, so each use is checked: a new one
// that forwards readOnly to its Input passes at its definition, and must be added (the batch I review).
const FIELDS = 'Input|Textarea|textarea|input|CommitField|FolderField|Passphrase|EditorContent';
const JSX = readdirSync(SRC, { recursive: true }).filter((name) => name.endsWith('.jsx'));
const files = () => JSX.filter((name) => !name.startsWith(`components${sep}ui${sep}`))
  .map((name) => [relative(DIR, join(SRC, name)), readFileSync(join(SRC, name), 'utf8')]);
// An editable surface: a tag made editable, or a rich-text editor's content.
const editable = (tag) => /^<EditorContent\b/.test(tag) || /\bcontentEditable\b(?!=(\{false\}|"false"))/i.test(tag);
// The text fields' opening tags: each named in FIELDS (or in also), and every editable surface.
const fields = (source, also = '') => tags(source, '[A-Za-z][\\w.]*').filter(({ tag }) =>
  new RegExp(`^<(?:${FIELDS}${also})\\b`).test(tag) || editable(tag));
const text = (tag) => !/type="(file|checkbox|radio|range)"/.test(tag);
// readOnly and disabled do nothing on an editable surface, so it is never read-only by its tag.
const locked = (tag) => !editable(tag) && /\b(readOnly|disabled)=/.test(tag);

// The text fields of sources ([file, source] pairs) that neither go read-only nor are listed in rules, and the listed
// ones found.
function unruledFields(sources, rules) {
  const unruled = []; const used = new Set();
  for (const [file, source] of sources) {
    for (const { tag, line } of fields(source)) {
      if (!text(tag)) continue;
      const id = /\bid=("([^"]*)"|\{[^\n]*?\}(?=[\s/>]))/.exec(tag);
      const key = `${file}: ${id ? id[2] ?? id[1] : tag.slice(0, 40)}`;
      if (locked(tag)) continue;
      if (rules[key]) { used.add(key); continue; }
      unruled.push(`${file}:${line} ${key}`);
    }
  }
  return { unruled, used };
}

test('every text field keeps what is typed in it from an answer, by one of the two rules', () => {
  const sources = files();
  assert.ok(sources.some(([file]) => file === `..${sep}App.jsx`), 'the files outside components/ are read');
  assert.ok(JSX.some((name) => name.startsWith(`components${sep}ui${sep}`)), 'src is read at every depth (only the ui kit is deeper today)');
  assert.ok(!sources.some(([file]) => file.startsWith(`ui${sep}`)), 'the ui kit is not');
  const { unruled, used } = unruledFields(sources, OTHER_RULE);
  assert.deepEqual(unruled, [], 'text fields that neither go read-only while their request is under way nor are listed with their rule');
  assert.deepEqual(Object.keys(OTHER_RULE).filter((key) => !used.has(key)), [], 'listed fields that no longer exist');
});

test('an editable surface is a text field, never read-only by its tag: each is listed with its rule', () => {
  const editor = [['Draft.jsx', '<div className="page" contentEditable onInput={typed} />\n'
    + '<EditorContent editor={editor} />\n<span contentEditable={false}>{chip}</span>\n<p>{text}</p>']];
  const [surface, content] = ['Draft.jsx: <div className="page" contentEditable on', 'Draft.jsx: <EditorContent editor={editor} />'];
  assert.deepEqual(unruledFields(editor, {}).unruled, [`Draft.jsx:1 ${surface}`, `Draft.jsx:2 ${content}`]);
  const listed = unruledFields(editor, { [surface]: 'a rule', [content]: 'a rule' });
  assert.deepEqual([listed.unruled, [...listed.used]], [[], [surface, content]]);
  const inert = [['Draft.jsx', '<EditorContent id="draft" editor={editor} readOnly={saving} />\n'
    + '<div id="page" contentEditable="true" readOnly={busy} disabled={busy} />']]; // neither attribute stops typing there
  assert.deepEqual(unruledFields(inert, {}).unruled, ['Draft.jsx:1 Draft.jsx: draft', 'Draft.jsx:2 Draft.jsx: page']);
});

test('a form whose field goes read-only while its request is under way is closed only by its answer', () => {
  const pressable = []; const used = new Set();
  for (const [file, source] of files()) {
    for (const open of source.matchAll(/<form\b/g)) {
      const form = source.slice(open.index, source.indexOf('</form>', open.index));
      if (!fields(form, '|HoldsChoice').some(({ tag }) => text(tag) && locked(tag))) continue;
      for (const { tag, after, at } of tags(form, 'Button|button')) {
        if (/\bdisabled=(?!\{false\})/.test(tag)) continue; // the batch I review: a plain button counts, and disabled={false} is not busy
        const key = `${file}: ${/t\('([^']+)'/.exec(after)?.[1] ?? tag.slice(0, 40)}`;
        if (NOT_BUSY[key]) { used.add(key); continue; }
        pressable.push(`${file}:${source.slice(0, open.index + at).split('\n').length} ${key}`);
      }
    }
  }
  assert.deepEqual(pressable, [], 'buttons that can be pressed while their form\'s request is under way');
  assert.deepEqual(Object.keys(NOT_BUSY).filter((key) => !/ <\w/.test(key) && !used.has(key)), [], 'listed buttons that no longer exist');
});

// Recheck r9: the controls around such a form count too. In the component that draws it, every other text field is
// read-only with it (a filter included: the answer may clear it), and every control that can close the form or write
// its fields (onClick, onSelect, onPick, onOpenChange) is busy, or listed. A close control drawn by another component
// (the import's toggle is LocalHelperSection's) is not seen here: its scenario holds it.
test('a form whose field goes read-only is closed only by its answer, whatever around it could close it', () => {
  const live = []; const used = new Set(Object.keys(NOT_BUSY).filter((key) => !/ <\w/.test(key)));
  for (const [file, source] of files()) {
    const starts = [...source.matchAll(/^(?:export )?function \w+\(/gm)].map((m) => m.index);
    const seen = new Set();
    for (const open of source.matchAll(/<form\b/g)) {
      const form = source.slice(open.index, source.indexOf('</form>', open.index));
      if (!fields(form, '|HoldsChoice').some(({ tag }) => text(tag) && locked(tag))) continue;
      const from = Math.max(...starts.filter((at) => at < open.index));
      if (seen.has(from)) continue;
      seen.add(from);
      const part = source.slice(from, starts.find((at) => at > open.index) ?? source.length);
      const name = /function (\w+)/.exec(part)[1];
      for (const { tag } of fields(part)) if (text(tag) && !locked(tag)) live.push(`${file}: ${name} ${tag.slice(0, 50)}`);
      for (const { tag, after } of tags(part, '[A-Za-z][\\w.]*')) {
        if (!/\bon(Click|Select|Pick|OpenChange)=/.test(tag) || /\bdisabled=(?!\{false\})/.test(tag)) continue;
        const type = /^<([\w.]+)/.exec(tag)[1];
        const label = /^(Button|button)$/.test(type) && /t\('([^']+)'/.exec(after)?.[1];
        const key = `${file}: ${name} <${type}>${label ? ` ${label}` : ''}`;
        if (NOT_BUSY[key]) { used.add(key); continue; }
        live.push(key);
      }
    }
  }
  assert.deepEqual(live, [], 'fields or controls around a form that can change it while its request is under way');
  assert.deepEqual(Object.keys(NOT_BUSY).filter((key) => !used.has(key)), [], 'listed controls that no longer exist');
});

// Harold, 2026-11-22 (batch J's concern c): rule C covers a form's non-text fields too. Every choice inside a form (a
// radio, a checkbox, a select) is disabled while its form's request is under way, or listed with why its answer
// cannot be shown under another choice. It sees that a disabled= is there, not that it is the busy flag, and only
// choices written inside the <form> tag (not a Segmented, nor one drawn by another component): scenarios hold those.
const CHOICES = {
  'ProjectExport.jsx: export.memory': 'the export\'s form stays and its answer writes none of its fields; the run says what it was asked',
};
test('a form\'s choices are busy while its request is under way, or listed', () => {
  const live = []; const used = new Set();
  for (const [file, source] of files()) {
    for (const open of source.matchAll(/<form\b/g)) {
      const form = source.slice(open.index, source.indexOf('</form>', open.index));
      for (const { tag, after } of tags(form, 'input|select|Select|Checkbox|Switch|RadioGroup')) {
        if (/^<input\b/.test(tag) && !/type="(radio|checkbox)"/.test(tag)) continue;
        if (/\bdisabled=(?!\{false\})/.test(tag)) continue;
        const key = `${file}: ${/t\('([^']+)'/.exec(after)?.[1] ?? /\bname="([^"]+)"/.exec(tag)?.[1] ?? tag.slice(0, 40)}`;
        if (CHOICES[key]) { used.add(key); continue; }
        live.push(key);
      }
    }
  }
  assert.deepEqual(live, [], 'choices that can change while their form\'s request is under way');
  assert.deepEqual(Object.keys(CHOICES).filter((key) => !used.has(key)), [], 'listed choices that no longer exist');
});
