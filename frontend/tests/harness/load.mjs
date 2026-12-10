// The real Library, AddMenu and Paper bodies (and library.js), loaded through Vite's server, the tool the frontend
// already builds and tests with (as tests/memory.test.mjs and tests/hooks.test.mjs draw components), on the stand-in for
// React (standin.mjs): react and its JSX runtimes resolve to the stand-in, the ui components to host elements named for
// them, an icon to nothing, and Parts.jsx to the Paper it would load. No config file is read and nothing is written.
// fresh() gives a new module graph each time: the Library's stores are its module's, so each scenario starts anew.
import { readdirSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { createServer } from 'vite';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.join(here, '..', '..');
const src = path.join(root, 'src');
const standin = path.join(here, 'standin.mjs');

// The names the source imports from a module it stubs.
function names(module) {
  const found = new Set();
  for (const entry of readdirSync(src, { recursive: true })) {
    if (!/\.jsx?$/.test(entry)) continue;
    for (const m of readFileSync(path.join(src, entry), 'utf8').matchAll(/import\s*\{([^}]*)\}\s*from\s*'([^']+)'/g)) {
      if (m[2] === module) for (const part of m[1].split(',')) { const name = part.trim().split(/\s+as\s+/)[0]; if (name) found.add(name); }
    }
  }
  return found;
}

const stubs = {
  name: 'library-scenarios-stubs',
  enforce: 'pre',
  resolveId(id) {
    if (/^react(\/jsx-(dev-)?runtime)?$/.test(id)) return standin;
    if (id === 'lucide-react' || id.startsWith('@/components/ui/')) return `\0ui:${id}`;
    if (id === '@/lib/utils') return '\0cn';
    if (id.startsWith('@/')) return path.join(src, id.slice(2));
    if (/\/Parts\.jsx$/.test(id)) return '\0parts';
    if (id === '@radix-ui/react-dialog') return '\0drawer'; // Shell's drawer, as host elements
    return null;
  },
  load(id) {
    if (id === '\0cn') return 'export const cn = (...a) => a.filter((x) => typeof x === "string").join(" ");';
    if (id === '\0parts') return `export { Paper } from ${JSON.stringify(path.join(src, 'components', 'Paper.jsx'))};\n`
      + `import { jsx } from ${JSON.stringify(standin)};\n`
      // Settings as a host element with its props, drawing nothing: what the Shell gives it can be asserted (recheck r9)
      + 'export const ZoteroBrowser = () => null; export const Settings = (props) => jsx("parts:Settings", props); export const LeftOff = () => null; export const Trace = () => null;\n'
      + 'export const Markdown = ({ children }) => children ?? null; export const markdownReady = async () => {};';
    if (id === '\0drawer') return `import { jsx } from ${JSON.stringify(standin)};\n`
      + ['Root', 'Portal', 'Overlay', 'Content', 'Title'].map((name) => `export const ${name} = (props) => jsx('drawer:${name}', props);`).join('\n');
    if (id.startsWith('\0ui:')) {
      const module = id.slice(4);
      return `import { jsx } from ${JSON.stringify(standin)};\n` + [...names(module)].map((name) => (module === 'lucide-react'
        ? `export const ${name} = () => null;` : `export const ${name} = (props) => jsx('ui:${name}', props);`)).join('\n');
    }
    return null;
  },
};

// extra: one more Vite plugin, for a test of the loading itself (tests/harness_load.test.mjs delays a transform)
export async function loader(extra) {
  const server = await createServer({
    root, configFile: false, appType: 'custom', logLevel: 'silent', plugins: [stubs, extra],
    esbuild: { jsx: 'automatic' }, ssr: { noExternal: true },
    server: { middlewareMode: true, ws: false, watch: null, hmr: false }, optimizeDeps: { noDiscovery: true, include: [] },
  });
  return {
    async fresh() {
      server.moduleGraph.invalidateAll();
      // One after the other: a module whose transform was still running when a second import of it under another URL
      // reached it was evaluated twice (the stand-in, imported here by its path and by Library.jsx as react), mount from
      // one copy and the components' hooks from the other. Once Library.jsx has loaded, library.js and the stand-in are
      // transformed in this graph, so the two loads after it are given the instances it imported (tests/harness_load.test.mjs).
      // Calls of fresh() on one loader must not overlap either: a second call's invalidation between the first's loads
      // would give the first the exports of two evaluations. Every caller awaits it before the next.
      const { Library } = await server.ssrLoadModule('/src/components/Library.jsx');
      const library = await server.ssrLoadModule('/src/library.js');
      const { mount, jsx } = await server.ssrLoadModule(standin);
      return { Library, library, mount, jsx };
    },
    // another component's module, in the graph fresh() made: its stores are that graph's
    component: (name) => server.ssrLoadModule(`/src/components/${name}.jsx`),
    close: () => server.close(),
  };
}
