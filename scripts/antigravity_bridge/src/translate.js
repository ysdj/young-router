'use strict';

/**
 * Translate the Gemini-shaped request Antigravity sends into the OpenAI Chat
 * shape Young Router serves, and map the streamed answer back. Only the
 * managed (Young Router) path is implemented here.
 */

const crypto = require('node:crypto');
const { LEVELS } = require('./catalog');

const TOOL_GUIDANCE = [
  'Antigravity executes the declared tools when they are the right way to complete the request,',
  'even if the user does not name an output file. Use tools for file work and',
  'wait for a real tool response before reporting success. Never simulate a tool result.',
  'Send calls through the tool interface. A Markdown tool_call block cannot invoke a tool.',
  'Use the exact case-sensitive argument names and all required fields from each current declaration.',
  'If a tool reports invalid arguments, correct the rejected call using its schema; do not repeat successful calls.',
  'Use actual native tool results as the evidence for file access. If read_file or run_command succeeded,',
  'do not claim that the local files, workspace, or environment are inaccessible.',
  'A successful read proves read access to that path; it does not prove write access.',
  'For a requested file change, call the declared write_file or edit_file tool and follow its real result.',
  'Do not claim a sandbox, permission, or filesystem error unless a native tool actually returned that error.',
  'Explicit chat-only requests or read-only plans should stay in chat.',
].join(' ');

function textParts(parts) {
  if (!Array.isArray(parts)) return '';
  return parts.filter(part => part && typeof part.text === 'string' && !part.thought).map(part => part.text).join('');
}

function systemText(parts) {
  if (!Array.isArray(parts)) return '';
  return parts.filter(part => part && typeof part.text === 'string' && !part.thought)
    .map(part => part.text).filter(Boolean).join('\n\n');
}

function imageUrl(part) {
  if (!part || typeof part !== 'object') return undefined;
  if (part.inlineData && typeof part.inlineData.data === 'string') {
    return `data:${part.inlineData.mimeType || 'application/octet-stream'};base64,${part.inlineData.data}`;
  }
  if (part.fileData && typeof part.fileData.fileUri === 'string') return part.fileData.fileUri;
  return undefined;
}

function collectImages(parts) {
  if (!Array.isArray(parts)) return [];
  const images = [];
  for (const part of parts) {
    const url = imageUrl(part);
    if (url) images.push(url);
  }
  return images;
}

