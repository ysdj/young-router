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
  'even if the user does not name an output file. Use tools for file work;',
  'explicit chat-only requests or read-only plans should stay in chat.',
].join(' ');

function textParts(parts) {
  if (!Array.isArray(parts)) return '';
  return parts.filter(part => part && typeof part.text === 'string' && !part.thought).map(part => part.text).join('');
}

function allText(parts) {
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

function unquotedLines(text) {
  const lines = String(text ?? '').split('\n');
  let fenced = false;
  return lines.map(line => {
    const fence = /^\s*```/.test(line);
    const quote = fenced || fence || /^\s*>/.test(line) || /^\s{4,}/.test(line)
      || /`[^`]*\[(?:Tool result|Assistant)\]/.test(line);
    if (fence) fenced = !fenced;
    return { line, quote };
  });
}

function hasAssistantMarker(text) {
  return unquotedLines(text).some(item => !item.quote && item.line.trim() === '[Assistant]:');
}

function isReceiptLine(line) {
  return /^\[Tool result for [^\]]+\]:/.test(line.trim());
}

function cleanAssistantText(text) {
  if (!hasAssistantMarker(text)) return text;
  const output = [];
  for (const item of unquotedLines(text)) {
    if (!item.quote && item.line.trim() === '[Assistant]:') continue;
    if (!item.quote && isReceiptLine(item.line)) continue;
    output.push(item.line);
  }
  return output.join('\n').replace(/^\n+|\n+$/g, '');
}

function isReceiptOnly(text) {
  const lines = String(text ?? '').split('\n').map(line => line.trim()).filter(Boolean);
  return lines.length > 0 && lines.every(isReceiptLine);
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
  const messages = [];
  const toolMediaIndexes = [];
  let firstCallFallback = 0;

  for (const turn of contents) {
    const parts = Array.isArray(turn?.parts) ? turn.parts : [];
    const role = turn?.role === 'model' ? 'assistant' : 'user';
    const functionCalls = parts.filter(part => part?.functionCall);
    const functionResponses = parts.filter(part => part?.functionResponse);
    const text = role === 'assistant' ? cleanAssistantText(allText(parts)) : textParts(parts);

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

  const tools = convertTools(body?.tools);
  const system = systemText(body?.systemInstruction?.parts);
  if (system) {
    messages.unshift({
      role: 'system',
      content: tools ? `${system}\n\n${TOOL_GUIDANCE}` : system,
    });
  }

  const payload = {
    model: model || 'unknown',
    messages,
    stream: true,
  };
  if (effort && LEVELS.includes(effort)) payload.reasoning_effort = effort;
  if (tools) payload.tools = tools;
  const choice = toolChoice(body?.toolConfig);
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

  return {
    payload,
    toolMediaIndexes,
    sessionId,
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
  isReceiptOnly,
  openAIContent,
  convertTools,
  toolChoice,
  mapGeminiToOpenAI,
  finishReason,
  isReceiptLine,
};
