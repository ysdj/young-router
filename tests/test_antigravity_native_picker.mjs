// Run after `node scripts/antigravity_bridge/build.mjs`, or point
// ANTIGRAVITY_BRIDGE_TEST_ROOT at an installed runtime.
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
import { fileURLToPath, pathToFileURL } from 'node:url';

const runtime = process.env.ANTIGRAVITY_BRIDGE_TEST_ROOT
  ?? fileURLToPath(new URL('../young_router/adapters/antigravity-proxy/', import.meta.url));
const load = createRequire(path.join(runtime, 'package.json'));
const { startStandaloneService } = load('./dist/standaloneService.js');
const { buildLocalCatalog, catalogModelSlug, resolveConfiguredSubagentModel } = load('./dist/catalog.js');
const { mapGeminiToOpenAI } = load('./dist/translate.js');
const { main: desktopServiceMain } = await import(
  pathToFileURL(path.join(runtime, 'scripts', 'desktop-service.mjs')).href,
);

const LEVELS = ['low', 'medium', 'high', 'xhigh', 'max'];

async function reservedPort() {
  const server = http.createServer();
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  await new Promise(resolve => server.close(resolve));
  return port;
}

function fixtureRow(overrides = {}) {
  return {
    name: 'models/router', displayName: 'Routed (High)', externalModelName: 'routed',
    effortGroup: 'routed', reasoningEffort: 'high', apiUrl: 'http://127.0.0.1:1/v1/chat/completions',
    apiKey: 'local-test-key', provider: 'custom', apiFormat: 'openai', supportsThinking: true,
    supportsVision: true, enabled: true, youngRouter: true, contextWindow: 1000000 + 32768, maxOutputTokens: 32768,
    ...overrides,
  };
}

function parseFrames(wire) {
  return wire.split('\n').filter(line => line.startsWith('data: ')).map(line => JSON.parse(line.slice(6)));
}

function candidates(frames) {
  return frames.flatMap(frame => (frame.response ?? frame).candidates ?? []);
}

function parts(frames) {
  return candidates(frames).flatMap(candidate => candidate.content?.parts ?? []);
}

async function withService(rows, run) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'yr-agy-bridge-'));
  const port = await reservedPort();
  let service;
  try {
    await fs.writeFile(path.join(dir, 'custom_models.json'), JSON.stringify({ models: rows }), { mode: 0o600 });
    service = await startStandaloneService({
      dataDirectory: dir, port, instance: randomUUID(), token: randomBytes(32).toString('hex'),
    });
    return await run({ dir, port, service });
  } finally {
    await service?.stop();
    await fs.rm(dir, { recursive: true, force: true });
  }
}

test('a reused stale PID does not block the bridge from starting', async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'yr-agy-stale-state-'));
  const port = await reservedPort();
  const stateDir = path.join(dir, '.ide-proxy');
  const token = randomBytes(32).toString('hex');
  const instance = randomUUID();
  try {
    await fs.mkdir(stateDir, { recursive: true });
    await fs.writeFile(
      path.join(stateDir, 'state.json'),
      JSON.stringify({ version: 1, pid: process.pid, port, token, instance }),
      { mode: 0o600 },
    );
    await fs.writeFile(path.join(stateDir, 'run.lock'), String(process.pid), { mode: 0o600 });
    const started = await desktopServiceMain([
      'start', '--port', String(port), '--data-dir', dir,
    ]);
    assert.equal(started.status, 'running');
    assert.equal(started.port, port);
    const health = await fetch(`http://127.0.0.1:${port}/_addon/health`);
    assert.equal(health.status, 401);
    const stopped = await desktopServiceMain([
      'stop', '--port', String(port), '--data-dir', dir,
    ]);
    assert.deepEqual(stopped, { status: 'stopped' });
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});

test('a live listener still blocks replacement after a PID is reused', async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'yr-agy-live-port-'));
  const server = http.createServer((_req, res) => res.writeHead(404).end());
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  const stateDir = path.join(dir, '.ide-proxy');
  try {
    await fs.mkdir(stateDir, { recursive: true });
    await fs.writeFile(
      path.join(stateDir, 'state.json'),
      JSON.stringify({ version: 1, pid: process.pid, port, token: randomBytes(32).toString('hex'), instance: randomUUID() }),
      { mode: 0o600 },
    );
    await assert.rejects(
      () => desktopServiceMain(['start', '--port', String(port), '--data-dir', dir]),
      /recorded service process is alive but not healthy/,
    );
  } finally {
    await new Promise(resolve => server.close(resolve));
    await fs.rm(dir, { recursive: true, force: true });
  }
});

