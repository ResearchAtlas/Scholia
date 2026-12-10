// The data-folder screen (S2), drawn by the real component: a launch refused because the recorded folder lies inside
// another data folder ("inside") shows that reason's own paragraph in each language, not the fallback of a reason the
// screen does not list; the screen's refusal of such a folder (data_folder_inside) has its own text, which its alert
// shows after a choice is refused; and both texts differ from every other reason's.
import test, { after } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { loader } from './harness/load.mjs';
import en from '../src/i18n/en.json' with { type: 'json' };
import zhCN from '../src/i18n/zh-CN.json' with { type: 'json' };

// As React writes text into markup.
const markup = (text) => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#x27;');

test('a folder inside another data folder has its own paragraph on the screen and its own refusal text', async () => {
  const { createServer } = await import('vite');
  const { createElement: h } = await import('react');
  const { renderToStaticMarkup } = await import('react-dom/server');
  const server = await createServer({ root: fileURLToPath(new URL('..', import.meta.url)), appType: 'custom', logLevel: 'silent',
    server: { middlewareMode: true, ws: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  try {
    const { DataFolderScreen } = await server.ssrLoadModule('/src/components/DataFolderScreen.jsx');
    const { LanguageContext, loadLanguage, makeT } = await server.ssrLoadModule('/src/i18n/index.js');
    const { errorText } = await server.ssrLoadModule('/src/text.js');
    await loadLanguage('zh-CN');
    const health = { data_folder_problem: 'inside', data_folder: '/Users/r/Scholia/backups/daily/x' };
    for (const [language, catalog] of [['en', en], ['zh-CN', zhCN]]) {
      const screen = h(LanguageContext.Provider, { value: language }, h(DataFolderScreen, { health }));
      const drawn = renderToStaticMarkup(screen);
      assert.ok(drawn.includes(markup(catalog['dataFolder.inside'])), language);
      assert.ok(!drawn.includes(markup(catalog['dataFolder.unsafe'])), language);
      assert.equal(errorText(makeT(language), 'data_folder_inside'), catalog['errors.data_folder_inside'], language);
    }
    assert.notEqual(zhCN['dataFolder.inside'], en['dataFolder.inside']);
    assert.notEqual(zhCN['errors.data_folder_inside'], en['errors.data_folder_inside']);
  } finally {
    await server.close();
  }
});

test('each inside text differs from every other reason\'s text in its catalog', () => {
  for (const [language, catalog] of [['en', en], ['zh-CN', zhCN]]) {
    for (const [own, others] of [['dataFolder.inside', /^dataFolder\.(synced|unsafe|missing|foreign|newer|unchecked)$/],
      ['errors.data_folder_inside', /^errors\.data_folder_(?!inside$)/]]) {
      const same = Object.keys(catalog).filter((key) => others.test(key) && catalog[key] === catalog[own]);
      assert.deepEqual(same, [], `${language}: ${own}`);
    }
  }
});

// The real screen on the stand-in for React (harness/standin.mjs), in English: a path typed, Use this folder, the
// answer a refused choice gets; the alert then shows that code's text.
const load = await loader();
after(() => load.close());

test('a choice refused as inside shows its own text in the screen\'s alert', async () => {
  const { mount, jsx } = await load.fresh();
  const { DataFolderScreen } = await load.component('DataFolderScreen');
  const saved = { fetch: globalThis.fetch, window: globalThis.window };
  const asked = [];
  globalThis.fetch = async (path, init) => {
    asked.push([init?.method, path, JSON.parse(init?.body ?? 'null')]);
    return { ok: false, status: 400, json: async () => ({ code: 'data_folder_inside', message: 'not shown' }) };
  };
  globalThis.window = { addEventListener() {}, removeEventListener() {} };
  try {
    const ui = mount(jsx(DataFolderScreen, { health: { data_folder_problem: 'unsafe', data_folder: '/Users/r/Scholia' } }));
    const [input] = ui.find((props, type) => type === 'ui:Input');
    input.props.onChange({ target: { value: '/Users/r/Scholia/backups/daily/x' } });
    ui.draw();
    const [form] = ui.find((props, type) => type === 'form');
    form.props.onSubmit({ preventDefault() {} });
    await ui.settle();
    assert.deepEqual(asked, [['POST', '/api/data-folder', { path: '/Users/r/Scholia/backups/daily/x' }]]);
    assert.deepEqual(ui.said((props) => props.role === 'alert'), [en['errors.data_folder_inside']]);
  } finally {
    globalThis.fetch = saved.fetch;
    globalThis.window = saved.window;
  }
});
