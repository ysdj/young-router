'use strict';

/** Open the OpenAI Chat request for one managed row. */

const http = require('node:http');
const https = require('node:https');
const { routerUrl } = require('./config');

function openRouter(row, payload, options, onResponse) {
  const url = new URL(routerUrl(row));
  const headers = {
    'content-type': 'application/json',
    accept: 'text/event-stream',
  };
  if (typeof row.apiKey === 'string' && row.apiKey && row.apiKey !== 'none') {
    headers.authorization = `Bearer ${row.apiKey}`;
  }
  headers['x-young-router-client'] = 'antigravity';
  if (options.toolMediaIndexes?.length) headers['x-young-router-antigravity-tool-media'] = options.toolMediaIndexes.join(',');
  if (options.sessionId) headers['x-antigravity-conversation-id'] = options.sessionId;

  const transport = url.protocol === 'https:' ? https : http;
  const request = transport.request(url, { method: 'POST', headers }, onResponse);
  request.on('error', options.onError);
  request.end(JSON.stringify(payload));
  return request;
}

module.exports = { openRouter };