test('the catalog serves managed rows, effort groups, experiments and Google vendor entries', async t => {
  const rows = [];
  const families = Array.from({ length: 16 }, (_, index) => index === 15 ? 'deepseek-v4.1-flash' : `test-${index}`);
  families.forEach((family, index) => {
    for (const effort of LEVELS.slice(0, index < 8 ? 4 : 5)) {
      rows.push(fixtureRow({
        name: `models/router-${index}-${effort}`, displayName: `${family} (${effort.charAt(0).toUpperCase()}${effort.slice(1)})`,
        externalModelName: family, effortGroup: family, reasoningEffort: effort,
        contextWindow: index === 0 ? 65536 : 1032768,
        ...(index === 1 ? { compactionThresholdPercent: 20 } : {}),
      }));
    }
  });
  rows.push(fixtureRow({ name: 'models/hand-added', externalModelName: 'hand-added', youngRouter: false }));

  const remote = {
    models: { vendor: { displayName: 'Vendor', model: 'MODEL_PLACEHOLDER_M20' } },
    groupedModels: { vendorGroup: { displayName: 'Vendor group', supportedThinkingLevels: [] } },
    agentModelSorts: [{ groups: [{ modelIds: ['vendor'] }] }],
  };
  const calls = [];
  const fixture = http.createServer((req, res) => {
    if (req.url === '/v1internal:fetchAvailableModels') {
      calls.push(req.url);
      res.setHeader('content-type', 'application/json');
      res.end(JSON.stringify(remote));
      return;
    }
    res.writeHead(404).end();
  });
  await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
  const origin = `http://127.0.0.1:${fixture.address().port}`;
  t.mock.method(https, 'request', (url, options, done) => http.request(origin + url.pathname, options, done));
  try {
    await withService(rows, async ({ port }) => {
      const response = await fetch(`http://127.0.0.1:${port}/v1internal:fetchAvailableModels`, {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}',
      });
      const catalog = await response.json();
      assert.deepEqual(calls, ['/v1internal:fetchAvailableModels']);
      assert.deepEqual(catalog.models.vendor, remote.models.vendor);
      assert.deepEqual(catalog.groupedModels.vendorGroup, remote.groupedModels.vendorGroup);
      assert.equal(Object.keys(catalog.models).length, 73);
      assert.equal(Object.keys(catalog.groupedModels).length, 17);
      assert.ok(!catalog.models['custom-hand-added']);

      const checkpoint = entry => JSON.parse(entry.modelExperiments.experiments.CASCADE_USE_EXPERIMENT_CHECKPOINTER.stringValue);
      const managed = catalog.models['custom-deepseek-v4-1-flash-max'];
      assert.equal(managed.maxTokens, 1032768);
      assert.equal(managed.maxOutputTokens, 32768);
      assert.deepEqual(checkpoint(managed), { tokenThreshold: 50000 });
      assert.equal(resolveConfiguredSubagentModel(rows, managed.model).externalModelName, 'deepseek-v4.1-flash');
      assert.equal(catalog.models['custom-test-0-low'].modelExperiments, undefined);
      assert.deepEqual(checkpoint(catalog.models['custom-test-1-low']), { maxTokenLimit: 1000000, tokenThreshold: 200000 });

      const ids = [];
      for (const [family, group] of Object.entries(catalog.groupedModels)) {
        if (family === 'vendorGroup') continue;
        for (const { thinkingSuffix } of group.supportedThinkingLevels) {
          const id = `${family}-${thinkingSuffix}`;
          const row = resolveConfiguredSubagentModel(rows, id);
          assert.equal(row.externalModelName, group.displayName);
          assert.equal(row.reasoningEffort, thinkingSuffix);
          assert.ok(catalog.agentModelSorts[0].groups[0].modelIds.includes(id));
          ids.push(catalog.models[id].model);
        }
      }
      assert.equal(ids.length, 72);
      assert.equal(new Set(ids).size, 72);
      assert.ok(!ids.includes('MODEL_PLACEHOLDER_M20'));
    });
  } finally {
    await new Promise(resolve => fixture.close(resolve));
  }
});

test('a large output allowance keeps the route input window in Antigravity', () => {
  const row = fixtureRow({
    name: 'models/deepseek-high',
    displayName: 'deepseek-v4.1-flash (High)',
    externalModelName: 'deepseek-v4.1-flash',
    effortGroup: 'deepseek-v4.1-flash',
    reasoningEffort: 'high',
    contextWindow: 500000 + 393216,
    maxOutputTokens: 393216,
    compactionThresholdPercent: 80,
  });
  const catalog = buildLocalCatalog([row]);
  const entry = catalog.models['custom-deepseek-v4-1-flash-high'];
  assert.equal(entry.maxTokens, 893216);
  assert.equal(entry.maxOutputTokens, 393216);
  assert.equal(entry.maxTokens - entry.maxOutputTokens, 500000);
  const experiment = JSON.parse(
    entry.modelExperiments.experiments.CASCADE_USE_EXPERIMENT_CHECKPOINTER.stringValue,
  );
  assert.deepEqual(experiment, { maxTokenLimit: 500000, tokenThreshold: 400000 });
});

