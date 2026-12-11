#!/usr/bin/env node
// Assemble the bridge from its own source. No network, package manager, or
// upstream checkout participates in this step.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..');
const SOURCE = path.join(HERE, 'src');

function option(args) {
  let output = path.join(ROOT, 'young_router', 'adapters', 'antigravity-proxy');
  for (let index = 0; index < args.length; index += 1) {
    if (args[index] === '--output' && args[index + 1]) {
      output = path.resolve(args[++index]);
    } else {
      throw new Error(`Unknown or incomplete option: ${args[index]}`);
    }
  }
  return output;
}

const output = option(process.argv.slice(2));
fs.rmSync(output, { recursive: true, force: true });
fs.mkdirSync(path.join(output, 'dist'), { recursive: true });
fs.mkdirSync(path.join(output, 'scripts'), { recursive: true });

for (const name of fs.readdirSync(SOURCE)) {
  if (!name.endsWith('.js') || name === 'service.js') continue;
  fs.copyFileSync(path.join(SOURCE, name), path.join(output, 'dist', name));
}
fs.copyFileSync(path.join(SOURCE, 'service.js'), path.join(output, 'dist', 'standaloneService.js'));
fs.copyFileSync(path.join(HERE, 'desktop-service.mjs'), path.join(output, 'scripts', 'desktop-service.mjs'));
fs.writeFileSync(path.join(output, 'package.json'), '{"private":true,"type":"commonjs"}\n');
console.log(`[antigravity_bridge] built ${output}`);
