'use strict';

/**
 * Incremental OpenAI Chat tool arguments -> Gemini FunctionCall.partialArgs.
 *
 * The upstream streams one JSON string for each tool call.  Gemini carries the
 * same argument value as path-addressed PartialArg pieces so Antigravity can
 * consume the call before the whole arguments object has arrived.
 */

function normalizeArgumentKeys(value, schema) {
  if (Array.isArray(value)) return value.map(item => normalizeArgumentKeys(item, schema?.items));
  if (!value || typeof value !== 'object') return value;
  const properties = schema?.properties;
  if (!properties || typeof properties !== 'object') return value;
  // Only resolve an unambiguous required key. Optional flags such as Overwrite
  // must not become active as a side effect of correcting a spelling error.
  const declared = Object.keys(properties);
  const mapped = Object.entries(value).map(([key, item]) => {
    if (Object.hasOwn(properties, key)) return [key, item];
    const matches = declared.filter(name => name.toLowerCase() === key.toLowerCase());
    return [matches.length === 1 && schema.required?.includes(matches[0]) ? matches[0] : key, item];
  });
  if (new Set(mapped.map(([key]) => key)).size !== mapped.length) return value;
  return Object.fromEntries(mapped.map(([key, item]) => [key, normalizeArgumentKeys(item, properties[key])]));
}

function normalizedKey(key, schema) {
  const properties = schema?.properties;
  if (!properties || typeof properties !== 'object' || Object.hasOwn(properties, key)) return key;
  const matches = Object.keys(properties).filter(name => name.toLowerCase() === key.toLowerCase());
  return matches.length === 1 && schema.required?.includes(matches[0]) ? matches[0] : key;
}

function propertyPath(base, key) {
  return /^[A-Za-z_][A-Za-z0-9_]*$/.test(key)
    ? `${base}.${key}`
    : `${base}[${JSON.stringify(key)}]`;
}

const ESCAPES = {
  '"': '"',
  '\\': '\\',
  '/': '/',
  b: '\b',
  f: '\f',
  n: '\n',
  r: '\r',
  t: '\t',
};

function isHighSurrogate(code) {
  return code >= 0xd800 && code <= 0xdbff;
}

function isLowSurrogate(code) {
  return code >= 0xdc00 && code <= 0xdfff;
}

class ArgumentStream {
  constructor(schema = {}) {
    this.schema = schema || {};
    this.raw = '';
    this.stack = [];
    this.rootState = 'value';
    this.string = null;
    this.scalar = null;
    this.complete = false;
    this.invalid = false;
    this.error = '';
  }

  fail(message) {
    if (!this.invalid) {
      this.invalid = true;
      this.error = message;
    }
  }

  currentFrame() {
    return this.stack[this.stack.length - 1];
  }

  expectingValue(frame = this.currentFrame()) {
    if (!frame) return this.rootState === 'value';
    if (frame.type === 'object') return frame.state === 'value';
    return frame.state === 'valueOrEnd' || frame.state === 'value';
  }

  valueTarget() {
    if (!this.stack.length) return { path: '$', schema: this.schema };
    const frame = this.currentFrame();
    if (frame.type === 'object') {
      return { path: frame.valuePath, schema: frame.valueSchema };
    }
    return { path: `${frame.path}[${frame.nextIndex}]`, schema: frame.schema?.items };
  }

  completeValue() {
    if (!this.stack.length) {
      this.rootState = 'done';
      this.complete = true;
      return;
    }
    const parent = this.currentFrame();
    parent.hasMembers = true;
    if (parent.type === 'array') parent.nextIndex += 1;
    parent.state = 'commaOrEnd';
  }

  pushContainer(type) {
    const target = this.valueTarget();
    const frame = {
      type,
      path: target.path,
      schema: target.schema || {},
      state: type === 'object' ? 'keyOrEnd' : 'valueOrEnd',
      currentKey: null,
      valuePath: null,
      valueSchema: undefined,
      nextIndex: 0,
      hasMembers: false,
    };
    this.stack.push(frame);
  }

  closeContainer(type) {
    const frame = this.currentFrame();
    if (!frame || frame.type !== type) {
      this.fail('unexpected closing bracket');
      return null;
    }
    if (frame.state === 'value' || frame.state === 'key' || frame.state === 'colon') {
      this.fail('unexpected closing bracket');
      return null;
    }
    let events = [];
    if (!frame.hasMembers && this.stack.length > 1) {
      events = [{ jsonPath: `${frame.path}${type === 'array' ? '[]' : '{}'}` }];
    }
    this.stack.pop();
    this.completeValue();
    return events;
  }