test('saved native identities keep an open selection on the same placeholder', async t => {
  const rows = [
    fixtureRow({ name: 'models/saved-low', externalModelName: 'saved', effortGroup: 'saved', reasoningEffort: 'low' }),
    fixtureRow({ name: 'models/saved-high', externalModelName: 'saved', effortGroup: 'saved', reasoningEffort: 'high' }),
  ];
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'yr-agy-identity-'));
  try {
    await fs.writeFile(
      path.join(dir, 'custom_model_identities.json'),
      JSON.stringify({ version: 1, assignments: { 'models/saved-low': 445, 'models/saved-high': 493 }, reserved: [322] }),
    );
    const catalog = buildLocalCatalog(rows, dir);
    assert.equal(catalog.models['custom-saved-low'].model, 'MODEL_PLACEHOLDER_M445');
    assert.equal(catalog.models['custom-saved-high'].model, 'MODEL_PLACEHOLDER_M493');
    assert.equal(resolveConfiguredSubagentModel(rows, 'MODEL_PLACEHOLDER_M493', dir).reasoningEffort, 'high');
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});

test('generation maps text, reasoning, tools, images and the session identity', async t => {
  const calls = [];
  const headers = [];
  const closed = new EventEmitter();
  const fixture = http.createServer(async (req, res) => {
    if (req.url !== '/v1/chat/completions') return res.writeHead(404).end();
    const bytes = [];
    for await (const chunk of req) bytes.push(chunk);
    const body = JSON.parse(Buffer.concat(bytes));
    calls.push(body);
    headers.push(req.headers);
    const scenario = body.messages.at(-1).content;
    if (scenario === 'unavailable') return res.writeHead(503).end();
    res.writeHead(200, { 'content-type': 'text/event-stream' });
    if (scenario === 'empty') return res.end();
    if (scenario === 'done-open') {
      res.write('data: {"choices":[{"delta":{"content":"ready"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n');
      return;
    }
    if (scenario === 'empty-stop') {
      return res.end('data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n');
    }
    if (scenario === 'unknown-finish') {
      return res.end('data: {"choices":[{"delta":{},"finish_reason":"unknown"}]}\n\n');
    }
    if (scenario === 'cancel') {
      res.write('data: {"choices":[{"delta":{"content":"first"},"finish_reason":null}]}\n\n');
      res.once('close', () => closed.emit('cancelled'));
      return;
    }
    if (scenario === 'truncated') {
      res.write('data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}\n\n');
      res.end();
      return;
    }
    const chunk = (delta, finish_reason = null) => res.write(`data: ${JSON.stringify({
      choices: [{ index: 0, delta, finish_reason }],
    })}\n\n`);
    if (scenario === 'printed-call') {
      chunk({ reasoning_content: 'planning' });
      chunk({ content: '```tool_' });
      chunk({ content: 'call\n{"name":"lookup","arguments":{"q":"sample"}}\n```' });
      chunk({}, 'stop');
      return res.end('data: [DONE]\n\n');
    }
    if (scenario.startsWith?.('receipt-')) {
      chunk({ content: '[Tool res' });
      chunk({ content: 'ult for lookup]: success\n{"output":"14K draft.md"}\nSaved.' });
      if (scenario === 'receipt-call') {
        chunk({ tool_calls: [{ index: 0, id: 'real', function: { name: 'look', arguments: '{"q":' } }] });
        chunk({ tool_calls: [{ index: 0, function: { name: 'up', arguments: '"check"}' } }] });
        chunk({}, 'tool_calls');
      } else {
        chunk({}, 'stop');
      }
      return res.end('data: [DONE]\n\n');
    }
    if (['printed-act', 'mixed-act', 'mixed-relay'].includes(scenario)) {
      if (scenario === 'mixed-relay') {
        chunk({ content: 'Checking.\n<tool_' });
        chunk({ content: 'call>{"id":"fake","name":"lookup","arguments":{}}</gp_tool_call>\n' });
      } else {
        chunk({ content: scenario === 'mixed-act' ? 'Checking.\n<ac' : '<ac' });
        chunk({ content: 't>\n{"arguments":{"CommandLine":"echo 你好\\n" bad quote"}}\n</act>\n' });
      }
      if (scenario === 'printed-act') {
        chunk({}, 'stop');
        return res.end('data: [DONE]\n\n');
      }
      chunk({ content: '[Tool Result name="lookup" call_id=""]: invalid arguments' });
      chunk({ tool_calls: [{ index: 0, id: 'real', function: { name: 'lookup', arguments: '{"q":"check"}' } }] });
      chunk({}, 'tool_calls');
      return res.end('data: [DONE]\n\n');
    }
    if (scenario === 'incomplete-args' || scenario === 'missing-args') {
      const args = scenario === 'incomplete-args' ? '{"q":' : '{}';
      chunk({ tool_calls: [{ index: 0, id: 'bad', function: { name: 'lookup', arguments: args } }] });
      chunk({}, 'tool_calls');
      return res.end('data: [DONE]\n\n');
    }
    if (scenario === 'normalize-keys') {
      chunk({ tool_calls: [{ index: 0, id: 'path', function: {
        name: 'read_file', arguments: '{"path":"/tmp/source.md","startline":3}',
      } }] });
      chunk({}, 'tool_calls');
      return res.end('data: [DONE]\n\n');
    }
    if (scenario === 'error') {
      res.write(`data: ${JSON.stringify({ error: {
        code: 'upstream_stream_idle_timeout', message: 'The upstream model route stopped sending this response.',
      } })}\n\n`);
      res.end();
      return;
    }
    chunk({ reasoning_content: 'test-thought' });
    chunk({ content: 'test-stream-ok' });
    if (body.tools?.length) {
      chunk({ tool_calls: [{ index: 0, id: 'call_1', type: 'function', function: { name: 'lookup', arguments: '{"q":"a"}' } }] });
      chunk({}, 'tool_calls');
    } else {
      chunk({}, 'stop');
    }
    res.end('data: [DONE]\n\n');
  });
  await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
  const row = fixtureRow({ apiUrl: `http://127.0.0.1:${fixture.address().port}/v1/chat/completions` });
  try {
    await withService([row], async ({ port }) => {
      const post = (body, signal = AbortSignal.timeout(8000)) => fetch(
        `http://127.0.0.1:${port}/v1internal:streamGenerateContent?alt=sse`,
        { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body), signal },
      );
      const id = catalogModelSlug(row, [row]);
      const response = await post({ model: id, request: {
        systemInstruction: { parts: [{ text: 'Original client instruction.' }, { text: 'Keep this instruction separate.' }] },
        contents: [{ role: 'user', parts: [{ text: 'hello' }] }],
        tools: [{ functionDeclarations: [{ name: 'lookup', parameters: { type: 'object' } }] }],
      } });
      assert.equal(response.status, 200);
      const wire = await response.text();
      const frames = parseFrames(wire);
      assert.match(wire, /test-thought/);
      assert.match(wire, /test-stream-ok/);
      assert.deepEqual(candidates(frames).flatMap(candidate => candidate.finishReason ?? []), ['STOP']);
      assert.equal(calls.length, 1);
      assert.equal(calls[0].model, 'routed');
      assert.equal(calls[0].reasoning_effort, 'high');
      assert.equal(calls[0].messages[0].role, 'system');
      assert.match(calls[0].messages[0].content, /^Original client instruction\.\n\nKeep this instruction separate\./);
      assert.equal(calls[0].tools[0].function.name, 'lookup');
      assert.deepEqual(parts(frames).flatMap(part => part.functionCall ? [part.functionCall] : []), [
        { name: 'lookup', id: 'call_1', args: { q: 'a' } },
      ]);

      const toolOnly = await post({ model: id, request: {
        contents: [{ role: 'user', parts: [{ text: 'tools-without-system' }] }],
        tools: [{ functionDeclarations: [{ name: 'lookup' }] }],
      } });
      assert.equal(toolOnly.status, 200);
      await toolOnly.text();
      assert.deepEqual(calls.at(-1).messages.map(message => message.role), ['system', 'user']);
      assert.match(calls.at(-1).messages[0].content, /actual native tool results as the evidence for file access/);
      assert.match(calls.at(-1).messages[0].content, /A successful read proves read access to that path/);
      assert.match(calls.at(-1).messages[0].content, /follow its real result/);

      const followup = scenario => post({ model: id, request: {
        contents: [
          { role: 'model', parts: [{ functionCall: { id: 'read', name: 'lookup', args: { q: 'read' } } }] },
          { role: 'user', parts: [{ functionResponse: { id: 'read', name: 'lookup', response: scenario } }] },
        ],
        tools: [{ functionDeclarations: [{ name: 'lookup', parameters: { type: 'object', required: ['q'] } }] }],
      } });
      for (const scenario of ['receipt-only', 'printed-act', 'incomplete-args']) {
        const rejected = await followup(scenario);
        assert.equal(rejected.status, 502, scenario);
        const error = await rejected.text();
        assert.match(error, scenario === 'incomplete-args' ? /invalid tool arguments/ : /simulated tool result/);
        assert.doesNotMatch(error, /draft.md|CommandLine|functionCall|STOP/);
      }
      for (const scenario of ['mixed-relay', 'mixed-act']) {
        const mixed = await followup(scenario);
        assert.deepEqual(parts(parseFrames(await mixed.text())), [
          { text: 'Checking.' }, { functionCall: { name: 'lookup', id: 'real', args: { q: 'check' } } },
        ]);
      }
      const missingArgs = await followup('missing-args');
      assert.deepEqual(parts(parseFrames(await missingArgs.text())), [
        { functionCall: { name: 'lookup', id: 'bad', args: {} } },
      ]);
      const normalized = await post({ model: id, request: {
        contents: [{ role: 'user', parts: [{ text: 'normalize-keys' }] }],
        tools: [{ functionDeclarations: [{ name: 'read_file', parameters: {
          type: 'object', properties: { Path: { type: 'string' }, StartLine: { type: 'integer' } }, required: ['Path'],
        } }] }],
      } });
      assert.deepEqual(parts(parseFrames(await normalized.text())).filter(part => part.functionCall), [
        { functionCall: { name: 'read_file', id: 'path', args: { Path: '/tmp/source.md', startline: 3 } } },
      ]);
      const genuine = await followup('receipt-call');
      assert.deepEqual(parts(parseFrames(await genuine.text())), [
        { functionCall: { name: 'lookup', id: 'real', args: { q: 'check' } } },
      ]);

      const printed = await post({ model: id, request: {
        contents: [{ role: 'user', parts: [{ text: 'printed-call' }] }],
        tools: [{ functionDeclarations: [{ name: 'lookup' }] }],
      } });
      // The reasoning delta is already on the wire before the printed fence is
      // proved; the error therefore arrives as an SSE error frame.
      assert.equal(printed.status, 200);
      const rejectedText = await printed.text();
      assert.match(rejectedText, /printed tool_call/);
      assert.doesNotMatch(rejectedText, /functionCall|sample|STOP/);

      const image = { inlineData: { mimeType: 'image/png', data: 'AAAA' } };
      const images = await post({ model: id, request: {
        contents: [
          { role: 'user', parts: [{ text: 'Inspect' }, image] },
          { role: 'model', parts: [{ functionCall: { id: 'shot', name: 'capture', args: {} } }] },
          { role: 'user', parts: [{ functionResponse: { id: 'shot', name: 'capture', response: { ok: true }, parts: [image, image] } }] },
          { role: 'user', parts: [{ text: 'New upload' }, image] },
        ],
      } });
      assert.equal(images.status, 200);
      const translated = calls.at(-1);
      assert.deepEqual(translated.messages.map(message => message.role), ['user', 'assistant', 'tool', 'user', 'user']);
      assert.equal(translated.messages[2].tool_call_id, 'shot');
      assert.equal(translated.messages[3].content.filter(item => item.type === 'image_url').length, 2);
      assert.equal(translated.messages[4].content.find(item => item.type === 'text').text, 'New upload');
      assert.equal(headers.at(-1)['x-young-router-client'], 'antigravity');
      assert.equal(headers.at(-1)['x-young-router-antigravity-tool-media'], '3');

      const session = await post({ model: id, request: {
        contents: [{ role: 'user', parts: [{ text: 'session' }] }],
        labels: { cascade_id: 'first-conversation' },
        sessionId: 'transport-1',
      } });
      await session.text();
      const identity = headers.at(-1)['x-antigravity-conversation-id'];
      assert.match(identity, /^[a-f0-9]{64}$/);
      const second = await post({ model: id, request: {
        contents: [{ role: 'user', parts: [{ text: 'session' }] }],
        labels: { cascade_id: 'first-conversation' }, sessionId: 'transport-2',
      } });
      await second.text();
      assert.equal(headers.at(-1)['x-antigravity-conversation-id'], identity);

      const unavailable = await post({ model: id, request: { contents: [{ role: 'user', parts: [{ text: 'unavailable' }] }] } });
      assert.equal(unavailable.status, 503);
      assert.match(await unavailable.text(), /Upstream returned HTTP 503/);

      const failed = await post({ model: id, request: { contents: [{ role: 'user', parts: [{ text: 'error' }] }] } });
      assert.equal(failed.status, 504);
      const failure = await failed.json();
      assert.equal(failure.error.code, 504);
      assert.equal(failure.error.status, 'DEADLINE_EXCEEDED');
      assert.equal(failure.error.details[0].reason, 'upstream_stream_idle_timeout');

      const truncated = await post({ model: id, request: { contents: [{ role: 'user', parts: [{ text: 'truncated' }] }] } });
      assert.equal(truncated.status, 200);
      assert.match((await truncated.text()).trimEnd().split('\n\n').at(-1), /ended before completion/);

      const empty = await post({ model: id, request: { contents: [{ role: 'user', parts: [{ text: 'empty' }] }] } }, AbortSignal.timeout(2000));
      assert.equal(empty.status, 502);
      assert.match(await empty.text(), /ended before completion/);
      for (const text of ['empty-stop', 'unknown-finish']) {
        const reply = await post({ model: id, request: { contents: [{ role: 'user', parts: [{ text }] }] } }, AbortSignal.timeout(2000));
        assert.equal(reply.status, 502, text);
        assert.match(await reply.text(), /upstream returned/i);
      }
      const done = await post({ model: id, request: { contents: [{ role: 'user', parts: [{ text: 'done-open' }] }] } }, AbortSignal.timeout(2000));
      assert.deepEqual(parts(parseFrames(await done.text())), [{ text: 'ready' }]);

      const controller = new AbortController();
      const stopped = once(closed, 'cancelled', { signal: AbortSignal.timeout(4000) });
      const pending = post({ model: id, request: { contents: [{ role: 'user', parts: [{ text: 'cancel' }] }] } }, controller.signal)
        .catch(error => error);
      setTimeout(() => controller.abort(), 100);
      await pending;
      await stopped;
    });
  } finally {
    await new Promise(resolve => fixture.close(resolve));
  }
});

