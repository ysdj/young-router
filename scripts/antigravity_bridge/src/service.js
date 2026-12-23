'use strict';

/**
 * The loopback bridge Antigravity reaches through CLOUD_CODE_URL.
 *
 * It serves only the rows Young Router marks `youngRouter`: a native catalog
 * projection, Gemini-to-OpenAI request translation, and the streamed answer
 * translated back. There is no model manager, provider editor, account pool,
 * or packaged UI here.
 */

const crypto = require('node:crypto');
const http = require('node:http');
const { readRows } = require('./config');
const {
  buildLocalCatalog,
  mergeCatalog,
  resolveConfiguredSubagentModel,
} = require('./catalog');
const { mapGeminiToOpenAI, finishReason } = require('./translate');
const { ArgumentStream, normalizeArgumentKeys } = require('./partial_args');
const { TextStreamFilter } = require('./stream_filter');
const { openRouter } = require('./router');
const { fetchCatalog, proxyGoogle } = require('./google');

const MAX_BODY = 64 * 1024 * 1024;
const SERVICE_NAME = 'antigravity-model-proxy';
const INTERIM_DELAY = 300;
const DEBUG = process.env.ANTIGRAVITY_BRIDGE_DEBUG === '1';

function debug(...parts) {
  if (DEBUG) console.error('[bridge]', ...parts);
}

function json(res, status, value) {
  const body = JSON.stringify(value);
  res.writeHead(status, {
    'content-type': 'application/json',
    'cache-control': 'no-store',
    'content-length': Buffer.byteLength(body),
  });
  res.end(body);
}

function errorStatus(code) {
  switch (Number(code)) {
    case 400: return 'INVALID_ARGUMENT';
    case 401: return 'UNAUTHENTICATED';
    case 403: return 'PERMISSION_DENIED';
    case 404: return 'NOT_FOUND';
    case 429: return 'RESOURCE_EXHAUSTED';
    case 503: return 'UNAVAILABLE';
    case 504: return 'DEADLINE_EXCEEDED';
    default: return 'INTERNAL';
  }
}

