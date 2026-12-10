// The data-folder screen (S2), drawn by the real component: a launch refused because the recorded folder lies inside
// another data folder ("inside") shows that reason's own paragraph in each language, not the fallback of a reason the
// screen does not list; and the screen's refusal of such a folder (data_folder_inside) has its own text.
import test from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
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