test('an ordinary generation reaches Antigravity before the upstream finishes', async () => {
  let release;
  const released = new Promise(resolve => { release = resolve; });
  const fixture = http.createServer(async (req, res) => {
    const bytes = [];
    for await (const chunk of req) bytes.push(chunk);
    res.writeHead(200, { 'content-type': 'text/event-stream', connection: 'close' });
    const chunk = (delta, finish_reason = null) => res.write(`data: ${JSON.stringify({
      choices: [{ index: 0, delta, finish_reason }],
    })}\n\n`);
    chunk({ reasoning_content: 'planning the paragraph' });
    chunk({ content: 'first half ' });
    await Promise.race([released, new Promise(resolve => setTimeout(resolve, 4000))]);
    chunk({ content: 'second half.' });
    chunk({}, 'stop');
    res.end('data: [DONE]\n\n');
  });
  await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
  const row = fixtureRow({ apiUrl: `http://127.0.0.1:${fixture.address().port}/v1/chat/completions` });
  try {
    await withService([row], async ({ port }) => {
      const response = await fetch(`http://127.0.0.1:${port}/v1internal:streamGenerateContent?alt=sse`, {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ model: catalogModelSlug(row, [row]), request: {
          contents: [{ role: 'user', parts: [{ text: 'Write a paragraph.' }] }],
        } }),
        signal: AbortSignal.timeout(8000),
      });
      assert.equal(response.status, 200);
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      const started = Date.now();
      let text = '';
      let firstHalfAt;
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        text += decoder.decode(value, { stream: true });
        if (firstHalfAt === undefined && text.includes('first half ')) {
          firstHalfAt = Date.now() - started;
          release();
        }
      }
      assert.notEqual(firstHalfAt, undefined, 'the first text never arrived');
      assert.ok(firstHalfAt < 3000, `the first text only arrived after ${firstHalfAt} ms`);
      const frames = parseFrames(text);
      assert.ok(frames.length >= 3, `expected at least three streamed frames, got ${frames.length}`);
      assert.deepEqual(parts(frames), [
        { text: 'planning the paragraph', thought: true },
        { text: 'first half ' },
        { text: 'second half.' },
      ]);
      assert.deepEqual(candidates(frames).flatMap(candidate => candidate.finishReason ?? []), ['STOP']);
    });
  } finally {
    await new Promise(resolve => fixture.close(resolve));
  }
});

