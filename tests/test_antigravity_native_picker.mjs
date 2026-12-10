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
    const generate = (row, scenario, signal = AbortSignal.timeout(4000), fields = {}) => fetch(`http://127.0.0.1:${port}/v1internal:streamGenerateContent?alt=sse`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
      body: JSON.stringify({ model: catalogModelSlug(row, rows), request: {
        contents: [{ role: 'user', parts: [{ text: scenario }] }], ...fields,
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

    const sessionHeader = 'x-antigravity-conversation-id';
    assert.ok(requestHeaders.every(headers => headers[sessionHeader] === undefined));
    const withSession = async (row, cascade_id, sessionId) => {
      const response = await generate(row, 'session', undefined, { labels: { cascade_id }, sessionId });
      assert.match(await response.text(), /"finishReason":"STOP"/);
      return requestHeaders.at(-1)[sessionHeader];
    };
    const identity = await withSession(managed, 'first-conversation', 'transport-1');
    assert.match(identity, /^[a-f0-9]{64}$/);
    assert.equal(await withSession(managed, 'first-conversation', 'transport-2'), identity);
    assert.notEqual(await withSession(managed, 'second-conversation', 'transport-1'), identity);
    assert.equal(await withSession(direct, 'first-conversation', 'transport-1'), undefined);
  } finally {
    await service?.stop();
    fixture.closeAllConnections();
    await new Promise(resolve => fixture.close(resolve));
    await fs.rm(dir, { recursive: true, force: true });
  }
});

test('managed native streams keep tool receipts out of prose and preserve interrupted endings', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'yr-agy-transcript-'));
  const calls = [];
  const heartbeat = ': young_router keepalive sequence=1';
  let releaseHeartbeat;
  const receipt = '\n\n[Tool result for lookup]: {"output":"local fixture result"}\n\n';
  const examples = '协议示例\n```text\n[Tool result for lookup]: {"output":"quoted"}\n[Assistant]:\n```\n'
    + '> [Tool result for lookup]: quoted\n    [Tool result for lookup]: indented\n'
    + 'Inline `[Tool result for lookup]:` remains a quotation.\n';
  const routedError = { code: 'upstream_stream_idle_timeout', type: 'server_error', message: 'The upstream model route stopped sending this response.' };
  const fixture = http.createServer(async (req, res) => {
    const bytes = [];
    for await (const chunk of req) bytes.push(chunk);
    const body = JSON.parse(Buffer.concat(bytes));
    const scenario = body.messages.at(-1).content;
    calls.push(body);
    if (scenario === 'required-http-error') {
      res.writeHead(502, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: { type: 'internal_server_error', code: '502', message: 'No route returned the requested action.' } }));
      return;
    }
    if (scenario === 'waiting-for-headers') {
      const acknowledged = new Promise(resolve => { releaseHeartbeat = resolve; });
      await Promise.race([acknowledged, once(res, 'close')]);
      if (!res.destroyed) res.writeHead(522).end();
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    const chunk = (delta, finish_reason = null) => res.write(`data: ${JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] })}\n\n`);
    const text = value => { for (const character of value) chunk({ content: character }); };
    if (scenario === 'heartbeat-timeout' || scenario === 'heartbeat-call') {
      const acknowledged = new Promise(resolve => { releaseHeartbeat = resolve; });
      chunk({ reasoning_content: 'Preparing the write.' });
      if (scenario === 'heartbeat-timeout') chunk({ content: 'Unverified draft.' });
      res.write(heartbeat.slice(0, 12));
      res.write(heartbeat.slice(12) + '\r\n\r\n');
      await Promise.race([acknowledged, once(res, 'close')]);
      if (res.destroyed) return;
      if (scenario === 'heartbeat-timeout') res.end(`data: ${JSON.stringify({ error: routedError })}\n\n`);
      else {
        chunk({ tool_calls: [{ index: 0, id: 'write-1', function: { name: 'write_file', arguments: '{"Content":"draft"}' } }] });
        chunk({}, 'tool_calls');
        res.end('data: [DONE]\n\n');
      }
      return;
    }
    if (scenario === 'error-before-output') {
      const error = { ...routedError, code: '504' }; // LiteLLM serializes the HTTP code as a string.
      res.end(`data: ${JSON.stringify({ error })}\n\ndata: [DONE]\n\n`);
      return;
    }
    if (scenario === 'empty' || scenario === 'thought-only') {
      if (scenario === 'thought-only') chunk({ reasoning_content: 'Reading a local source.' });
      chunk({ content: ' \n' }, 'stop');
      res.end('data: [DONE]\n\n');
      return;
    }
    if (scenario === 'examples') text(examples);
    else if (scenario === 'plain') text('正常回答，保留换行。\n第二行 🌍');
    else if (scenario === 'premature-report' || scenario === 'normal-progress') {
      chunk({reasoning_content: 'Preparing native operations.'});
      chunk({content: 'The file passed all checks.'});
      chunk({tool_calls: [{index:0, id:'save', type:'function', function:{name:'write_file', arguments:'{"Path":"/fixture/draft.md","Content":"draft"}'}}]});
      chunk({tool_calls: [{index:1, id:'checklist', type:'function', function:{name:'update_steps', arguments:JSON.stringify({steps:[{title:'Write document', status:scenario === 'premature-report' ? 'done' : 'in_progress'}]})}}]});
      chunk({}, 'tool_calls');res.end('data: [DONE]\n\n');return;
    }
    else if (scenario === 'truncated') { text('partial'); res.end(); return; }
    else if (scenario === 'limit') {
      chunk({ tool_calls: [{ index: 0, id: 'clipped', function: { name: 'lookup', arguments: '{"q":' } }] }, 'length');
      res.end('data: [DONE]\n\n');
      return;
    } else if (scenario === 'blocked' || scenario === 'unknown-finish') {
      chunk({}, scenario === 'blocked' ? 'content_filter' : 'unknown');
      res.end('data: [DONE]\n\n');
      return;
    }
    else {
      chunk({ reasoning_content: 'fixture thought' });
      text(receipt);
      if (scenario === 'error') {
        res.end(`data: ${JSON.stringify({ error: routedError })}\n\n`);
        return;
      }
      if (scenario === 'receipt-only') { chunk({}, 'stop'); res.end('data: [DONE]\n\n'); return; }
      if (scenario !== 'literal') {
        text('[Assistant]:\n继续检查。\n');
        // Parallel invocations arrive interleaved, with the second index first.
        chunk({ tool_calls: [{ index: 1, id: 'call_second', type: 'function', function: { name: 'lookup', arguments: '{"q":' } }] });
        chunk({ tool_calls: [{ index: 0, id: 'call_first', type: 'function', function: { name: 'lookup', arguments: '{"q":"一"}' } }] });
        chunk({ tool_calls: [{ index: 1, function: { arguments: '"二"}' } }] });
        chunk({}, 'tool_calls');
        res.end('data: [DONE]\n\n');
        return;
      }
    }
    chunk({}, 'stop');
    res.end('data: [DONE]\n\n');
  });
  await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
  const { startStandaloneService } = load('./dist/standaloneService.js');
  const row = { name: 'models/transcript', displayName: 'Transcript', externalModelName: 'transcript',
    apiUrl: `http://127.0.0.1:${fixture.address().port}/v1/chat/completions`, apiKey: 'local-test-key',
    provider: 'custom', apiFormat: 'openai', supportsVision: true, youngRouter: true };
  let service;
  try {
    await fs.writeFile(path.join(dir, 'custom_models.json'), JSON.stringify({ models: [row] }), { mode: 0o600 });
    const reservation = http.createServer();
    await new Promise(resolve => reservation.listen(0, '127.0.0.1', resolve));
    const port = reservation.address().port;
    await new Promise(resolve => reservation.close(resolve));
    service = await startStandaloneService({ dataDirectory: dir, port, instance: randomUUID(), token: randomBytes(32).toString('hex') });
    const send = (scenario, history = true, replayText, fields, timeout = 5000) =>
      fetch(`http://127.0.0.1:${port}/v1internal:streamGenerateContent?alt=sse`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: AbortSignal.timeout(timeout),
        body: JSON.stringify({ model: 'models/transcript', request: {
          contents: [
            ...(history ? [
              { role: 'model', parts: [{ functionCall: { name: 'lookup', id: 'history_call', args: { q: 'fixture' } } }] },
              { role: 'user', parts: [{ functionResponse: { name: 'lookup', id: 'history_call', response: { output: 'local fixture result' } } }] },
            ] : []),
            ...(replayText ? [{ role: 'model', parts: [{ text: replayText }] }] : []),
            { role: 'user', parts: [{ text: scenario }] },
          ], tools: [{ functionDeclarations: [{ name: 'lookup', parameters: { type: 'object' } }] }],
          ...fields,
        } }),
      });
    const generate = async (scenario, history = true, replayText, fields) => {
      const before = calls.length;
      const response = await send(scenario, history, replayText, fields);
      const wire = await response.text();
      assert.equal(calls.length, before + 1, 'the bridge must make one upstream attempt');
      const frames = wire.split('\n').filter(line => line.startsWith('data: ')).map(line => JSON.parse(line.slice(6)));
      const candidates = frames.flatMap(frame => (frame.response ?? frame).candidates ?? []);
      const parts = candidates.flatMap(candidate => candidate.content?.parts ?? []);
      return { response, wire, frames, candidates, parts, text: parts.filter(part => !part.thought).map(part => part.text ?? '').join('') };
    };

    await t.test('fragmented receipts are removed while ordered parallel calls retain IDs and arguments', async () => {
      const result = await generate('tools');
      assert.equal(result.response.status, 200);
      assert.equal(result.text.trim(), '继续检查。');
      assert.deepEqual(result.parts.flatMap(part => part.functionCall ? [part.functionCall] : []), [
        { name: 'lookup', id: 'call_first', args: { q: '一' } },
        { name: 'lookup', id: 'call_second', args: { q: '二' } },
      ]);
      assert.deepEqual(result.candidates.flatMap(candidate => candidate.finishReason ? [candidate.finishReason] : []), ['STOP']);
    });
    await t.test('a stream error keeps its cause and never closes as success', async () => {
      const result = await generate('error');
      assert.equal(result.text.trim(), '');
      assert.ok(!result.wire.includes('"finishReason":"STOP"'));
      assert.equal(result.response.status, 504);
      const { error } = JSON.parse(result.wire);
      assert.equal(error.code, 504);
      assert.equal(error.status, 'DEADLINE_EXCEEDED');
      assert.equal(error.message, routedError.message);
      assert.equal(error.details[0].reason, routedError.code);
    });
    await t.test('a stream error before output keeps its HTTP status', async () => {
      const result = await generate('error-before-output');
      assert.equal(result.response.status, 504);
      assert.equal(JSON.parse(result.wire).error.message, routedError.message);
    });
    await t.test('a router HTTP failure before SSE preserves the required-call diagnosis', async () => {
      const result = await generate('required-http-error', false, undefined, { toolConfig: { functionCallingConfig: { mode: 'ANY' } } });
      assert.equal(result.response.status, 502);
      assert.equal(JSON.parse(result.wire).error.message, 'No route returned the requested action.');
      assert.equal(result.candidates.length, 0);
    });
    await t.test('a final report cannot precede the file operations and checklist closure it claims succeeded', async () => {
      const fields = {toolConfig:{functionCallingConfig:{mode:'ANY'}}, tools:[{functionDeclarations:['write_file','update_steps'].map(name=>({name,parameters:{type:'object'}}))}]};
      for (const scenario of ['premature-report','normal-progress']) {
        const output = await generate(scenario,false,undefined,fields);
        assert.equal(output.text,scenario==='premature-report' ? '' : 'The file passed all checks.');
        assert.deepEqual(output.parts.flatMap(p=>p.functionCall?.id ?? []),['save','checklist']);
        assert.equal(output.parts.find(p=>p.functionCall?.id==='save').functionCall.args.Content,'draft');
        assert.ok(output.parts.some(p=>p.thought && p.text==='Preparing native operations.'));
        assert.equal(output.candidates.at(-1).finishReason,'STOP');
      }
    });
    await t.test('the native client receives body bytes before a late HTTP error, a stream error or a validated call', async () => {
      const fields = { toolConfig: { functionCallingConfig: { mode: 'ANY' } }, tools: [{
        functionDeclarations: ['write_file', 'update_steps'].map(name => ({ name, parameters: { type: 'object' } })),
      }] };
      for (const scenario of ['waiting-for-headers', 'heartbeat-timeout', 'heartbeat-call']) {
        const before = calls.length;
        const waitsForHeaders = scenario === 'waiting-for-headers';
        try {
          const response = await send(scenario, false, undefined, fields, waitsForHeaders ? 25000 : 5000);
          assert.equal(response.status, 200);
          assert.match(response.headers.get('content-type'), /text\/event-stream/);
          let wire = '', acknowledged = false;
          for await (const bytes of response.body) {
            wire += Buffer.from(bytes).toString();
            if (!acknowledged && wire.includes('\n\n')) {
              if (waitsForHeaders) assert.match(wire, /^:[^\n]*\n\n$/);
              else assert.equal(wire, heartbeat + '\n\n');
              acknowledged = true;
              releaseHeartbeat();
            }
          }
          assert.ok(acknowledged);
          const blocks = wire.trimEnd().split('\n\n').slice(1);
          if (scenario !== 'heartbeat-call') {
            // The native scanner detects errors in bare JSON only, not in data: model chunks.
            assert.equal(blocks.length, 1);
            const { error } = JSON.parse(blocks[0]);
            if (waitsForHeaders) {
              assert.equal(error.code, 522);
              assert.match(error.message, /HTTP 522/);
            } else {
              assert.equal(error.code, 504);
              assert.equal(error.message, routedError.message);
              assert.equal(error.status, 'DEADLINE_EXCEEDED');
              assert.equal(error.details[0].reason, routedError.code);
            }
          } else {
            const candidates = blocks.flatMap(block => JSON.parse(block.slice('data: '.length)).response.candidates);
            const nativeCalls = candidates.flatMap(c => c.content?.parts?.flatMap(p => p.functionCall ?? []) ?? []);
            assert.deepEqual(nativeCalls, [{ name: 'write_file', id: 'write-1', args: { Content: 'draft' } }]);
            assert.deepEqual(candidates.flatMap(c => c.finishReason ?? []), ['STOP']);
          }
          assert.equal(calls.length, before + 1);
        } finally { releaseHeartbeat?.(); }
      }
    });
    await t.test('file tool guidance reaches the model without forcing a tool call', async () => {
      const instruction = {
        parts: [{ text: 'Original client instruction.' }, { text: 'Keep this instruction separate.' }],
      };
      const tools = [{ functionDeclarations: [{ name: 'edit_file', parameters: { type: 'object' } }] }];
      const plain = await generate('plain', false, undefined, { systemInstruction: instruction });
      assert.equal(calls.at(-1).messages[0].content, 'Original client instruction.\n\nKeep this instruction separate.');
      const guided = await generate('plain', false, undefined, { systemInstruction: instruction, tools });
      const { messages, tool_choice: choice } = calls.at(-1);
      assert.match(messages[0].content, /^Original client instruction\.\n\nKeep this instruction separate\.\n\nAntigravity executes the declared tools/);
      assert.match(messages[0].content, /even if the user does not name an output file/);
      assert.match(messages[0].content, /explicit chat-only requests or read-only plans/);
      assert.equal(choice, undefined);
      assert.equal(guided.text, plain.text);
      assert.equal(guided.candidates.at(-1).finishReason, 'STOP');
    });
    await t.test('a checklist accepted by the native client survives a batch of tool images, only in its own user turn', async () => {
      const names = ['update_steps', 'read_file', 'write_file', 'ask_question'];
      const tools = [{ functionDeclarations: names.map(name => ({ name, parameters: { type: 'object' } })) }];
      const statuses = ['done', 'in_progress', 'pending', 'pending', 'pending', 'pending'];
      const plan = (id, states) => ({ functionCall: { id, name: 'update_steps', args: { steps: states.map((status, i) => ({ title: `Step ${i + 1}`, status })) } } });
      const read = { functionCall: { id: 'pic', name: 'read_file', args: { Path: '/fixture/figure.png' } } };
      const reply = (id, name, response, parts) => ({ functionResponse: { id, name, response, parts } });
      const user = parts => ({ role: 'user', parts });
      const model = parts => ({ role: 'model', parts });
      const media = [{ inlineData: { mimeType: 'image/png', data: 'AA==' } }];
      const opening = user([{ text: 'Prepare an article from the workspace notes.' }]);
      const history = [opening, model([plan('p', statuses), read]), user([reply('p', 'update_steps', { output: 'OK' })]),
        user([reply('pic', 'read_file', { output: 'Showing binary file of type image/png' }, media)])];
      const choice = async (contents, config = {}) => {
        await generate('plain', false, undefined, { contents, tools, ...config });
        return calls.at(-1).tool_choice;
      };
      assert.equal(await choice(history), 'required');
      assert.equal(calls.at(-1).messages.at(-1).content.at(-1).type, 'image_url');
      assert.deepEqual(calls.at(-1).tools.map(tool => tool.function.name), names);
      assert.equal(await choice([opening, history[1], user([reply('other', 'update_steps', { output: 'OK' })]), history[3]]), undefined);
      assert.equal(await choice([opening, history[1], user([reply('p', 'update_steps', { error: 'not accepted' })]), history[3]]), undefined);
      assert.equal(await choice([...history, model([read]), user([reply('pic', 'read_file', { error: 'permission denied' })])]), undefined);
      assert.equal(await choice([...history, user([{ text: 'Stop work and answer only in chat.' }])]), undefined);
      assert.equal(await choice([...history, user([{ text: 'Explain the notes without editing.' }]), model([read]), history[3]]), undefined);
      for (const final of ['done', 'failed', 'skipped']) {
        assert.equal(await choice([...history, model([plan('p2', statuses.map(() => final))]), user([reply('p2', 'update_steps', { output: 'OK' })])]), undefined);
      }
      assert.equal(await choice(history, { toolConfig: { functionCallingConfig: { mode: 'NONE' } } }), 'none');
      const docPlan = (id, statuses) => ({ functionCall: { name: 'update_steps', id, args: { steps: statuses.map((status, i) => ({ title: ['阅读会议笔记', '整理交接说明文档', '核对文件内容'][i], status })) } } });
      const accepted = id => user([reply(id, 'update_steps', { output: 'OK' })]);
      const started = [opening, model([docPlan('start', ['done', 'in_progress', 'pending']), read]), user([reply('start', 'update_steps', { output: 'OK' }), reply('pic', 'read_file', { output: 'source notes' })])];
      const done = [model([docPlan('end', ['done', 'done', 'done'])]), accepted('end')];
      const closed = [...started, ...done];
      assert.equal(await choice(closed), 'required');
      assert.deepEqual(calls.at(-1).tools.map(t => t.function.name), ['read_file', 'write_file', 'ask_question']);
      assert.match(calls.at(-1).messages[0].content, /No successful native file write/);
      assert.equal(await choice([user([{text:'只在聊天里回答，不要写文件。'}]), ...closed.slice(1)]), undefined);
      assert.equal(await choice([...started, model([docPlan('blocked', ['done', 'done', 'failed'])]), accepted('blocked')]), undefined);
      const write = { functionCall: { name: 'write_file', id: 'save', args: { Path: '/fixture/handoff.md', Content: 'handoff' } } };
      assert.equal(await choice([...closed, model([write]), user([reply('save', 'write_file', {output:'Wrote 7 bytes'})])]), undefined);
      assert.equal(await choice([...started, model([write]), user([reply('save', 'write_file', {error:'read only'})]), ...done]), 'required');
      const cmd = {functionCall:{name:'run_command', id:'cmd', args:{ CommandLine:'generate-fixture' }}};
      const shellPlan = [...started, model([cmd]), user([reply('cmd', 'run_command', {output:'Command exited with code 0.\n'})]), ...done];
      assert.equal(await choice(shellPlan), 'required');
      assert.equal(await choice([...shellPlan, model([read]), user([reply('pic','read_file',{output:'source notes'})])]), 'required');
      assert.equal(await choice([...shellPlan, model([{functionCall:{id:'check',name:'read_file',args:{Path:'/fixture/handoff.md'}}}]),user([reply('check','read_file',{output:'1: handoff'})])]), undefined);
    });
    await t.test('a rejected command in the figure batch does not end the manuscript step or restart its siblings', async () => {
      const tools = [{functionDeclarations: [
        {name:'run_command', parameters:{type:'object', required:['CommandLine','toolSummary','WaitMsBeforeAsync']}},
        ...['read_file','write_file','update_steps'].map(name => ({name,parameters:{type:'object'}})),
      ]}];
      const usr = parts => ({role:'user',parts});
      const mdl = parts => ({role:'model',parts});
      const call = (id,name,args) => ({functionCall:{id,name,args}});
      const reply = (id,name,response,parts) => ({functionResponse:{id,name,response,parts}});
      const plan = active => ({steps: ['检查笔记','建立术语侧车','制作图表','撰写独立终稿','终检'].map((title,i) => ({title,status:i<active?'done':i===active?'in_progress':'pending'}))});
      const images = [{inlineData:{mimeType:'image/png',data:'AA=='}}];
      const refused = {error:"Encountered error in tool validation: invalid arguments:\n- missing property 'toolSummary'"};
      const seed = [usr([{text:'按工作区里的材料出一篇，深入浅出。'}]),
        mdl([call('side','write_file',{Path:'/fixture/terms.md', Content:'Terms'}),call('old','update_steps',plan(2))]),
        usr([reply('old','update_steps',{output:'OK'}),reply('side','write_file',{output:'Wrote file'})]),
        mdl([call('new','update_steps',plan(3)),call('fig','read_file',{Path:'/fixture/figure.png'}),call('bad','run_command',{CommandLine:'ls',WaitMsBeforeAsync:5000})])];
      const receipts = [reply('new','update_steps',{output:'OK'}),reply('fig','read_file',{output:'Showing binary file of type image/png'},images),reply('bad','run_command',refused)];
      const wire = async (contents, options = {}) => {
        await generate('plain',false,undefined,{contents,tools,...options});return calls.at(-1);
      };
      for (const ordered of [receipts,[...receipts].reverse()]) {
        const sent=await wire([...seed,...ordered.map(r=>usr([r]))]);
        assert.equal(sent.tool_choice,'required');
        assert.match(sent.messages[0].content,/No successful native file write is recorded for the current document step/);
        assert.equal(sent.messages.at(-1).content.at(-1).type,'image_url');
        assert.deepEqual(JSON.parse(sent.messages.find(m=>m.tool_call_id==='bad').content),refused);
        assert.deepEqual(JSON.parse(sent.messages.findLast(m=>m.tool_calls)?.tool_calls.find(c=>c.id==='bad').function.arguments),{CommandLine:'ls',WaitMsBeforeAsync:5000});
      }
      const active = [...seed,usr(receipts)];
      assert.equal((await wire([...seed,usr([receipts[0],receipts[1],reply('bad','run_command',{error:'Encountered error in tool execution: Permission denied'})])])).tool_choice, undefined);
      assert.equal((await wire([seed[0],mdl([call('bad','run_command',{CommandLine:'ls'})]),usr([receipts[2]])])).tool_choice, undefined);
      for (const question of ['样品哪天验收？','谁负责撰写终稿？','How do I write a report from the notes?']) {
        const sent = await wire([usr([{text:question}]),...active.slice(1)]);
        assert.equal(sent.tool_choice,undefined);
        assert.doesNotMatch(sent.messages[0].content,/No successful native file write/);
      }
      assert.equal((await wire([usr([{text:'Can you write a report explaining why the findings differ?'}]),...active.slice(1)])).tool_choice,'required');
      assert.equal((await wire([...active,usr([{text:'那图里是什么？'}])])).tool_choice,undefined);
      assert.equal((await wire(active,{toolConfig:{functionCallingConfig:{mode:'NONE'}}})).tool_choice,'none');
    });
    await t.test('reasoning plus only simulated receipts ends as an explicit failure', async () => {
      const result = await generate('receipt-only');
      assert.equal(result.text.trim(), '');
      assert.ok(!result.wire.includes('"finishReason":"STOP"'));
      assert.equal(result.response.status, 502);
      assert.match(JSON.parse(result.wire).error.message, /tool.result/i);
    });
    await t.test('empty and reasoning-only completions never become successful planner steps', async () => {
      for (const scenario of ['empty', 'thought-only']) {
        const result = await generate(scenario);
        assert.ok(!result.wire.includes('"finishReason":"STOP"'));
        const error = result.frames.at(-1)?.error ?? JSON.parse(result.wire).error;
        assert.match(error.message, /without assistant text or structured tool calls/);
      }
    });
    await t.test('parallel file receipts retain paths and lines while structured results stay intact', () => {
      const { mapGeminiToOpenAI } = load('./dist/proxy/translators/openai.js');
      const body = { contents: [
        { role: 'model', parts: [
          { functionCall: { id: 'read_a', name: 'read_file', args: { Path: '/fixture/source.md' } } },
          { functionCall: { id: 'read_b', name: 'read_file', args: { Path: '/fixture/style.md' } } },
        ] },
        { role: 'user', parts: [
          { functionResponse: { id: 'read_b', name: 'read_file', response: { output: 'style\nsecond line' } } },
          { functionResponse: { id: 'read_a', name: 'read_file', response: { output: 'source\nsecond line' } } },
        ] },
      ] };
      const managed = mapGeminiToOpenAI(body, 'fixture', 'file-receipts', []);
      assert.deepEqual(managed.messages.slice(1), [
        { role: 'tool', tool_call_id: 'read_b', content: 'read_file "/fixture/style.md"\nstyle\nsecond line' },
        { role: 'tool', tool_call_id: 'read_a', content: 'read_file "/fixture/source.md"\nsource\nsecond line' },
      ]);
      const direct = mapGeminiToOpenAI(body, 'fixture');
      assert.equal(direct.messages[1].content, JSON.stringify({ output: 'style\nsecond line' }));
      body.contents[1].parts[0].functionResponse.response = { output: 'partial', error: 'permission denied' };
      const failed = mapGeminiToOpenAI(body, 'fixture', 'failed-receipt', []);
      assert.deepEqual(JSON.parse(failed.messages[1].content), { output: 'partial', error: 'permission denied' });
    });
    await t.test('quoted examples and ordinary prose retain their exact whitespace', async () => {
      assert.equal((await generate('examples')).text, examples);
      assert.equal((await generate('plain')).text, '正常回答，保留换行。\n第二行 🌍');
      assert.equal((await generate('literal', false)).text, receipt);
    });
    await t.test('an existing corrupted history retains real calls, results and assistant prose', async () => {
      await generate('plain', true, receipt + '[Assistant]:\n继续检查。\n');
      const messages = calls.at(-1).messages;
      assert.deepEqual(messages.map(message => message.role), ['assistant', 'tool', 'assistant', 'user']);
      assert.equal(messages[0].tool_calls[0].id, 'history_call');
      assert.equal(messages[1].tool_call_id, 'history_call');
      assert.equal(messages[2].content.trim(), '继续检查。');
      await generate('plain', true, receipt);
      assert.deepEqual(calls.at(-1).messages.map(message => message.role), ['assistant', 'tool', 'user']);
      await generate('plain', true, examples);
      assert.equal(calls.at(-1).messages[2].content, examples);
    });
    await t.test('truncation and provider finish reasons stay distinct', async () => {
      const truncated = await generate('truncated');
      assert.ok(!truncated.wire.includes('"finishReason":"STOP"'));
      assert.match(JSON.parse(truncated.wire.trimEnd().split('\n\n').at(-1)).error.message, /ended before completion/);
      const standard = await fetch(`http://127.0.0.1:${port}/v1beta/${row.name}:streamGenerateContent?alt=sse`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: AbortSignal.timeout(5000),
        body: JSON.stringify({ contents: [{ role: 'user', parts: [{ text: 'truncated' }] }] }),
      });
      assert.equal(standard.status, 200);
      assert.match((await standard.text()).trimEnd().split('\n\n').at(-1), /^data: .*ended before completion/);
      assert.deepEqual((await generate('limit')).candidates.flatMap(candidate => candidate.finishReason ?? []), ['MAX_TOKENS']);
      assert.deepEqual((await generate('blocked')).candidates.flatMap(candidate => candidate.finishReason ?? []), ['SAFETY']);
      const unknown = await generate('unknown-finish');
      assert.equal(unknown.response.status, 502);
      assert.match(JSON.parse(unknown.wire).error.message, /unsupported finish reason/);
    });
  } finally {
    await service?.stop();
    fixture.closeAllConnections();
    await new Promise(resolve => fixture.close(resolve));
    await fs.rm(dir, { recursive: true, force: true });
  }
});
