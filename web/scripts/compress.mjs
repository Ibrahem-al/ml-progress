// Writes .br and .gz copies beside the built assets. A server that can send them (the native macOS one)
// does; others serve the plain files. Only assets/: their names change with their content.
import { readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { brotliCompressSync, gzipSync, constants } from 'node:zlib';

const dir = fileURLToPath(new URL('../dist/assets/', import.meta.url));
for (const name of readdirSync(dir).filter((f) => /\.(js|css|svg)$/.test(f))) {
  const data = readFileSync(join(dir, name));
  writeFileSync(join(dir, name + '.br'), brotliCompressSync(data, { params: { [constants.BROTLI_PARAM_QUALITY]: 11 } }));
  writeFileSync(join(dir, name + '.gz'), gzipSync(data, { level: 9 }));
}