test('a streamed tool call reaches Antigravity while its arguments are still arriving', async () => {
  const row = fixtureRow();
  const tools = [{ functionDeclarations: [{
    name: 'lookup', parameters: { type: 'object', properties: { q: { type: 'string' } }, required: ['q'] },
  }] }];
  const requests = [
    { contents: [{ role: 'user', parts: [{ text: 'look it up' }] }], tools },
    {
      contents: [
        { role: 'model', parts: [{ functionCall: { id: 'read', name: 'lookup', args: { q: 'read' } } }] },
        { role: 'user', parts: [{ functionResponse: { id: 'read', name: 'lookup', response: 'ok' } }] },
      ],
      tools,
    },
  ];

  for (const request of requests) {
    let releaseThird = () => {};
    const thirdGate = new Promise(resolve => { releaseThird = resolve; });
    const fixture = http.createServer(async (req, res) => {
      const bytes = [];
      for await (const chunk of req) bytes.push(chunk);
      res.writeHead(200, { 'content-type': 'text/event-stream', connection: 'close' });
      const chunk = (delta, finish_reason = null) => res.write(`data: ${JSON.stringify({
        choices: [{ index: 0, delta, finish_reason }],
      })}\n\n`);
      chunk({ reasoning_content: 'checking' });
      // The first arguments fragment is deliberately incomplete. AGY should not
      // see the whole sample buffered until the finish frame.
      chunk({ tool_calls: [{ index: 0, id: 'call_1', type: 'function', function: {
        name: 'lookup', arguments: '{"q":"',
      } }] });
      chunk({ tool_calls: [{ index: 0, function: { arguments: 'hello ' } }] });
      await Promise.race([thirdGate, new Promise(resolve => setTimeout(resolve, 4000))]);
      chunk({ tool_calls: [{ index: 0, function: { arguments: 'world"}' } }] });
      chunk({}, 'tool_calls');
      res.end('data: [DONE]\n\n');
    });
    await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
    const caseRow = fixtureRow({ apiUrl: `http://127.0.0.1:${fixture.address().port}/v1/chat/completions` });
    try {
      await withService([caseRow], async ({ port }) => {
        const response = await fetch(`http://127.0.0.1:${port}/v1internal:streamGenerateContent?alt=sse`, {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ model: catalogModelSlug(caseRow, [caseRow]), request }),
          signal: AbortSignal.timeout(8000),
        });
        assert.equal(response.status, 200);
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let wire = '';
        let partialAt;
        const started = Date.now();
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          wire += decoder.decode(value, { stream: true });
          if (partialAt === undefined && wire.includes('"partialArgs"') && wire.includes('hello ')) {
            partialAt = Date.now() - started;
            releaseThird();
          }
        }
        releaseThird();
        assert.notEqual(partialAt, undefined, 'partial arguments never reached AGY');
        assert.ok(partialAt < 3000, `partial arguments only arrived after ${partialAt} ms`);
        const frames = parseFrames(wire);
        assert.deepEqual(parts(frames).filter(part => part.text === 'checking'), [
          { text: 'checking', thought: true },
        ]);
        assert.deepEqual(parts(frames).filter(part => part.functionCall), [
          {
            functionCall: {
              name: 'lookup', id: 'call_1',
              partialArgs: [{ jsonPath: '$.q', stringValue: 'hello ', willContinue: true }],
              willContinue: true,
            },
          },
          {
            functionCall: {
              partialArgs: [{ jsonPath: '$.q', stringValue: 'world' }],
              willContinue: false,
            },
          },
        ]);
        assert.deepEqual(candidates(frames).flatMap(item => item.finishReason ?? []), ['STOP']);
      });
    } finally {
      await new Promise(resolve => fixture.close(resolve));
    }
  }
});

