'use strict';

/** Google's Code Assist endpoints. The local catalog is the managed fallback. */

const https = require('node:https');

const HOST = 'daily-cloudcode-pa.googleapis.com';
const DEBUG = process.env.ANTIGRAVITY_BRIDGE_DEBUG === '1';
const PASS_HEADERS = new Set([
  'authorization',
  'cookie',
  'user-agent',
  'x-goog-api-client',
  'x-goog-api-key',
  'x-goog-user-project',
  'x-cloudaicompanion-trace-id',
]);

function forwardedHeaders(headers) {
  const result = { 'content-type': 'application/json' };
  for (const [name, value] of Object.entries(headers || {})) {
    if (PASS_HEADERS.has(name.toLowerCase()) && typeof value === 'string') result[name] = value;
  }
  return result;
}

function fetchCatalog(headers) {
  return new Promise(resolve => {
    let settled = false;
    const finish = value => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    const request = https.request(
      new URL(`https://${HOST}/v1internal:fetchAvailableModels`),
      { method: 'POST', headers: forwardedHeaders(headers), timeout: 2500 },
      response => {
        const chunks = [];
        response.on('data', chunk => chunks.push(chunk));
        response.on('end', () => {
          if (response.statusCode !== 200) return finish(undefined);
          try {
            const value = JSON.parse(Buffer.concat(chunks).toString('utf8'));
            finish(value && typeof value === 'object' ? value.response || value : undefined);
          } catch {
            finish(undefined);
          }
        });
        response.on('error', () => finish(undefined));
      },
    );
    request.on('timeout', () => request.destroy());
    request.on('error', () => finish(undefined));
    request.end('{}');
  });
}

function proxyGoogle(req, res, body) {
  const headers = forwardedHeaders(req.headers);
  if (DEBUG) console.error('[bridge] google-request', req.method, req.url);
  const request = https.request(
    new URL(`https://${HOST}${req.url}`),
    { method: req.method, headers, timeout: 30000 },
    upstream => {
      if (DEBUG) {
        const chunks = [];
        upstream.on('data', chunk => chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)));
        upstream.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          console.error('[bridge] google-response', req.url, upstream.statusCode, text.length, text.slice(0, 500));
        });
      }
      res.writeHead(upstream.statusCode || 502, {
        'content-type': upstream.headers['content-type'] || 'application/json',
        'cache-control': 'no-store',
      });
      upstream.pipe(res);
    },
  );
  request.on('timeout', () => request.destroy(new Error('Google request timed out')));
  request.on('error', error => {
    if (res.headersSent) {
      res.destroy(error);
      return;
    }
    res.writeHead(502, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ error: { code: 502, message: error.message } }));
  });
  if (body && body.length) request.write(body);
  request.end();
  res.on('close', () => {
    if (!res.writableEnded) request.destroy();
  });
  return request;
}

module.exports = { fetchCatalog, proxyGoogle, forwardedHeaders };
