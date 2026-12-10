import type { GeminiBody } from './requestOptions';

const toolPrefix = '[Tool result for ';
const assistantLabel = '[Assistant]:';
const toolLabel = /^\[Tool result for ([A-Za-z0-9_.:-]{1,128})\]:/;

/** A relay may serialize tool receipts into content after a real tool round. */
export class ToolTranscript {
  results = 0;
  private inResult = false;
  private afterLabel = false;
  private atStart = true;
  private pending = '';
  private fence = '';

  private constructor(private readonly names: Set<string>) {}

  static forRequest(body: GeminiBody): ToolTranscript | undefined {
    const names = new Set<string>();
    for (const content of body.contents ?? []) {
      for (const part of content.parts ?? []) {
        const response = part.functionResponse as { name?: string } | undefined;
        if (typeof response?.name === 'string') names.add(response.name);
      }
    }
    return names.size ? new ToolTranscript(names) : undefined;
  }

  cleanReplay(body: GeminiBody): GeminiBody {
    if (!body.contents) return body;
    let afterResult = false;
    let changed = false;
    const contents = body.contents.flatMap(content => {
      if (content.parts?.some(part => part.functionResponse)) afterResult = true;
      if (!afterResult || content.role !== 'model' || !content.parts) return [content];
      const scanner = new ToolTranscript(this.names);
      let lastText = -1;
      const parts = content.parts.map((part, index) => {
        if (part.thought || typeof part.text !== 'string') return part;
        lastText = index;
        return { ...part, text: scanner.consume(part.text) };
      });
      const suffix = scanner.finish();
      if (suffix && lastText >= 0) parts[lastText] = { ...parts[lastText], text: String(parts[lastText].text) + suffix };
      if (!scanner.results) return [content];
      changed = true;
      if (parts.every(part => !part.thought && typeof part.text === 'string' && !part.text.trim())) return [];
      return [{ ...content, parts }];
    });
    return changed ? { ...body, contents } : body;
  }

  consume(text: string): string {
    const lines = text.split('\n');
    return lines.map((line, index) => this.line(line + (index < lines.length - 1 ? '\n' : ''))).join('');
  }

  finish(): string {
    return this.line('', true);
  }

  private body(text: string): string {
    if (text) this.atStart = text.endsWith('\n');
    return this.inResult ? '' : text;
  }

  private line(piece: string, final = false): string {
    if (this.afterLabel) {
      piece = piece.replace(/^[ \t\r]+/, '');
      if (!piece) return '';
      this.afterLabel = false;
      if (piece === '\n') return '';
      this.atStart = false;
    }
    if (!this.atStart) return this.body(piece);
    const line = this.pending + piece;
    this.pending = '';
    const probe = line.replace(/^ {0,3}/, '');
    // Indented code and block quotes carry literal examples.
    if (probe.startsWith(' ')) return this.body(line);
    if (!this.inResult && /^(?:`{1,3}|~{1,3})/.test(probe)) {
      if (!final && !line.endsWith('\n') && line.length <= 256) {
        this.pending = line;
        return '';
      }
      const match = /^(`{3,}|~{3,})([^\r\n]*)/.exec(probe);
      if (match) {
        const [, marker, info] = match;
        if (this.fence) {
          if (marker[0] === this.fence[0] && marker.length >= this.fence.length && !info.trim()) this.fence = '';
        } else if (marker[0] !== '`' || !info.includes('`')) this.fence = marker;
      }
      return this.body(line);
    }
    if (this.fence) return this.body(line);
    const match = toolLabel.exec(probe);
    if (match && this.names.has(match[1])) {
      this.results += 1;
      this.inResult = true;
      return this.body(line);
    }
    if (this.results && probe.startsWith(assistantLabel)) {
      this.inResult = false;
      this.afterLabel = true;
      return this.line(probe.slice(assistantLabel.length), final);
    }
    if (!final && !line.endsWith('\n') && (
      toolPrefix.startsWith(probe) ||
      (probe.startsWith(toolPrefix) && /^[A-Za-z0-9_.:-]{0,128}\]?$/.test(probe.slice(toolPrefix.length))) ||
      (this.results && assistantLabel.startsWith(probe))
    )) {
      this.pending = line;
      return '';
    }
    return this.body(line);
  }
}
