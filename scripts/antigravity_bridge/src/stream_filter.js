'use strict';

const RECEIPT_MARKERS = ['[Tool Result name=', '[Tool result for '];
const TOOL_MARKERS = [
  '```tool_call', '~~~tool_call', '<tool_call>', '<gp_tool_call>', '<act>',
];

function parseFenceLine(line) {
  const match = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
  if (!match) return null;
  const [, run, info] = match;
  if (run[0] === '`' && info.includes('`')) return null;
  return { run, info };
}

/**
 * Hold only the ambiguous prefix at the start of a line long enough to
 * recognise a printed tool call or a simulated receipt. Ordinary prose leaves
 * as soon as a character rules out every marker, and fenced examples are kept.
 */
class TextStreamFilter {
  constructor(toolsEnabled) {
    this.toolsEnabled = Boolean(toolsEnabled);
    this.mode = 'probe'; // probe | fence | stream
    this.pending = '';
    this.pendingNewline = '';
    this.fence = '';
    this.suppressed = false;
    this.marker = '';
    this.emitted = false;
  }

  markers() {
    return this.toolsEnabled ? [...RECEIPT_MARKERS, ...TOOL_MARKERS] : RECEIPT_MARKERS;
  }

  classifyMarker(probe) {
    if (this.fence) return 'none';
    for (const marker of this.markers()) {
      if (probe.startsWith(marker)) {
        this.marker = marker;
        return 'complete';
      }
      if (marker.startsWith(probe)) return 'partial';
    }
    return 'none';
  }

  suppress(marker) {
    this.suppressed = true;
    this.marker = marker || this.marker;
    this.pending = '';
    this.pendingNewline = '';
  }

  processFenceLine(line) {
    if (this.fence) {
      const parsed = parseFenceLine(line);
      if (
        parsed
        && parsed.run[0] === this.fence[0]
        && parsed.run.length >= this.fence.length
        && !parsed.info.trim()
      ) {
        this.fence = '';
      }
      return false;
    }
    const parsed = parseFenceLine(line);
    if (!parsed) return false;
    if (parsed.info.trim().startsWith('tool_call') && !this.emitted) {
      this.suppress(`${parsed.run}tool_call`);
      return true;
    }
    this.fence = parsed.run;
    return false;
  }

  feed(value) {
    if (this.suppressed) return '';
    const input = typeof value === 'string' ? value : '';
    let output = '';
    let index = 0;
    while (index < input.length && !this.suppressed) {
      const ch = input[index];
      index += 1;

      if (this.mode === 'stream') {
        if (ch === '\n') {
          this.pendingNewline = '\n';
          this.mode = 'probe';
          this.pending = '';
        } else {
          output += ch;
        }
        continue;
      }

      if (this.mode === 'fence') {
        if (ch === '\n') {
          if (this.processFenceLine(this.pending)) {
            break;
          }
          const piece = this.pendingNewline + this.pending + ch;
          if (piece) this.emitted = true;
          output += piece;
          this.pendingNewline = '';
          this.pending = '';
          this.mode = 'probe';
        } else {
          this.pending += ch;
        }
        continue;
      }

      // probe: at the beginning of a line, before the line is proven ordinary.
      if (ch === '\n') {
        const piece = this.pendingNewline + this.pending + ch;
        if (piece) this.emitted = true;
        output += piece;
        this.pendingNewline = '';
        this.pending = '';
        this.mode = 'probe';
        continue;
      }

      this.pending += ch;
      const spaces = /^ */.exec(this.pending)[0].length;
      if (spaces > 3) {
        const piece = this.pendingNewline + this.pending;
        if (piece) this.emitted = true;
        output += piece;
        this.pendingNewline = '';
        this.pending = '';
        this.mode = 'stream';
        continue;
      }
      const probe = this.pending.slice(spaces);
      if (!probe) continue;

      const fenceCandidate = (probe[0] === '`' || probe[0] === '~')
        && (this.fence || /^(```|~~~)/.test(probe) || (probe.length < 3 && /^([`~])\1*$/.test(probe)));
      if (fenceCandidate) {
        this.mode = 'fence';
        continue;
      }

      const classification = this.fence ? 'none' : this.classifyMarker(probe);
      if (classification === 'partial') continue;
      if (classification === 'complete') {
        this.suppress();
        break;
      }
      const piece = this.pendingNewline + this.pending;
      if (piece) this.emitted = true;
      output += piece;
      this.pendingNewline = '';
      this.pending = '';
      this.mode = 'stream';
    }
    return output;
  }

  finish() {
    if (this.suppressed) return '';
    let output = '';
    if (this.mode === 'fence') {
      if (!this.processFenceLine(this.pending)) {
        output += this.pendingNewline + this.pending;
      }
      this.pending = '';
      this.pendingNewline = '';
      return output;
    }
    if (this.pending) {
      output += this.pendingNewline + this.pending;
      this.pending = '';
      this.pendingNewline = '';
    } else if (this.pendingNewline) {
      output += this.pendingNewline;
      this.pendingNewline = '';
    }
    return output;
  }
}

module.exports = { TextStreamFilter, RECEIPT_MARKERS, TOOL_MARKERS };