  appendDecoded(piece) {
    const state = this.string;
    if (!state || !piece) return;
    if (state.pendingHighSurrogate) {
      const first = state.pendingHighSurrogate;
      state.pendingHighSurrogate = '';
      if (piece.length && isLowSurrogate(piece.charCodeAt(0))) {
        state.decoded += first + piece[0];
        piece = piece.slice(1);
      } else {
        state.decoded += first;
      }
    }
    if (piece && isHighSurrogate(piece.charCodeAt(piece.length - 1))) {
      state.pendingHighSurrogate = piece[piece.length - 1];
      piece = piece.slice(0, -1);
    }
    state.decoded += piece;
  }

  appendCodeUnit(code) {
    const state = this.string;
    if (!state) return;
    if (state.pendingHighSurrogate) {
      const first = state.pendingHighSurrogate;
      state.pendingHighSurrogate = '';
      if (isLowSurrogate(code)) {
        state.decoded += first + String.fromCharCode(code);
        return;
      }
      state.decoded += first;
    }
    if (isHighSurrogate(code)) {
      state.pendingHighSurrogate = String.fromCharCode(code);
      return;
    }
    state.decoded += String.fromCharCode(code);
  }

  flushString(events, continuation) {
    const state = this.string;
    if (!state || state.kind !== 'value') return;
    if (state.decoded) {
      events.push({
        jsonPath: state.path,
        stringValue: state.decoded,
        ...(continuation ? { willContinue: true } : {}),
      });
      state.emitted = true;
      state.decoded = '';
    }
  }

  finishScalar(events) {
    const scalar = this.scalar;
    if (!scalar) return true;
    this.scalar = null;
    if (scalar.type === 'number') {
      const value = Number(scalar.text);
      if (!scalar.text || !Number.isFinite(value)) {
        this.fail('invalid number');
        return false;
      }
      events.push({ jsonPath: scalar.path, numberValue: value });
    } else if (scalar.text === 'true' || scalar.text === 'false') {
      events.push({ jsonPath: scalar.path, boolValue: scalar.text === 'true' });
    } else if (scalar.text === 'null') {
      events.push({ jsonPath: scalar.path, nullValue: 'NULL_VALUE' });
    } else {
      this.fail('invalid literal');
      return false;
    }
    this.completeValue();
    return true;
  }

  write(fragment) {
    const events = [];
    if (this.invalid || this.complete) return { events, complete: this.complete, invalid: this.invalid, error: this.error };
    const input = String(fragment ?? '');
    this.raw += input;

    let index = 0;
    while (index < input.length && !this.invalid) {
      const ch = input[index];

      if (this.string) {
        const state = this.string;
        if (state.escape === 'u') {
          if (!/[0-9a-fA-F]/.test(ch)) {
            this.fail('invalid unicode escape');
            break;
          }
          state.hex += ch;
          index += 1;
          if (state.hex.length === 4) {
            this.appendCodeUnit(Number.parseInt(state.hex, 16));
            state.hex = '';
            state.escape = null;
          }
          continue;
        }
        if (state.escape === '\\') {
          if (ch === 'u') {
            state.escape = 'u';
            state.hex = '';
            index += 1;
            continue;
          }
          const decoded = ESCAPES[ch];
          if (decoded === undefined) {
            this.fail('invalid escape');
            break;
          }
          this.appendDecoded(decoded);
          state.escape = null;
          index += 1;
          continue;
        }
        if (ch === '\\') {
          state.escape = '\\';
          index += 1;
          continue;
        }
        if (ch === '"') {
          index += 1;
          if (state.kind === 'key') {
            const frame = this.currentFrame();
            const key = state.decoded + (state.pendingHighSurrogate || '');
            const normalized = normalizedKey(key, frame.schema);
            frame.currentKey = normalized;
            frame.valuePath = propertyPath(frame.path, normalized);
            frame.valueSchema = frame.schema?.properties?.[normalized];
            frame.state = 'colon';
            this.string = null;
            continue;
          }
          if (state.pendingHighSurrogate) {
            state.decoded += state.pendingHighSurrogate;
            state.pendingHighSurrogate = '';
          }
          if (state.decoded || !state.emitted) {
            events.push({ jsonPath: state.path, stringValue: state.decoded });
          } else {
            events.push({ jsonPath: state.path, stringValue: '' });
          }
          this.string = null;
          this.completeValue();
          continue;
        }
        this.appendDecoded(ch);
        index += 1;
        continue;
      }

      if (this.scalar) {
        if (/[\s,}\]]/.test(ch)) {
          if (!this.finishScalar(events)) break;
          continue;
        }
        this.scalar.text += ch;
        index += 1;
        continue;
      }