test('a removed tier still resolves for an open conversation, but is absent from the catalog', async () => {
  const calls = [];
  const fixture = http.createServer(async (req, res) => {
    const bytes = [];
    for await (const chunk of req) bytes.push(chunk);
    calls.push(JSON.parse(Buffer.concat(bytes)));
    res.writeHead(200, { 'content-type': 'text/event-stream' });
    res.end('data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n');
  });
  await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
  const rows = LEVELS.slice(0, 4).map(level => fixtureRow({
    name: `models/router-${level}`, externalModelName: 'routed', effortGroup: 'routed', reasoningEffort: level,
    apiUrl: `http://127.0.0.1:${fixture.address().port}/v1/chat/completions`,
  }));
  try {
    await withService(rows, async ({ port, dir }) => {
      const catalog = await (await fetch(`http://127.0.0.1:${port}/v1internal:fetchAvailableModels`, {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}',
      })).json();
      assert.ok(!catalog.models['custom-routed-max']);
      const response = await fetch(`http://127.0.0.1:${port}/v1internal:streamGenerateContent?alt=sse`, {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ model: 'custom-routed-max', request: { contents: [{ role: 'user', parts: [{ text: 'resume' }] }] } }),
      });
      assert.equal(response.status, 200);
      assert.match(await response.text(), /"finishReason":"STOP"/);
      assert.equal(calls.length, 1);
      assert.equal(calls[0].model, 'routed');
      assert.equal(calls[0].reasoning_effort, 'max');
      await fs.readFile(path.join(dir, 'custom_models.json'));
    });
  } finally {
    await new Promise(resolve => fixture.close(resolve));
  }
});