function cleanAssistantText(text, toolsEnabled) {
  // A printed call has no native call ID or result. Do not replay it as a
  // completed assistant action, or interpret its text as executable arguments.
  if (toolsEnabled && /^\s*(?:```|~~~)tool_call[ \t]*\r?\n\s*\{\s*"name"\s*:\s*"[\w.:-]+"\s*,\s*"arguments"\s*:/.test(text)) {
    return '';
  }
  // The receipt's body and the answer based on it may span the rest of the
  // message, even without an [Assistant] delimiter. Keep only prior prose.
  let fence = '';
  let offset = 0;
  const lines = text.split('\n');
  for (const [index, line] of lines.entries()) {
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line.replace(/\r$/, ''));
    if (marker) {
      const [, run, info] = marker;
      if (!fence && (run[0] !== '`' || !info.includes('`'))) fence = run;
      else if (run[0] === fence[0] && run.length >= fence.length && !info.trim()) fence = '';
    } else if (!fence && (
      /^ {0,3}(?:\[Tool result for [A-Za-z0-9_.:-]{1,128}\]:|\[Tool Result name="[\w.:-]+" call_id="[\w.:-]*"\]:)/.test(line)
      || (toolsEnabled && /^ {0,3}<(?:gp_)?tool_call>[ \t]*\{\s*"(?:id|name|arguments)"\s*:/.test(line))
      || (toolsEnabled && /^ {0,3}<act>[ \t]*(?:\r?\n[ \t]*)?\{\s*"(?:arguments|name)"\s*:/.test(line + '\n' + (lines[index + 1] ?? '')))
    )) {
      return text.slice(0, offset).trimEnd();
    }
    offset += line.length + 1;
  }
  return text;
}

function openAIContent(parts) {
  const text = textParts(parts);
  const images = collectImages(parts);
  if (!images.length) return text;
  const content = [];
  if (text) content.push({ type: 'text', text });
  for (const url of images) content.push({ type: 'image_url', image_url: { url } });
  return content;
}

function convertTools(tools) {
  if (!Array.isArray(tools)) return undefined;
  const converted = [];
  for (const tool of tools) {
    for (const declaration of Array.isArray(tool?.functionDeclarations) ? tool.functionDeclarations : []) {
      if (!declaration || typeof declaration.name !== 'string' || declaration.name === '') continue;
      converted.push({
        type: 'function',
        function: {
          name: declaration.name,
          description: declaration.description || '',
          parameters: declaration.parameters || { type: 'object', properties: {} },
        },
      });
    }
  }
  return converted.length ? converted : undefined;
}

function toolChoice(value) {
  const mode = value?.functionCallingConfig?.mode;
  if (mode === 'NONE') return 'none';
  if (mode === 'ANY') return 'required';
  return undefined;
}

function callId(call, fallback) {
  if (typeof call?.id === 'string' && call.id) return call.id;
  if (typeof call?.name === 'string' && call.name) return call.name;
  return fallback;
}

function mapGeminiToOpenAI(body, model, effort, options = {}) {
  const contents = Array.isArray(body?.contents) ? body.contents : [];
  const tools = convertTools(body?.tools);
  const choice = toolChoice(body?.toolConfig);
  const messages = [];
  // Tool-media positions must point into the final Chat message list.
  const system = systemText(body?.systemInstruction?.parts);
  if (system || tools) {
    messages.push({
      role: 'system',
      content: [system, tools ? TOOL_GUIDANCE : ''].filter(Boolean).join('\n\n'),
    });
  }
  const toolMediaIndexes = [];
  let firstCallFallback = 0;

  for (const turn of contents) {
    const parts = Array.isArray(turn?.parts) ? turn.parts : [];
    const role = turn?.role === 'model' ? 'assistant' : 'user';
    const functionCalls = parts.filter(part => part?.functionCall);
    const functionResponses = parts.filter(part => part?.functionResponse);
    const text = role === 'assistant' ? cleanAssistantText(textParts(parts), tools && choice !== 'none') : textParts(parts);

    if (functionCalls.length) {
      const toolCalls = functionCalls.map(part => {
        const call = part.functionCall;
        firstCallFallback += 1;
        const id = callId(call, `call_${firstCallFallback}`);
        const entry = {
          id,
          type: 'function',
          function: {
            name: call.name || '',
            arguments: JSON.stringify(call.args ?? {}),
          },
        };
        return entry;
      });
      messages.push({
        role: 'assistant',
        content: text || null,
        tool_calls: toolCalls,
      });
      continue;
    }

    if (functionResponses.length) {
      for (const part of functionResponses) {
        const response = part.functionResponse;
        const id = callId(response, response?.name || `tool_${messages.length}`);
        const content = response?.response;
        messages.push({
          role: 'tool',
          tool_call_id: id,
          content: typeof content === 'string' ? content : JSON.stringify(content ?? {}),
        });
      }
      const images = functionResponses.flatMap(part => collectImages(part.functionResponse?.parts));
      if (images.length) {
        toolMediaIndexes.push(messages.length);
        messages.push({
          role: 'user',
          content: images.map(url => ({ type: 'image_url', image_url: { url } })),
        });
      }
      if (text) messages.push({ role: 'user', content: text });
      continue;
    }

    if (role === 'assistant') {
      if (text) messages.push({ role: 'assistant', content: text });
      continue;
    }

    const openAIContentValue = openAIContent(parts);
    if (typeof openAIContentValue === 'string') {
      if (openAIContentValue) messages.push({ role: 'user', content: openAIContentValue });
    } else if (openAIContentValue.length) {
      messages.push({ role: 'user', content: openAIContentValue });
    }
  }

  const payload = {
    model: model || 'unknown',
    messages,
    stream: true,
  };
  if (effort && LEVELS.includes(effort)) payload.reasoning_effort = effort;
  if (tools) payload.tools = tools;
  if (choice) payload.tool_choice = choice;

  const generation = body?.generationConfig;
  if (generation && typeof generation === 'object') {
    if (Number.isFinite(generation.maxOutputTokens)) payload.max_tokens = generation.maxOutputTokens;
    if (Number.isFinite(generation.temperature)) payload.temperature = generation.temperature;
    if (Number.isFinite(generation.topP)) payload.top_p = generation.topP;
    if (Array.isArray(generation.stopSequences) && generation.stopSequences.length) payload.stop = generation.stopSequences;
    if (generation.responseMimeType === 'application/json') payload.response_format = { type: 'json_object' };
  }

  const cascade = body?.labels?.cascade_id;
  const sessionId = typeof cascade === 'string' && cascade
    ? crypto.createHash('sha256').update(cascade).digest('hex')
    : undefined;
  const lastTurn = contents[contents.length - 1];
  const toolFollowup = Array.isArray(lastTurn?.parts)
    && lastTurn.parts.some(part => part?.functionResponse);

  return {
    payload,
    toolMediaIndexes,
    sessionId,
    toolFollowup,
  };
}

function finishReason(value) {
  switch (value) {
    case 'stop':
    case 'tool_calls':
      return 'STOP';
    case 'length':
      return 'MAX_TOKENS';
    case 'content_filter':
      return 'SAFETY';
    default:
      return undefined;
  }
}

module.exports = {
  textParts,
  collectImages,
  cleanAssistantText,
  openAIContent,
  convertTools,
  toolChoice,
  mapGeminiToOpenAI,
  finishReason,
};