      if (/\s/.test(ch)) {
        index += 1;
        continue;
      }

      const frame = this.currentFrame();

      if (ch === '{') {
        if (!this.expectingValue(frame)) {
          this.fail('unexpected object');
          break;
        }
        this.pushContainer('object');
        index += 1;
        continue;
      }
      if (ch === '[') {
        if (!this.expectingValue(frame)) {
          this.fail('unexpected array');
          break;
        }
        this.pushContainer('array');
        index += 1;
        continue;
      }
      if (ch === '}') {
        if (!frame || frame.type !== 'object' || !['keyOrEnd', 'commaOrEnd'].includes(frame.state)) {
          this.fail('unexpected object close');
          break;
        }
        const closed = this.closeContainer('object');
        if (closed === null) break;
        events.push(...closed);
        index += 1;
        continue;
      }
      if (ch === ']') {
        if (!frame || frame.type !== 'array' || !['valueOrEnd', 'commaOrEnd'].includes(frame.state)) {
          this.fail('unexpected array close');
          break;
        }
        const closed = this.closeContainer('array');
        if (closed === null) break;
        events.push(...closed);
        index += 1;
        continue;
      }
      if (ch === ':') {
        if (!frame || frame.type !== 'object' || frame.state !== 'colon') {
          this.fail('unexpected colon');
          break;
        }
        frame.state = 'value';
        index += 1;
        continue;
      }
      if (ch === ',') {
        if (!frame || frame.state !== 'commaOrEnd') {
          this.fail('unexpected comma');
          break;
        }
        frame.state = frame.type === 'object' ? 'key' : 'value';
        index += 1;
        continue;
      }
      if (ch === '"') {
        if (frame && frame.type === 'object' && (frame.state === 'keyOrEnd' || frame.state === 'key')) {
          this.string = {
            kind: 'key', path: null, decoded: '', emitted: false,
            escape: null, hex: '', pendingHighSurrogate: '',
          };
          index += 1;
          continue;
        }
        const expectingValue = frame
          ? this.expectingValue(frame)
          : this.expectingValue();
        if (!expectingValue) {
          this.fail('unexpected string');
          break;
        }
        const target = this.valueTarget();
        this.string = {
          kind: 'value', path: target.path, decoded: '', emitted: false,
          escape: null, hex: '', pendingHighSurrogate: '',
        };
        index += 1;
        continue;
      }

      const expectingValue = frame
        ? this.expectingValue(frame)
        : this.expectingValue();
      if (!expectingValue) {
        this.fail('unexpected token');
        break;
      }
      if (ch === '-' || /[0-9]/.test(ch)) {
        const target = this.valueTarget();
        this.scalar = { type: 'number', path: target.path, text: ch };
        index += 1;
        continue;
      }
      if (ch === 't' || ch === 'f' || ch === 'n') {
        const target = this.valueTarget();
        this.scalar = { type: 'literal', path: target.path, text: ch };
        index += 1;
        continue;
      }
      this.fail('unexpected value');
      break;
    }

    if (!this.invalid && this.string && this.string.kind === 'value') {
      this.flushString(events, true);
    }
    return { events, complete: this.complete, invalid: this.invalid, error: this.error };
  }

  finish() {
    const events = [];
    if (this.invalid) return { events, complete: false, invalid: true, error: this.error };
    if (this.string) {
      this.fail('unterminated string');
      return { events, complete: false, invalid: true, error: this.error };
    }
    if (this.scalar) {
      if (!this.finishScalar(events)) {
        return { events, complete: false, invalid: true, error: this.error };
      }
    }
    if (this.stack.length || this.rootState !== 'done' || !this.complete) {
      this.fail('incomplete JSON');
      return { events, complete: false, invalid: true, error: this.error };
    }
    return { events, complete: true, invalid: false, error: '' };
  }
}

module.exports = { ArgumentStream, normalizeArgumentKeys };