test('case, punctuation and level suffixes stay distinct and resolve in reverse order', () => {
  const rows = ['Case.A', 'case-a'].flatMap(family => ['low', 'max'].map(level => fixtureRow({
    name: `models/${family}-${level}`, externalModelName: family, effortGroup: family, reasoningEffort: level,
  })));
  rows.push(fixtureRow({ name: 'models/plain-high', externalModelName: 'case-a-max', effortGroup: undefined, reasoningEffort: undefined }));
  const ids = rows.map(row => catalogModelSlug(row, rows));
  assert.equal(new Set(ids).size, rows.length);
  assert.equal(ids[0].slice(0, -4), ids[1].slice(0, -4));
  assert.equal(ids[2].slice(0, -4), ids[3].slice(0, -4));
  for (const [index, id] of ids.entries()) {
    assert.equal(resolveConfiguredSubagentModel([...rows].reverse(), id), rows[index]);
  }
});

test('discard a simulated receipt and its claim on replay, keeping examples and client results', () => {
  const label = '[Tool result for lookup]: claimed';
  const example = ['~~~text', label, '~~~', '> ' + label, '    ' + label].join('\n');
  const { payload } = mapGeminiToOpenAI({ contents: [
    { role: 'user', parts: [{ text: label }] },
    { role: 'model', parts: [{ text: example }] },
    { role: 'model', parts: [{ text: label + '\n14K draft.md\n[Assistant]:\nSaved.' }] },
    { role: 'model', parts: [{ text: 'Checking.\n' + label }, { functionCall: { id: 'one', name: 'lookup' } }] },
    { role: 'user', parts: [{ functionResponse: { id: 'one', name: 'lookup', response: label } }] },
  ] }, 'fixture');
  assert.deepEqual(payload.messages.map(message => message.content), [label, example, 'Checking.', label]);
  assert.equal(payload.messages[2].tool_calls[0].id, 'one');
});