function geminiError(code, message, reason) {
  const numeric = Number(code) || 502;
  return {
    error: {
      code: numeric,
      message,
      status: errorStatus(numeric),
      ...(reason ? { details: [{ reason }] } : {}),
    },
  };
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', chunk => {
      size += chunk.length;
      if (size > MAX_BODY) {
        reject(Object.assign(new Error('Request body is too large'), { status: 413 }));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

function parseJson(buffer) {
  try {
    return JSON.parse(buffer.toString('utf8') || '{}');
  } catch {
    return undefined;
  }
}

function equalToken(actual, expected) {
  if (typeof actual !== 'string') return false;
  const left = Buffer.from(actual);
  const right = Buffer.from(`Bearer ${expected}`);
  return left.length === right.length && crypto.timingSafeEqual(left, right);
}

function writeSse(res, value, wrapped) {
  if (res.writableEnded) return;
  const frame = wrapped ? { response: { candidates: [value] }, traceId: '', metadata: {} } : { candidates: [value] };
  res.write(`data: ${JSON.stringify(frame)}\n\n`);
}

function writeBare(res, value) {
  if (res.writableEnded) return;
  res.write(`${JSON.stringify(value)}\n\n`);
}

function candidate(parts, finish) {
  return {
    content: { parts, role: 'model' },
    ...(finish ? { finishReason: finish } : {}),
    index: 0,
  };
}

function parseUpstreamError(value) {
  const error = value?.error ?? value;
  if (!error || typeof error !== 'object') return { code: 502, message: 'Upstream stream failed' };
  const rawCode = error.code ?? error.status ?? 502;
  const numeric = Number(rawCode);
  const code = Number.isFinite(numeric) ? numeric : 504;
  return {
    code,
    message: typeof error.message === 'string' && error.message ? error.message : `Upstream returned HTTP ${code}`,
    reason: typeof error.code === 'string' && !/^\d+$/.test(error.code) ? error.code : undefined,
  };
}

function readHttpError(response, chunks) {
  const text = Buffer.concat(chunks).toString('utf8');
  const parsed = parseJson(Buffer.from(text));
  const message = parsed?.error?.message || parsed?.message || `Upstream returned HTTP ${response.statusCode}`;
  return { code: response.statusCode || 502, message };
}

function streamGeneration(req, res, requestBody, options) {
  const model = requestBody?.model;
  const rows = readRows(options.dataDirectory);
  const row = resolveConfiguredSubagentModel(rows, model, options.dataDirectory);
  if (!row) {
    json(res, 404, geminiError(404, `Unknown managed model: ${model || '(missing)'}`));
    return;
  }

  const gemini = requestBody.request && typeof requestBody.request === 'object' ? requestBody.request : requestBody;
  const effort = row.reasoningEffort;
  const translated = mapGeminiToOpenAI(gemini, row.externalModelName || row.name, effort);
  const toolsEnabled = Boolean(translated.payload.tools && translated.payload.tool_choice !== 'none');
  const requiredTool = translated.payload.tool_choice === 'required';
  const declaredTools = new Map(
    (translated.payload.tools || [])
      .filter(tool => typeof tool?.function?.name === 'string' && tool.function.name)
      .map(tool => [tool.function.name, tool.function]),
  );
  const wrapped = !options.standard;

  let headersSent = false;
  let finished = false;
  let interim;
  let heartbeat;
  let upstreamResponse;
  let finishValue;
  let thought = '';
  let emittedText = '';
  let openPartialIndex = null;
  const textFilter = new TextStreamFilter(toolsEnabled);
  const calls = new Map();

  const clearTimers = () => {
    clearTimeout(interim);
    clearInterval(heartbeat);
  };

  const ensureHeaders = () => {
    if (headersSent) return;
    headersSent = true;
    clearTimeout(interim);
    res.writeHead(200, {
      'content-type': 'text/event-stream; charset=utf-8',
      'cache-control': 'no-store',
      connection: 'keep-alive',
    });
    if (finished) return;
    heartbeat = setInterval(() => {
      if (!finished && !res.writableEnded) res.write(': keepalive\n\n');
    }, 15000);
    heartbeat.unref?.();
  };

  const closeWithError = (code, message, reason) => {
    if (finished) return;
    finished = true;
    clearTimers();
    const error = geminiError(code, message, reason);
    if (headersSent) writeBare(res, error);
    else json(res, Number(code) || 502, error);
    if (!res.writableEnded) res.end();
    upstreamResponse?.destroy();
  };

  const endStream = value => {
    finished = true;
    clearTimers();
    ensureHeaders();
    writeSse(res, value, wrapped);
    res.end();
  };

  const emitParts = (parts, finish) => {
    if (!parts.length && !finish) return;
    ensureHeaders();
    writeSse(res, candidate(parts, finish), wrapped);
  };

  const failStream = message => {
    closeWithError(502, message);
  };

  const declarationFor = name => declaredTools.get(name);

  const callState = index => {
    let call = calls.get(index);
    if (!call) {
      call = {
        index,
        id: '',
        name: '',
        rawArgs: '',
        parser: null,
        parserSchema: undefined,
        parserRawLength: 0,
        pendingEvents: [],
        argChunks: 0,
        opened: false,
        closed: false,
      };
      calls.set(index, call);
    }
    return call;
  };

  const ensureParser = call => {
    const schema = declarationFor(call.name)?.parameters;
    if (call.parser && call.parserSchema === schema) {
      const piece = call.rawArgs.slice(call.parserRawLength);
      call.parserRawLength = call.rawArgs.length;
      if (!piece) {
        return {
          events: [], complete: call.parser.complete, invalid: call.parser.invalid,
          error: call.parser.error, reset: false,
        };
      }
      const result = call.parser.write(piece);
      return { ...result, reset: false };
    }
    call.parser = new ArgumentStream(schema);
    call.parserSchema = schema;
    call.parserRawLength = call.rawArgs.length;
    call.pendingEvents = [];
    if (!call.rawArgs) {
      return { events: [], complete: false, invalid: false, error: '', reset: true };
    }
    const result = call.parser.write(call.rawArgs);
    return { ...result, reset: true };
  };

  const emitCompleteCall = call => {
    const declaration = declarationFor(call.name);
    let args;
    try {
      args = call.rawArgs.trim() ? JSON.parse(call.rawArgs) : {};
    } catch {
      args = undefined;
    }
    if (!declaration || !args || typeof args !== 'object' || Array.isArray(args)) {
      failStream('The upstream returned an undeclared tool or invalid tool arguments');
      return false;
    }
    emitParts([{ functionCall: {
      name: call.name,
      id: call.id,
      args: normalizeArgumentKeys(args, declaration.parameters),
    } }]);
    call.opened = true;
    call.closed = true;
    call.pendingEvents = [];
    return true;
  };

  const emitOpeningPartial = call => {
    emitParts([{ functionCall: {
      name: call.name,
      id: call.id,
      partialArgs: call.pendingEvents,
      willContinue: true,
    } }]);
    call.opened = true;
    call.closed = false;
    call.pendingEvents = [];
    openPartialIndex = call.index;
  };

  const flushQueuedCalls = () => {
    if (finished || openPartialIndex !== null) return;
    for (const call of [...calls.values()].sort((left, right) => left.index - right.index)) {
      if (call.closed || call.opened) continue;
      if (!declarationFor(call.name)) {
        if (call.argChunks >= 2) {
          failStream('The upstream returned an undeclared tool or invalid tool arguments');
          return;
        }
        continue;
      }
      const result = ensureParser(call);
      if (result.invalid) {
        failStream('The upstream returned an undeclared tool or invalid tool arguments');
        return;
      }
      if (result.reset) call.pendingEvents = [];
      call.pendingEvents.push(...result.events);
      if (result.complete) {
        if (!emitCompleteCall(call)) return;
        continue;
      }
      if (call.argChunks >= 2) {
        emitOpeningPartial(call);
        return;
      }
    }
  };

  const processCall = call => {
    if (finished || call.closed) return;
    const declaration = declarationFor(call.name);
    if (!declaration) {
      if (call.opened || call.argChunks >= 2) {
        failStream('The upstream returned an undeclared tool or invalid tool arguments');
      }
      return;
    }
    const result = ensureParser(call);
    if (result.invalid) {
      failStream('The upstream returned an undeclared tool or invalid tool arguments');
      return;
    }
    if (!call.opened) {
      if (result.reset) call.pendingEvents = [];
      call.pendingEvents.push(...result.events);
      if (result.complete) {
        if (openPartialIndex !== null && openPartialIndex !== call.index) return;
        emitCompleteCall(call);
        return;
      }
      if (call.argChunks >= 2 && openPartialIndex === null) {
        emitOpeningPartial(call);
      }
      return;
    }
    if (openPartialIndex !== call.index) {
      call.pendingEvents.push(...result.events);
      return;
    }
    if (result.complete) {
      emitParts([{ functionCall: {
        partialArgs: result.events,
        willContinue: false,
      } }]);
      call.closed = true;
      openPartialIndex = null;
      flushQueuedCalls();
      return;
    }
    if (result.events.length) {
      emitParts([{ functionCall: {
        partialArgs: result.events,
        willContinue: true,
      } }]);
    }
  };

  const finalizeCalls = () => {
    for (const call of [...calls.values()].sort((left, right) => left.index - right.index)) {
      if (call.closed) continue;
      if (!declarationFor(call.name)) {
        failStream('The upstream returned an undeclared tool or invalid tool arguments');
        return false;
      }
      if (call.opened) {
        const finish = call.parser ? call.parser.finish() : { events: [], complete: false, invalid: true };
        if (finish.invalid || !finish.complete) {
          failStream('The upstream returned an undeclared tool or invalid tool arguments');
          return false;
        }
        emitParts([{ functionCall: {
          partialArgs: finish.events,
          willContinue: false,
        } }]);
        call.closed = true;
        if (openPartialIndex === call.index) openPartialIndex = null;
        continue;
      }
      if (!emitCompleteCall(call)) return false;
    }
    return true;
  };

  const emitFinal = () => {
    if (finished) return;
    const trailing = textFilter.finish();
    if (trailing) {
      emittedText += trailing;
      emitParts([{ text: trailing }]);
    }
    if (!finishValue) {
      closeWithError(502, 'Upstream stream ended before completion');
      return;
    }
    const reason = finishReason(finishValue);
    if (!reason) {
      closeWithError(502, `Upstream returned an unsupported finish reason: ${finishValue}`);
      return;
    }
    if (reason === 'MAX_TOKENS' || reason === 'SAFETY') {
      endStream(candidate([], reason));
      return;
    }
    if (!finalizeCalls()) return;
    if (requiredTool && calls.size === 0) {
      closeWithError(502, 'Antigravity required a tool call, but the upstream model completed without one.');
      return;
    }
    if (calls.size === 0 && textFilter.suppressed) {
      const printed = textFilter.marker.startsWith('```') || textFilter.marker.startsWith('~~~');
      closeWithError(502, printed
        ? 'The upstream returned a printed tool_call instead of a structured call'
        : 'The upstream returned a simulated tool result or printed tool_call without a structured call');
      return;
    }
    if (calls.size === 0 && (!emittedText.trim() || finishValue === 'tool_calls')) {
      closeWithError(502, 'The upstream returned without assistant text or structured tool calls');
      return;
    }
    endStream(candidate([], 'STOP'));
  };

  const handleData = value => {
    if (value === '[DONE]') {
      emitFinal();
      upstreamResponse.destroy();
      return;
    }
    const parsed = parseJson(Buffer.from(value));
    if (!parsed) return;
    if (parsed.error) {
      const error = parseUpstreamError(parsed);
      closeWithError(error.code, error.message, error.reason);
      return;
    }
    const choice = parsed.choices?.find(item => (item.index ?? 0) === 0);
    if (!choice) return;
    const delta = choice.delta || {};
    if (typeof delta.reasoning_content === 'string' && delta.reasoning_content) {
      thought += delta.reasoning_content;
      emitParts([{ text: delta.reasoning_content, thought: true }]);
    }
    if (typeof delta.reasoning === 'string' && delta.reasoning) {
      thought += delta.reasoning;
      emitParts([{ text: delta.reasoning, thought: true }]);
    }
    const content = typeof delta.content === 'string' ? delta.content : '';
    if (content) {
      const visible = textFilter.feed(content);
      if (visible) {
        emittedText += visible;
        emitParts([{ text: visible }]);
      }
    }
    for (const incoming of Array.isArray(delta.tool_calls) ? delta.tool_calls : []) {
      const index = Number.isInteger(incoming.index) ? incoming.index : 0;
      const call = callState(index);
      if (incoming.id) call.id = incoming.id;
      if (incoming.function?.name) {
        if (call.opened) {
          failStream('The upstream returned an undeclared tool or invalid tool arguments');
          return;
        }
        call.name += incoming.function.name;
      }
      const argsPiece = typeof incoming.function?.arguments === 'string'
        ? incoming.function.arguments
        : '';
      if (argsPiece) {
        call.rawArgs += argsPiece;
        call.argChunks += 1;
      }
      processCall(call);
      if (finished) return;
    }
    if (choice.finish_reason) finishValue = choice.finish_reason;
  };

  const consume = response => {
    upstreamResponse = response;
    if (response.statusCode !== 200) {
      const chunks = [];
      response.on('data', chunk => chunks.push(chunk));
      response.on('end', () => {
        const error = readHttpError(response, chunks);
        closeWithError(error.code, error.message);
      });
      response.on('error', () => closeWithError(response.statusCode, 'Upstream error response was interrupted'));
      return;
    }
    response.setEncoding('utf8');
    let buffer = '';
    response.on('data', chunk => {
      buffer += chunk;
      let newline;
      while (!finished && (newline = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, newline).replace(/\r$/, '');
        buffer = buffer.slice(newline + 1);
        if (line === '') continue;
        if (line.startsWith(':')) {
          ensureHeaders();
          res.write(`${line}\n\n`);
          continue;
        }
        if (!line.startsWith('data:')) continue;
        handleData(line.slice(5).trim());
      }
    });
    response.on('end', () => {
      if (finished) return;
      if (buffer.trim().startsWith('data:')) handleData(buffer.trim().slice(5).trim());
      emitFinal();
    });
    response.on('error', () => closeWithError(502, 'The upstream stream failed'));
  };

  const request = openRouter(row, translated.payload, {
    toolMediaIndexes: translated.toolMediaIndexes,
    sessionId: translated.sessionId,
    onError: error => closeWithError(502, error.message || 'The upstream route failed'),
  }, consume);

  res.on('close', () => {
    if (!finished && !res.writableEnded) {
      finished = true;
      clearTimers();
      request.destroy();
    }
  });

  // Some routes hold the response headers while a required tool is starting.
  // A single SSE comment keeps the native scanner alive without claiming the
  // stream has produced an answer.
  interim = setTimeout(() => {
    if (!headersSent && !finished) {
      ensureHeaders();
      res.write(': waiting for upstream\n\n');
    }
  }, INTERIM_DELAY);
}

async function handleCatalog(req, res, dataDirectory) {
  const rows = readRows(dataDirectory);
  const local = buildLocalCatalog(rows, dataDirectory);
  const remote = await fetchCatalog(req.headers);
  const response = mergeCatalog(local, remote);
  debug('catalog', {
    rows: rows.length,
    local: Object.keys(local.models).length,
    remote: remote ? Object.keys(remote.models || {}).length : 0,
    total: Object.keys(response.models).length,
    sorts: response.agentModelSorts.length,
  });
  debug('catalog-response', JSON.stringify(response).slice(0, 3000));
  debug('catalog-remote', remote ? JSON.stringify(remote).slice(0, 3000) : 'none');
  json(res, 200, response);
}

function handleModels(res, rows, dataDirectory) {
  const catalog = buildLocalCatalog(rows, dataDirectory);
  json(res, 200, {
    models: Object.entries(catalog.models).map(([id, entry]) => ({
      name: catalog.byId.get(id)?.name || `models/${id}`,
      displayName: entry.displayName,
      inputTokenLimit: entry.maxTokens,
      outputTokenLimit: entry.maxOutputTokens,
    })),
  });
}

async function startStandaloneService(options) {
  if (!/^[a-f0-9]{64}$/.test(options.token) || !/^[a-f0-9-]{36}$/.test(options.instance)) {
    throw new Error('Invalid service identity');
  }
  const dataDirectory = options.dataDirectory;
  const sockets = new Set();
  const requests = new Set();
  let closing = false;

  const server = http.createServer(async (req, res) => {
    try {
      debug('request', req.method, req.url);
      if (req.url === '/_addon/health') {
        if (!equalToken(req.headers.authorization, options.token)) return json(res, 401, { error: 'Unauthorized' });
        return json(res, 200, { service: SERVICE_NAME, instance: options.instance, pid: process.pid, port: actualPort });
      }
      if (req.url === '/_addon/stop') {
        if (!equalToken(req.headers.authorization, options.token)) return json(res, 401, { error: 'Unauthorized' });
        json(res, 200, { success: true });
        setImmediate(() => {
          void stop().then(() => options.onStop?.());
        });
        return;
      }
      if (req.url?.startsWith('/v1internal:fetchAvailableModels') && req.method === 'POST') {
        return await handleCatalog(req, res, dataDirectory);
      }
      if (req.url?.startsWith('/v1beta/models') && req.method === 'GET' && !req.url.includes(':streamGenerateContent')) {
        return handleModels(res, readRows(dataDirectory), dataDirectory);
      }
      const countMatch = req.url?.match(/^\/v1beta\/(.+):countTokens(?:\?.*)?$/);
      if (countMatch && req.method === 'POST') {
        const body = parseJson(await readBody(req));
        return json(res, 200, { totalTokens: Math.ceil(Buffer.byteLength(JSON.stringify(body || {})) / 4) });
      }
      const standardMatch = req.url?.match(/^\/v1beta\/(.+):streamGenerateContent(?:\?.*)?$/);
      if (standardMatch && req.method === 'POST') {
        const body = parseJson(await readBody(req));
        if (!body) return json(res, 400, geminiError(400, 'Invalid JSON request'));
        body.model = `models/${standardMatch[1].replace(/^models\//, '')}`;
        return streamGeneration(req, res, body, { dataDirectory, standard: true });
      }
      if (req.url?.startsWith('/v1internal:streamGenerateContent') && req.method === 'POST') {
        const body = parseJson(await readBody(req));
        if (!body) return json(res, 400, geminiError(400, 'Invalid JSON request'));
        return streamGeneration(req, res, body, { dataDirectory, standard: false });
      }
      if (req.url?.startsWith('/v1internal:countTokens') && req.method === 'POST') {
        const body = parseJson(await readBody(req));
        const text = JSON.stringify(body || {});
        return json(res, 200, { totalTokens: Math.ceil(Buffer.byteLength(text) / 4) });
      }
      if (req.url?.startsWith('/v1internal:') || req.url?.startsWith('/v1internal/')) {
        const body = req.method === 'GET' || req.method === 'HEAD' ? Buffer.alloc(0) : await readBody(req);
        const upstream = proxyGoogle(req, res, body);
        requests.add(upstream);
        upstream.on('close', () => requests.delete(upstream));
        return;
      }
      json(res, 404, geminiError(404, 'Not found'));
    } catch (error) {
      if (!res.headersSent) json(res, error.status || 502, geminiError(error.status || 502, error.message));
      else res.destroy(error);
    }
  });

  server.on('connection', socket => {
    sockets.add(socket);
    socket.on('close', () => sockets.delete(socket));
  });

  let actualPort = 0;
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(options.port, '127.0.0.1', () => {
      server.off('error', reject);
      actualPort = server.address().port;
      resolve();
    });
  });

  const stop = () => {
    if (closing) return Promise.resolve();
    closing = true;
    for (const request of requests) request.destroy();
    for (const socket of sockets) socket.destroy();
    return new Promise(resolve => server.close(() => resolve()));
  };

  return { port: actualPort, stop };
}

module.exports = { startStandaloneService };
