// Run after staging, or point ANTIGRAVITY_PROXY_TEST_ROOT at an installed runtime.
import assert from 'node:assert/strict';
import { randomUUID, randomBytes } from 'node:crypto';
import fs from 'node:fs/promises';
import http from 'node:http';
import https from 'node:https';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const runtime = process.env.ANTIGRAVITY_PROXY_TEST_ROOT ?? fileURLToPath(new URL('../rn/.staging-cache/antigravity-proxy/', import.meta.url));
const load = createRequire(path.join(runtime, 'package.json'));

test('all 72 published IDs resolve; catalog IDs and placeholders select the same stream and effort', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'yr-agy-picker-'));
  const calls = [];
  const catalogRequests = [];
  const vendor = { displayName: 'Vendor', model: 'MODEL_PLACEHOLDER_M20' };
  const vendorGroup = { displayName: 'Vendor group', supportedThinkingLevels: [] };
  const fixture = http.createServer(async (req, res) => {
    if (req.url === '/v1internal:fetchAvailableModels') {
      catalogRequests.push(req.url);
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ models: { vendor }, groupedModels: { vendorGroup },
        agentModelSorts: [{ groups: [{ modelIds: ['vendor'] }] }] }));
      return;
    }
    if (req.url !== '/v1/chat/completions') { res.writeHead(404).end(); return; }
    const bytes = []; for await (const chunk of req) bytes.push(chunk);
    const body = JSON.parse(Buffer.concat(bytes));
    calls.push(body);
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    const chunk = (delta, finish_reason) => res.write(`data: ${JSON.stringify({ id: 'test', object: 'chat.completion.chunk',
      model: body.model, choices: [{ index: 0, delta, finish_reason }] })}\n\n`);
    chunk({ role: 'assistant', reasoning_content: 'test-thought' }, null);
    chunk({ content: 'test-stream-ok' }, null);
    if (body.tools?.length) {
      chunk({ tool_calls: [{ index: 0, id: 'call_1', type: 'function', function: { name: 'lookup', arguments: '{"q":"a"}' } }] }, null);
    }
    chunk({}, body.tools?.length ? 'tool_calls' : 'stop');
    res.end('data: [DONE]\n\n');
  });
  await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
  const origin = `http://127.0.0.1:${fixture.address().port}`;
  // Supply upstream catalog metadata from the fixture. No Google account or
  // external provider is used; any misrouted generation gets a 404 here.
  t.mock.method(https, 'request', (url, options, done) => http.request(origin + url.pathname, options, done));
  const { startStandaloneService } = load('./dist/standaloneService.js');
  const { resolveConfiguredSubagentModel } = load('./dist/proxy/subagentModels.js');
  const levels = ['low', 'medium', 'high', 'xhigh', 'max'];
  const families = Array.from({ length: 16 }, (_, i) => i === 15 ? 'deepseek-v4.1-flash' : `test-${i}`);
  const rows = families.flatMap((family, i) => levels.slice(0, i < 8 ? 4 : 5).map(effort => ({
    name: `models/router-${i}-${effort}`, displayName: `${family} (${effort})`, externalModelName: family,
    apiUrl: `${origin}/v1/chat/completions`, apiKey: 'local-test-key', provider: 'custom', apiFormat: 'openai',
    supportsThinking: true, enabled: true, youngRouter: true, effortGroup: family, reasoningEffort: effort,
  })));
  let service;
  try {
    await fs.writeFile(path.join(dir, 'custom_models.json'), JSON.stringify({ models: rows }), { mode: 0o600 });
    const reservation = http.createServer();
    await new Promise(resolve => reservation.listen(0, '127.0.0.1', resolve));
    const port = reservation.address().port;
    await new Promise(resolve => reservation.close(resolve));
    service = await startStandaloneService({ dataDirectory: dir, port, instance: randomUUID(), token: randomBytes(32).toString('hex') });
    const post = (method, body) => fetch(`http://127.0.0.1:${service.port}/v1internal:${method}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(8000),
    });
    const catalog = await (await post('fetchAvailableModels', {})).json();
    assert.deepEqual(catalogRequests, ['/v1internal:fetchAvailableModels']);
    assert.deepEqual(catalog.models.vendor, vendor);
    assert.deepEqual(catalog.groupedModels.vendorGroup, vendorGroup);
    assert.equal(Object.keys(catalog.models).length, 73);
    assert.equal(Object.keys(catalog.groupedModels).length, 17);
    const enums = new Set();
    for (const [family, group] of Object.entries(catalog.groupedModels)) {
      if (family === 'vendorGroup') continue;
      for (const { thinkingSuffix } of group.supportedThinkingLevels) {
        const id = `${family}-${thinkingSuffix}`;
        const row = resolveConfiguredSubagentModel(rows, id);
        assert.equal(row.externalModelName, group.displayName); assert.equal(row.reasoningEffort, thinkingSuffix);
        assert.ok(catalog.agentModelSorts[0].groups[0].modelIds.includes(id));
        enums.add(catalog.models[id].model);
      }
    }
    assert.equal(enums.size, 72); assert.ok(!enums.has(vendor.model));
    for (const [id, effort, tools] of [
      ['custom-deepseek-v4-1-flash-low', 'low', []],
      ['custom-deepseek-v4-1-flash-max', 'max', [{ functionDeclarations: [{ name: 'lookup', parameters: { type: 'object' } }] }]],
      [catalog.models['custom-deepseek-v4-1-flash-max'].model, 'max', []],
    ]) {
      const count = calls.length;
      const response = await post('streamGenerateContent?alt=sse', { model: id, request: {
        contents: [{ role: 'user', parts: [{ text: 'test' }] }], tools,
      } });
      assert.equal(response.status, 200);
      const stream = await response.text();
      assert.match(stream, /test-thought/); assert.match(stream, /test-stream-ok/);
      assert.deepEqual([...stream.matchAll(/"finishReason"\s*:\s*"(\w+)"/g)].map(m => m[1]), ['STOP']);
      assert.equal(calls.length, count + 1);
      assert.equal(calls[count].model, 'deepseek-v4.1-flash'); assert.equal(calls[count].reasoning_effort, effort);
      if (tools.length) { assert.equal(calls[count].tools[0].function.name, 'lookup'); assert.match(stream, /"functionCall"/); }
    }

    // An already-open conversation may retain a named tier removed by sync.
    const savedPath = path.join(dir, 'custom_models.json');
    const saved = JSON.parse(await fs.readFile(savedPath, 'utf8'));
    saved.models = saved.models.filter(row => row.externalModelName !== 'deepseek-v4.1-flash' || row.reasoningEffort !== 'max');
    await fs.writeFile(savedPath, JSON.stringify(saved), { mode: 0o600 });
    const refreshed = await (await post('fetchAvailableModels', {})).json();
    assert.ok(!refreshed.models['custom-deepseek-v4-1-flash-max']);
    const before = calls.length;
    const response = await post('streamGenerateContent?alt=sse', { model: 'custom-deepseek-v4-1-flash-max', request: {
      contents: [{ role: 'user', parts: [{ text: 'test' }] }],
    } });
    assert.equal(response.status, 200);
    assert.match(await response.text(), /"finishReason"\s*:\s*"STOP"/);
    assert.equal(calls.length, before + 1);
    assert.equal(calls[before].model, 'deepseek-v4.1-flash');
    assert.equal(calls[before].reasoning_effort, 'max');
  } finally {
    await service?.stop();
    await new Promise(resolve => fixture.close(resolve));
    await fs.rm(dir, { recursive: true, force: true });
  }
});

test('names differing by case, punctuation, or a level suffix stay distinct', () => {
  const { catalogModelSlug } = load('./dist/proxy/modelCatalog.js');
  const { resolveConfiguredSubagentModel } = load('./dist/proxy/subagentModels.js');
  const rows = ['Case.A', 'case-a'].flatMap(family => ['low', 'max'].map(level => ({
    name: `models/${family}-${level}`, externalModelName: family, effortGroup: family, reasoningEffort: level, youngRouter: true,
  })));
  rows.push({ name: 'models/plain-high', externalModelName: 'case-a-max', youngRouter: true });
  const ids = rows.map(row => catalogModelSlug(row, rows));
  assert.equal(new Set(ids).size, rows.length);
  for (const [i, id] of ids.entries()) assert.equal(resolveConfiguredSubagentModel([...rows].reverse(), id), rows[i]);
  assert.equal(ids[0].slice(0, -4), ids[1].slice(0, -4));
  assert.equal(ids[2].slice(0, -4), ids[3].slice(0, -4));
});
