// The harness's fresh() (harness/load.mjs) when a transform is slow: a stand-in for React still being transformed when
// the Library's own import of react reached it was evaluated twice, the test's mount from one copy and the Library's hooks
// from the other (in CI: "Cannot read properties of null (reading 'index')"). The stand-in and library.js are each one
// module per fresh(), and the Library draws.
import test, { after } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { loader } from './harness/load.mjs';

const slow = [fileURLToPath(new URL('harness/standin.mjs', import.meta.url)), fileURLToPath(new URL('../src/library.js', import.meta.url))];
const load = await loader({
  name: 'slow-transform',
  async transform(code, id) {
    if (!slow.includes(id)) return null;
    await new Promise((resolve) => setTimeout(resolve, 30));
    return `${code}\nglobalThis.evaluated.push(${JSON.stringify(id)});`;
  },
});
after(() => load.close());

test('fresh() gives the test the stand-in and library.js the Library imports, however slow their transform', async () => {
  const kept = Object.getOwnPropertyDescriptor(globalThis, 'fetch');
  globalThis.fetch = () => new Promise(() => {});
  try {
    for (let i = 0; i < 3; i += 1) {
      globalThis.evaluated = [];
      const { Library, mount, jsx } = await load.fresh();
      assert.deepEqual(globalThis.evaluated.toSorted(), slow.toSorted()); // each once
      assert.ok(mount([jsx(Library, { project: { id: 'p1' } }, 'p1')]).hosts().length > 0);
    }
  } finally {
    if (kept) Object.defineProperty(globalThis, 'fetch', kept); else delete globalThis.fetch;
    delete globalThis.evaluated;
  }
});