test('a printed call is not replayed as an action or executed from text', () => {
  const call = '```tool_call\n{"name":"lookup","arguments":{"q":"bad "quote""}}\n```';
  const body = { contents: [
    { role: 'user', parts: [{ text: call }] },
    { role: 'model', parts: [{ text: 'Example:\n' + call }] },
    { role: 'model', parts: [{ text: call }] },
    { role: 'user', parts: [{ text: 'Continue.' }] },
  ] };
  assert.equal(mapGeminiToOpenAI(body, 'fixture').payload.messages[2].content, call);
  body.tools = [{ functionDeclarations: [{ name: 'lookup' }] }];
  const { payload } = mapGeminiToOpenAI(body, 'fixture');
  assert.deepEqual(payload.messages.filter(item => item.role !== 'system').map(item => item.content), [
    call, 'Example:\n' + call, 'Continue.',
  ]);
  assert.match(payload.messages[0].content, /actual native tool results as the evidence for file access/);
  assert.ok(payload.messages.every(item => !item.tool_calls));
});

test('a system prompt and printed relay history preserve the native tool image position', () => {
  const xml = '<tool_call>{"name":"example","arguments":{}}</tool_call>';
  const sample = mapGeminiToOpenAI({ contents: [{ role: 'model', parts: [{ text: xml }] }] }, 'fixture');
  assert.equal(sample.payload.messages[0].content, xml);
  const label = '[Tool Result name="update_steps" call_id=""]: invalid arguments';
  const action = '<act>\n{"arguments":{"CommandLine":"echo 你好\\n"}}\n</act>';
  const example = ['~~~text', label, action, '~~~'].join('\n');
  const image = { inlineData: { mimeType: 'image/png', data: 'AAAA' } };
  const { payload, toolMediaIndexes } = mapGeminiToOpenAI({
    systemInstruction: { parts: [{ text: 'System' }] },
    tools: [{ functionDeclarations: [{ name: 'lookup' }] }],
    contents: [
      { role: 'user', parts: [{ text: label }] },
      { role: 'model', parts: [{ text: example + '\n' + action + '\n' + label }, { functionCall: { id: 'one', name: 'lookup' } }] },
      { role: 'user', parts: [{ functionResponse: { id: 'one', name: 'lookup', response: label, parts: [image] } }] },
    ],
  }, 'fixture');
  assert.deepEqual(payload.messages.slice(1, 4).map(m => m.content), [label, example, label]);
  assert.deepEqual(toolMediaIndexes, [4]);
  assert.equal(payload.messages[4].content[0].type, 'image_url');
});

test('a direct translation preserves tool result payloads and image positions', () => {
  const body = { contents: [
    { role: 'model', parts: [{ functionCall: { id: 'read_a', name: 'read_file', args: { Path: '/source.md' } } }] },
    { role: 'user', parts: [{ functionResponse: { id: 'read_a', name: 'read_file', response: { output: 'source' } } }] },
  ] };
  const translated = mapGeminiToOpenAI(body, 'fixture', 'high');
  assert.deepEqual(translated.payload.messages.map(message => message.role), ['assistant', 'tool']);
  assert.equal(JSON.parse(translated.payload.messages[1].content).output, 'source');
  assert.equal(translated.payload.reasoning_effort, 'high');
});

test('the managed bridge ignores non-managed rows and has no external management surface', async () => {
  const rows = [fixtureRow({ name: 'models/managed' }), fixtureRow({ name: 'models/hand', youngRouter: false })];
  await withService(rows, async ({ port }) => {
    const catalog = await (await fetch(`http://127.0.0.1:${port}/v1internal:fetchAvailableModels`, {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}',
    })).json();
    assert.deepEqual(Object.keys(catalog.models), ['custom-routed-high']);
    const health = await fetch(`http://127.0.0.1:${port}/_addon/health`);
    assert.equal(health.status, 401);
    const missing = await fetch(`http://127.0.0.1:${port}/_addon/`);
    assert.equal(missing.status, 404);
  });
});
