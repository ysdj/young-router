// Run after staging, or point ANTIGRAVITY_PROXY_TEST_ROOT at an installed runtime.
import assert from 'node:assert/strict';
import { randomUUID, randomBytes } from 'node:crypto';
import { EventEmitter, once } from 'node:events';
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
  const requestHeaders = [];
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
    requestHeaders.push(req.headers);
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
    supportsThinking: true, supportsVision: true, enabled: true, youngRouter: true, effortGroup: family, reasoningEffort: effort,
    contextWindow: i === 0 ? 65536 : 1000000, maxOutputTokens: 32768,
    ...(i === 1 ? { compactionThresholdPercent: 20 } : {}),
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
    const checkpoint = entry => JSON.parse(entry.modelExperiments.experiments.CASCADE_USE_EXPERIMENT_CHECKPOINTER.stringValue);
    const managed = catalog.models['custom-deepseek-v4-1-flash-max'];
    assert.equal(managed.maxTokens, 1000000);
    assert.equal(managed.maxOutputTokens, 32768);
    assert.deepEqual(checkpoint(managed), { tokenThreshold: 50000 });
    const narrow = catalog.models['custom-test-0-low'];
    assert.equal(narrow.maxTokens, 65536);
    assert.equal(narrow.modelExperiments, undefined);
    assert.deepEqual(checkpoint(catalog.models['custom-test-1-low']), { maxTokenLimit: 966208, tokenThreshold: 200000 });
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

    const media = { inlineData: { mimeType: 'image/png', data: 'AAAA' } };
    const images = await post('streamGenerateContent?alt=sse', { model: 'custom-deepseek-v4-1-flash-low', request: {
      contents: [
        { role: 'user', parts: [{ text: 'Inspect' }, media] },
        { role: 'model', parts: [{ functionCall: { id: 'shot', name: 'capture', args: {} } }] },
        { role: 'user', parts: [{ functionResponse: { id: 'shot', name: 'capture', response: { ok: true }, parts: [media, media] } }] },
        { role: 'user', parts: [{ text: 'New upload' }, media] },
      ],
    } });
    assert.equal(images.status, 200);
    assert.match(await images.text(), /"finishReason":"STOP"/);
    assert.equal(requestHeaders.at(-1)['x-young-router-client'], 'antigravity');
    assert.equal(requestHeaders.at(-1)['x-young-router-antigravity-tool-media'], '3');
    const translated = calls.at(-1).messages;
    assert.deepEqual(translated.map(msg => msg.role), ['user', 'assistant', 'tool', 'user', 'user']);
    assert.equal(translated[2].tool_call_id, 'shot');
    assert.equal(translated[3].content.filter(part => part.type === 'image_url').length, 2);
    assert.equal(translated[4].content.find(part => part.type === 'text').text, 'New upload');

    // This exceeds the bridge's rough byte estimate for the narrow model.
    // The managed router must still get the original task and file result.
    const source = 'local source marker\n' + ' line from source\n'.repeat(15_000);
    const resume = await post('streamGenerateContent?alt=sse', { model: 'custom-test-0-low', request: {
      contents: [
        { role: 'user', parts: [{ text: 'Use the local source to finish the draft.' }] },
        { role: 'model', parts: [{ functionCall: { id: 'source', name: 'read_file', args: {} } }] },
        { role: 'user', parts: [{ functionResponse: { id: 'source', name: 'read_file', response: { text: source } } }] },
        { role: 'user', parts: [{ text: 'continue' }] },
      ],
      tools: [{ functionDeclarations: [{ name: 'read_file', parameters: { type: 'object' } }] }],
    } });
    assert.equal(resume.status, 200);
    assert.match(await resume.text(), /"finishReason":"STOP"/);
    const replay = calls.at(-1);
    assert.deepEqual(replay.messages.map(msg => msg.role), ['user', 'assistant', 'tool', 'user']);
    assert.equal(replay.messages[2].tool_call_id, 'source');
    assert.equal(JSON.parse(replay.messages[2].content).text, source);
    assert.equal(replay.tools[0].function.name, 'read_file');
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

