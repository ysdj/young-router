'use strict';

/**
 * Read the managed rows Young Router writes into Antigravity's data
 * directory. This bridge deliberately serves only rows marked `youngRouter`;
 * hand-added provider rows stay in the file but are not part of this contract.
 */

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const KEY_FILE = '.model-credentials-key';
const keyCache = new Map();

function readCredentialKey(dataDirectory) {
  const directory = path.resolve(dataDirectory);
  if (keyCache.has(directory)) return keyCache.get(directory);
  const filename = path.join(directory, KEY_FILE);
  const stat = fs.lstatSync(filename);
  if (!stat.isFile() || stat.size !== 32) throw new Error('Invalid local credential key');
  const key = fs.readFileSync(filename);
  keyCache.set(directory, key);
  return key;
}

function decryptLocal(value, dataDirectory) {
  const bytes = Buffer.from(value.slice('local-gcm:'.length), 'base64');
  if (bytes.length < 28) throw new Error('Truncated local credential');
  const key = readCredentialKey(dataDirectory);
  const decipher = crypto.createDecipheriv('aes-256-gcm', key, bytes.subarray(0, 12));
  decipher.setAuthTag(bytes.subarray(12, 28));
  return Buffer.concat([decipher.update(bytes.subarray(28)), decipher.final()]).toString('utf8');
}

function decryptValue(value, dataDirectory) {
  if (typeof value !== 'string' || value === '') return value;
  if (value.startsWith('local-gcm:')) {
    try {
      return decryptLocal(value, dataDirectory);
    } catch {
      return value;
    }
  }
  if (value.startsWith('fallback:')) {
    try {
      return Buffer.from(value.slice('fallback:'.length), 'base64').toString('utf8');
    } catch {
      return value;
    }
  }
  // `enc:` values need Electron's OS-backed keychain. Managed rows use the
  // local AES key above; leave an OS-encrypted value untouched rather than
  // pretending it is a usable bearer token.
  return value;
}

function readDocument(filename) {
  let text;
  try {
    const stat = fs.lstatSync(filename);
    if (stat.isSymbolicLink() || !stat.isFile() || stat.size > 8 * 1024 * 1024) return undefined;
    text = fs.readFileSync(filename, 'utf8');
  } catch {
    return undefined;
  }
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

function readRows(dataDirectory) {
  const filename = path.join(path.resolve(dataDirectory), 'custom_models.json');
  const document = readDocument(filename);
  if (!document) return [];
  const raw = Array.isArray(document) ? document : document.models;
  if (!Array.isArray(raw)) return [];
  const rows = [];
  for (const row of raw) {
    if (!row || typeof row !== 'object') continue;
    if (row.youngRouter !== true || row.enabled === false) continue;
    if (typeof row.name !== 'string' || row.name === '') continue;
    rows.push({ ...row, apiKey: decryptValue(row.apiKey, dataDirectory) });
  }
  return rows;
}

function routerUrl(row) {
  if (typeof row.apiUrl === 'string' && row.apiUrl.trim() !== '') return row.apiUrl.trim();
  let base = row.baseUrl || row.apiBase || row.apiEndpoint;
  if (typeof base !== 'string' || base.trim() === '') throw new Error('Managed row has no router URL');
  base = base.trim().replace(/\/+$/, '');
  if (/\/chat\/completions$/.test(base)) return base;
  if (/\/v1$/.test(base)) return `${base}/chat/completions`;
  return `${base}/v1/chat/completions`;
}

module.exports = { readRows, decryptValue, routerUrl };
