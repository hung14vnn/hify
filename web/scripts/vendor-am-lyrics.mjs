// Copy the pinned @uimaxbai/am-lyrics bundle into static/ so the player loads it
// from the same origin (no runtime CDN dependency) and the service worker can
// precache it with the rest of the app files.
//
// To upgrade: npm install -D @uimaxbai/am-lyrics@<version> --save-exact && npm run build
// npm runs this script automatically before `build` (prebuild).
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const src = resolve(root, 'node_modules/@uimaxbai/am-lyrics/dist/src/am-lyrics.js');
const dest = resolve(root, 'static/vendor/am-lyrics.min.js');

let code = readFileSync(src, 'utf8');
// The npm build ships a source map comment pointing at a file we don't deploy.
code = code.replace(/^\/\/# sourceMappingURL=.*$/gm, '').trimEnd() + '\n';

mkdirSync(dirname(dest), { recursive: true });
writeFileSync(dest, code);
console.log(`vendored am-lyrics -> ${dest} (${code.length} bytes)`);
