'use strict';

/**
 * Build Antigravity's native catalog from this router's managed rows.
 *
 * The catalog is a projection of `custom_models.json`: one family with one
 * entry per reasoning level. IDs are derived from the family slug and level so
 * the picker and generation resolve the same row without a second registry.
 */

const fs = require('node:fs');
const path = require('node:path');

const LEVELS = ['low', 'medium', 'high', 'xhigh', 'max'];
const LEVEL_NAMES = {
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  xhigh: 'Extra High',
  max: 'Max',
};
const CHECKPOINT_DEFAULT = 50000;
const PLACEHOLDER_CAPACITY = 651;
const PLACEHOLDER_START = 100;
const IDENTITY_FILE = 'custom_model_identities.json';

const MIME_TYPES = {
  'image/png': true,
  'image/jpeg': true,
  'image/webp': true,
  'image/gif': true,
  'text/plain': true,
  'text/markdown': true,
  'text/html': true,
  'text/css': true,
  'text/xml': true,
  'text/csv': true,
  'application/json': true,
  'application/pdf': true,
  'application/x-javascript': true,
  'application/x-typescript': true,
  'application/x-python-code': true,
  'application/x-ipynb+json': true,
};

function slug(value) {
  const text = String(value || '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  return text || 'model';
}

function familyOf(row) {
  return String(row.effortGroup || row.externalModelName || row.name || 'model').replace(/^models\//, '');
}

function levelOf(row) {
  return LEVELS.includes(row.reasoningEffort) ? row.reasoningEffort : undefined;
}

function baseCandidate(row) {
  const base = `custom-${slug(familyOf(row))}`;
  const level = levelOf(row);
  return { base, level, candidate: level ? `${base}-${level}` : base };
}

function catalogModelSlug(row, rows) {
  const { base, level, candidate } = baseCandidate(row);
  // Rank duplicates by name, not by file order. The catalog and the generation
  // resolver receive rows in different orders (a picker can resolve a stale ID
  // against the current file), so an order-dependent suffix would make the
  // same picker ID point at a different row after a sync.
  const peers = rows
    .filter(other => baseCandidate(other).candidate === candidate)
    .sort((left, right) => String(left.name).localeCompare(String(right.name)));
  const rank = peers.indexOf(row);
  if (rank <= 0) return candidate;
  // Keep the level as the final suffix; disambiguate the family instead. This
  // keeps `Case.A` and `case-a` distinct without making `-low` and `-max`
  // stop sharing a prefix.
  return level ? `${base}-${rank + 1}-${level}` : `${candidate}-${rank + 1}`;
}

function placeholder(index) {
  return `MODEL_PLACEHOLDER_M${index}`;
}

function readIdentityAssignments(dataDirectory) {
  const assignments = new Map();
  const reserved = new Set();
  if (!dataDirectory) return { assignments, reserved };
  try {
    const state = JSON.parse(fs.readFileSync(path.join(dataDirectory, IDENTITY_FILE), 'utf8'));
    if (state?.version !== 1) return { assignments, reserved };
    for (const [name, value] of Object.entries(state.assignments || {})) {
      if (typeof name === 'string' && Number.isInteger(value) && value >= 0 && value < PLACEHOLDER_CAPACITY) {
        assignments.set(name, value);
      }
    }
    for (const value of Array.isArray(state.reserved) ? state.reserved : []) {
      if (Number.isInteger(value) && value >= 0 && value < PLACEHOLDER_CAPACITY) reserved.add(value);
    }
  } catch {
    /* A missing or unreadable identity file keeps this bridge usable. */
  }
  return { assignments, reserved };
}

function allocatePlaceholders(rows, identity) {
  const assigned = identity.assignments;
  const used = new Set(identity.reserved);
  for (const row of rows) {
    const value = assigned.get(row.name);
    if (value !== undefined) used.add(value);
  }
  const result = new Map();
  for (const row of [...rows].sort((left, right) => String(left.name).localeCompare(String(right.name)))) {
    let index = assigned.get(row.name);
    if (index === undefined || identity.reserved.has(index) || [...result.values()].includes(index)) {
      index = undefined;
      for (let offset = 0; offset < PLACEHOLDER_CAPACITY; offset++) {
        const candidate = (PLACEHOLDER_START + offset) % PLACEHOLDER_CAPACITY;
        if (!used.has(candidate) && ![...result.values()].includes(candidate)) {
          index = candidate;
          break;
        }
      }
    }
    if (index === undefined) continue;
    result.set(row.name, index);
  }
  return result;
}

function checkpoint(row) {
  const maxTokens = Number(row.contextWindow);
  const output = Number(row.maxOutputTokens);
  if (!Number.isFinite(maxTokens) || !Number.isFinite(output) || maxTokens <= output) return undefined;
  // Antigravity's context indicator and checkpoint limit use the input budget
  // left after reserving the model's output allowance.
  const context = maxTokens - output;
  const maxTokenLimit = Math.max(0, Math.floor(context));
  const percent = Number(row.compactionThresholdPercent);
  const threshold = Number.isFinite(percent) && percent > 0 && percent < 100
    ? Math.floor(context * percent / 100)
    : CHECKPOINT_DEFAULT;
  if (maxTokenLimit <= threshold) return undefined;
  return Number.isFinite(percent) && percent > 0 && percent < 100
    ? { maxTokenLimit, tokenThreshold: threshold }
    : { tokenThreshold: threshold };
}

function modelEntry(row, index) {
  const level = levelOf(row);
  const entry = {
    displayName: row.displayName || `${familyOf(row)} (${LEVEL_NAMES[level] || 'Default'})`,
    supportsImages: row.supportsVision !== false && row.supportsImages !== false,
    supportsThinking: row.supportsThinking !== false,
    supportsVideo: false,
    supportedMimeTypes: MIME_TYPES,
    recommended: true,
    quotaInfo: { remainingFraction: 1 },
    maxTokens: Number(row.contextWindow) || 128000,
    maxOutputTokens: Number(row.maxOutputTokens) || 8192,
    tokenizerType: 'LLAMA_WITH_SPECIAL',
    model: placeholder(index),
    apiProvider: 'API_PROVIDER_GOOGLE_GEMINI',
    modelProvider: 'MODEL_PROVIDER_GOOGLE',
  };
  const experiment = checkpoint(row);
  if (experiment) {
    entry.modelExperiments = {
      experiments: {
        CASCADE_USE_EXPERIMENT_CHECKPOINTER: { stringValue: JSON.stringify(experiment) },
      },
    };
  }
  return entry;
}

function buildLocalCatalog(rows, dataDirectory) {
  const identity = readIdentityAssignments(dataDirectory);
  const placeholders = allocatePlaceholders(rows, identity);
  const models = {};
  const groupedModels = {};
  const groups = new Map();
  const byId = new Map();
  const byName = new Map();
  const byPlaceholder = new Map();
  const modelIds = [];

  rows.forEach((row, index) => {
    const id = catalogModelSlug(row, rows);
    const family = familyOf(row);
    const level = levelOf(row);
    const entry = modelEntry(row, placeholders.get(row.name) ?? index);
    models[id] = entry;
    modelIds.push(id);
    byId.set(id, row);
    byName.set(row.name, row);
    byPlaceholder.set(entry.model, row);
    const groupKey = `custom-${slug(family)}`;
    if (!groups.has(groupKey)) groups.set(groupKey, { displayName: family, levels: [] });
    if (level && !groups.get(groupKey).levels.some(item => item.thinkingSuffix === level)) {
      groups.get(groupKey).levels.push({ thinkingSuffix: level, thinkingDisplayName: LEVEL_NAMES[level] });
    }
  });

  for (const [groupKey, group] of groups) {
    const levels = LEVELS.filter(level => group.levels.some(item => item.thinkingSuffix === level))
      .map(level => group.levels.find(item => item.thinkingSuffix === level));
    groupedModels[groupKey] = {
      displayName: group.displayName,
      supportedThinkingLevels: levels,
      defaultThinkingSuffix: levels.some(item => item.thinkingSuffix === 'high')
        ? 'high'
        : levels.at(-1)?.thinkingSuffix,
    };
  }

  return {
    models,
    groupedModels,
    agentModelSorts: [{ displayName: 'Custom models', groups: [{ displayName: 'Custom models', modelIds }] }],
    byId,
    byName,
    byPlaceholder,
  };
}

function mergeCatalog(local, remote) {
  if (!remote || typeof remote !== 'object') return local;
  const localIds = local.agentModelSorts.flatMap(sort => sort.groups.flatMap(group => group.modelIds || []));
  const remoteSorts = Array.isArray(remote.agentModelSorts) ? remote.agentModelSorts : [];
  const sorts = remoteSorts.length
    ? remoteSorts.map(sort => ({
        ...sort,
        groups: Array.isArray(sort.groups) ? sort.groups.map(group => ({ ...group, modelIds: [...(group.modelIds || [])] })) : [],
      }))
    : local.agentModelSorts.map(sort => ({ ...sort, groups: sort.groups.map(group => ({ ...group, modelIds: [...group.modelIds] })) }));
  if (sorts.length) {
    if (!sorts[0].groups.length) sorts[0].groups.push({ modelIds: [] });
    const first = sorts[0].groups[0];
    first.modelIds = [...new Set([...(first.modelIds || []), ...localIds])];
  }
  return {
    models: { ...local.models, ...(remote.models && typeof remote.models === 'object' ? remote.models : {}) },
    groupedModels: {
      ...local.groupedModels,
      ...(remote.groupedModels && typeof remote.groupedModels === 'object' ? remote.groupedModels : {}),
    },
    agentModelSorts: sorts,
    byId: local.byId,
    byName: local.byName,
    byPlaceholder: local.byPlaceholder,
  };
}

function isLevel(value) {
  return LEVELS.includes(value);
}

function resolveConfiguredSubagentModel(rows, model, dataDirectory) {
  if (!Array.isArray(rows) || typeof model !== 'string' || model === '') return undefined;
  const local = buildLocalCatalog(rows, dataDirectory);
  if (local.byId.has(model)) return local.byId.get(model);
  if (local.byName.has(model)) return local.byName.get(model);
  if (local.byPlaceholder.has(model)) return local.byPlaceholder.get(model);
  if (model.startsWith('models/')) {
    const direct = model.slice('models/'.length);
    if (local.byId.has(direct)) return local.byId.get(direct);
    if (local.byPlaceholder.has(direct)) return local.byPlaceholder.get(direct);
  }

  if (model.startsWith('custom-')) {
    const rest = model.slice('custom-'.length);
    const parts = rest.split('-');
    let level;
    if (isLevel(parts.at(-1))) {
      level = parts.pop();
    }
    // Remove a collision counter (`-2`) that catalogModelSlug inserts before a
    // level, or at the end of a level-less ID.
    if (parts.length > 1 && /^[2-9]\d*$/.test(parts.at(-1))) parts.pop();
    const family = parts.join('-');
    const row = rows.find(item => slug(familyOf(item)) === family);
    if (row) return { ...row, reasoningEffort: level || row.reasoningEffort };
  }
  return undefined;
}

module.exports = {
  LEVELS,
  LEVEL_NAMES,
  MIME_TYPES,
  slug,
  familyOf,
  levelOf,
  catalogModelSlug,
  buildLocalCatalog,
  mergeCatalog,
  resolveConfiguredSubagentModel,
};