test('native routes leave timeouts and retries to Young Router', async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'yr-agy-stream-'));
  const calls = [];
  const requestHeaders = [];
  const upstream = new EventEmitter();
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const fixture = http.createServer(async (req, res) => {
    const bytes = [];
    for await (const chunk of req) bytes.push(chunk);
    const { model, messages } = JSON.parse(Buffer.concat(bytes));
    const scenario = messages.at(-1).content;
    calls.push([model, scenario]);
    requestHeaders.push(req.headers);
    if (scenario === 'unavailable') { res.writeHead(503).end(); return; }
    if (scenario === 'slow') await wait(220);
    if (res.destroyed) return;
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    res.write('data: {"choices":[{"delta":{"content":"first"},"finish_reason":null}]}\n\n');
    if (scenario === 'cancel') { res.once('close', () => upstream.emit('cancelled')); return; }
    if (scenario === 'slow') await wait(100);
    res.end('data: {"choices":[{"delta":{"content":"last"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n');
  });
  await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
  const { startStandaloneService } = load('./dist/standaloneService.js');
  const { catalogModelSlug } = load('./dist/proxy/modelCatalog.js');
  const base = {
    apiUrl: `http://127.0.0.1:${fixture.address().port}/v1/chat/completions`,
    apiKey: 'local-test-key', provider: 'custom', apiFormat: 'openai',
  };
  const managed = { ...base, name: 'models/routed', displayName: 'Routed', externalModelName: 'routed',
    youngRouter: true, idleTimeout: 50, timeout: 100, retryBudgetMs: 140, fallbackModels: ['models/direct'] };
  const direct = { ...base, name: 'models/direct', displayName: 'Direct', externalModelName: 'direct',
    idleTimeout: 50, timeout: 100, retryBudgetMs: 140, maxRetries: 0 };
  const rows = [managed, direct];
  let service;
  try {
    await fs.writeFile(path.join(dir, 'custom_models.json'), JSON.stringify({ models: rows }), { mode: 0o600 });
    const reservation = http.createServer();
    await new Promise(resolve => reservation.listen(0, '127.0.0.1', resolve));
    const port = reservation.address().port;
    await new Promise(resolve => reservation.close(resolve));
    service = await startStandaloneService({ dataDirectory: dir, port, instance: randomUUID(), token: randomBytes(32).toString('hex') });
    const generate = (row, scenario, signal = AbortSignal.timeout(4000)) => fetch(`http://127.0.0.1:${port}/v1internal:streamGenerateContent?alt=sse`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
      body: JSON.stringify({ model: catalogModelSlug(row, rows), request: {
        contents: [{ role: 'user', parts: [{ text: scenario }] }],
      } }),
    });

    const slow = await generate(managed, 'slow');
    assert.equal(slow.status, 200);
    assert.match(await slow.text(), /"text":"first"[\s\S]*"text":"last".*"finishReason":"STOP"/);
    assert.deepEqual(calls, [['routed', 'slow']]);

    for (let i = 0; i < 4; i++) {
      const unavailable = await generate(managed, 'unavailable');
      assert.equal(unavailable.status, 503);
      assert.match(await unavailable.text(), /Upstream returned HTTP 503/);
      assert.equal(calls.length, 2 + i);
    }
    const recovered = await generate(managed, 'recovered');
    assert.equal(recovered.status, 200);
    assert.match(await recovered.text(), /"finishReason":"STOP"/);
    assert.deepEqual(calls.slice(1), [
      ...Array.from({ length: 4 }, () => ['routed', 'unavailable']), ['routed', 'recovered'],
    ]);

    const directTimeout = await generate(direct, 'slow');
    assert.equal(directTimeout.status, 504);
    assert.match(await directTimeout.text(), /idle timeout/);
    assert.deepEqual(calls.at(-1), ['direct', 'slow']);
    assert.equal(requestHeaders.at(-1)['x-young-router-client'], undefined);

    const client = new AbortController();
    const cancelled = await generate(managed, 'cancel', AbortSignal.any([client.signal, AbortSignal.timeout(4000)]));
    assert.equal(cancelled.status, 200);
    const closed = once(upstream, 'cancelled', { signal: AbortSignal.timeout(4000) });
    client.abort();
    await closed;
    assert.deepEqual(calls.slice(7), [['routed', 'cancel']]);
  } finally {
    await service?.stop();
    fixture.closeAllConnections();
    await new Promise(resolve => fixture.close(resolve));
    await fs.rm(dir, { recursive: true, force: true });
  }
});
