type Message = {
  role: string; content?: unknown; tool_call_id?: string;
  tool_calls?: { id?: string; function?: { name?: string; arguments?: string } }[];
};

type Step = { title?: string; status?: string };
type PlanState = 'open' | 'openFile' | 'unverifiedFile' | undefined;
// These are promises in the model's acknowledged checklist. A title alone
// never chooses a tool destination or authorizes writing over an input file.
const fileStep = /\b(?:write|draft|save|create|edit|revise|update|produce|prepare|export)\b[^\n]{0,70}\b(?:files?|documents?|articles?|sidecars?|manuscripts?|reports?|drafts?|markdown)\b|(?:编写|撰写|起草|创建|新建|保存|写入|整理|改写|更新)[^\n]{0,24}(?:文档|文件|文章|主稿|终稿|稿件|侧车|报告)/iu;
const chatOnly = /(?:只|仅)(?:需|要)?(?:在)?(?:聊天|对话|回答)|(?:不要|不用|无需|不必|别)(?:创建|写入|写|保存|修改)(?:任何)?(?:文件|文档)|\b(?:chat[- ]only|(?:only|just) (?:in (?:the )?chat|answer|explain)|read[- ]only|(?:do not|don't) (?:write|edit|save|create) (?:any )?files?)\b/iu;
const fileNote = 'The current native checklist promises a workspace document. No successful native file write is recorded for the current document step. ' +
  'Updating the checklist or focus does not create a file. Use the real file tools for the deliverable. If a command already produced it, read back the actual output at its destination; do not overwrite it to prove it exists. Never substitute source notes or chat prose for that output. Report actual errors and respect the user\'s requested scope.';

function receipt(text: unknown): { output?: unknown; error?: unknown } | undefined {
  if (text === 'OK') return { output: text };
  if (typeof text !== 'string' || !text.trimStart().startsWith('{')) return undefined;
  try { return JSON.parse(text); } catch { return undefined; }
}

// A checklist created by the model cannot turn an informational question into
// an assignment. Keep polite action requests and questions accompanying an
// explicit assignment ("write a report explaining why ...") on the task path.
function asksForInformation(text: string): boolean {
  let question = false;
  const visible = text.replace(/@\[[^\]]*\]|`[^`\n]*`|“[^”]*”|"[^"\n]*"/g, ' ').trim();
  if (!/[?？]$/u.test(visible) && !/^(?:请问|为什么|为何|什么是|如何|怎么|谁|\b(?:what|when|where|who|why|how|which)\b)/iu.test(visible)) return false;
  const clauses = visible.split(/[。；;\n，,]/u);
  for (const clause of clauses) {
    const interrogative = /(?:为何|为什么|怎么(?:写|做|回事)|如何|谁|哪(?:天|里|个|些|一)|什么|多少)|^\s*(?:what|when|where|who|why|how|which)\b/iu.exec(clause);
    const action = fileStep.exec(clause) ?? /(?:出|写|生成|整理|改写)(?:一|这|那)(?:篇|份)/u.exec(clause);
    if (action && (!interrogative || action.index < interrogative.index)) return false;
    question ||= !!interrogative || /[?？]\s*$/u.test(clause);
  }
  return question;
}

/** Resolve only paired receipts in the current real user turn, in execution order. */
function plannerState(messages: Message[], mediaPositions: number[]): PlanState {
  const media = new Set(mediaPositions);
  const history = messages.filter((_, i) => !media.has(i));
  if (history[history.length - 1]?.role !== 'tool') return;
  let start = history.length - 1;
  while (start >= 0 && history[start].role !== 'user') start--;
  const input = history[start]?.content;
  const userText = typeof input === 'string' ? input : Array.isArray(input) ? input.map(p => p?.text ?? '').join('\n') : '';
  const request = /<USER_REQUEST>([\s\S]*?)<\/USER_REQUEST>/.exec(userText)?.[1] ?? userText;
  if (chatOnly.test(request)) return;
  let steps: Step[] = [], sawOpenFile = false, wroteFile = false, ranCommand = false, verifiedOutput = false;
  const sourceReads = new Map<string, string>();
  for (let i = start + 1; i < history.length; i++) {
    const calls = history[i].tool_calls;
    if (history[i].role !== 'assistant' || !calls?.length) continue;
    const results = new Map<string, unknown>();
    let end = i + 1;
    while (history[end]?.role === 'tool') {
      const result = history[end++]; results.set(result.tool_call_id!, result.content);
    }
    // A read to verify a shell-produced file must be a *later* round than
    // closing the plan. Reads of source material in the closing batch do not count.
    const verifying = ranCommand && sawOpenFile && steps.some(s => s.status === 'done' && fileStep.test(s.title ?? '')) &&
      !steps.some(s => s.status === 'pending' || s.status === 'in_progress');
    // Parallel results may arrive in any order. Apply the checklist for the
    // batch before crediting its file actions, without reordering the replay.
    for (const call of [...calls.filter(c => c.function?.name === 'update_steps'), ...calls.filter(c => c.function?.name !== 'update_steps')]) {
      if (!call.id || !results.has(call.id)) continue;
      const text = results.get(call.id), result = receipt(text), name = call.function?.name;
      if (result?.error) {
        // Antigravity labels validation failures before it invokes the tool.
        // Only that call was rejected. Its siblings' receipts (including the
        // new checklist) still stand, and the caller still sees the real error.
        // Execution failures can require user intervention; preserve that exit.
        if (end === history.length && !(typeof result.error === 'string' &&
            result.error.startsWith('Encountered error in tool validation:'))) return;
        continue;
      }
      if (name === 'update_steps' && result?.output === 'OK') {
        const update = JSON.parse(call.function.arguments!).steps;
        if (Array.isArray(update)) {
          // A terminology sidecar written in a previous step is not evidence
          // for a new step that writes the main document.
          if (update.some(s => s?.status === 'in_progress' && fileStep.test(s.title ?? '') &&
              !steps.some(p => p.title === s.title && p.status === 'in_progress'))) {
            wroteFile = false; verifiedOutput = false;
          }
          steps = update;
        }
        sawOpenFile ||= steps.some(s => (s?.status === 'pending' || s?.status === 'in_progress') && fileStep.test(s.title ?? ''));
      } else if (name === 'run_command') {
        ranCommand ||= typeof result?.output === 'string' && /^Command exited with code 0\b/.test(result.output);
      } else if (name === 'write_file' || name === 'edit_file' || name === 'read_file') {
        const args = JSON.parse(call.function.arguments!), path = args.Path;
        // The translator prepends the exact matched name/path only to a native
        // output receipt, never to an error or a missing file.
        const prefix = `${name} ${JSON.stringify(path)}\n`;
        if (typeof text !== 'string' || typeof path !== 'string' || !text.startsWith(prefix)) continue;
        const output = text.slice(prefix.length).trim();
        if (!output || /^(?:error\b|failed\b|not found\b)/i.test(output)) { if (end === history.length) return; continue; }
        if (name === 'read_file') {
          const range = JSON.stringify([path, args.StartLine, args.EndLine]);
          if (verifying && (!sourceReads.has(path) || (sourceReads.has(range) && sourceReads.get(range) !== output))) verifiedOutput = true;
          sourceReads.set(path, ''); sourceReads.set(range, output);
        } else wroteFile = true;
      }
    }
    i = end - 1;
  }
  if (sawOpenFile && asksForInformation(request)) return;
  const open = steps.filter(s => s?.status === 'in_progress' || s?.status === 'pending');
  if (open.length) return !wroteFile && open.some(s => s.status === 'in_progress' && fileStep.test(s.title ?? '')) ? 'openFile' : 'open';
  if (sawOpenFile && !wroteFile && !verifiedOutput && !steps.some(s => s?.status === 'failed') &&
      steps.some(s => s?.status === 'done' && fileStep.test(s.title ?? ''))) return 'unverifiedFile';
}

/** Keep explicit client restrictions. A tool-only continuation does not pick a file or a tool. */
export function applyPlannerChoice(payload: Record<string, unknown>, media: number[], toolConfig: unknown): void {
  const config = (toolConfig as { functionCallingConfig?: { mode?: string; allowedFunctionNames?: string[] } } | undefined)?.functionCallingConfig;
  if (config?.mode === 'NONE') { payload.tool_choice = 'none'; return; }
  let tools = payload.tools as { function: { name: string } }[] | undefined;
  if (!tools?.length) return;
  if (config?.allowedFunctionNames?.length) {
    const allowed = new Set(config.allowedFunctionNames);
    tools = tools.filter(tool => allowed.has(tool.function.name));
    payload.tools = tools;
  }
  if (config?.mode === 'ANY') { payload.tool_choice = 'required'; return; }
  if (payload.tool_choice != null || !tools.some(tool => tool.function.name === 'update_steps')) return;
  const messages = payload.messages as Message[];
  const state = plannerState(messages, media);
  if (!state) return;
  if (state !== 'open' && tools.some(t => ['write_file', 'edit_file'].includes(t.function.name))) {
    const first = messages[0];
    if (first?.role === 'system') payload.messages = [{ ...first, content: first.content + '\n\n' + fileNote }, ...messages.slice(1)];
    // Once the client already accepted an all-done list, another metadata
    // update cannot establish delivery. Leave the actual work, readback and
    // clarification tools; an explicit user interruption resets this state.
    if (state === 'unverifiedFile') payload.tools = tools.filter(t => ['write_file', 'edit_file', 'read_file', 'ask_question'].includes(t.function.name));
  } else if (state === 'unverifiedFile') return;
  payload.tool_choice = 'required';
}

export type PlannerCandidate = {
  content?: { parts?: { text?: string; thought?: boolean; functionCall?: { name?: string; args?: { steps?: Step[] } } }[] };
  finishReason?: string;
};

/** A file mutation and a checklist closure in one sample both *precede*
 * execution. Its text cannot be a report of their results. Let the client
 * carry out the complete batch; the next sample receives the actual receipts. */
export function pendingFileReport(candidates: PlannerCandidate[]): PlannerCandidate[] {
  const last = candidates[candidates.length - 1];
  if (last?.finishReason !== 'STOP') return candidates;
  const calls = (last.content?.parts ?? []).flatMap(p => p.functionCall ? [p.functionCall] : []);
  if (!calls.some(c => c.name === 'write_file' || c.name === 'edit_file')) return candidates;
  const update = calls.filter(c => c.name === 'update_steps').pop()?.args?.steps;
  if (!Array.isArray(update) || !update.length || !update.every(s => s?.status === 'done' || s?.status === 'skipped')) return candidates;
  return candidates.flatMap(candidate => {
    if (!candidate.content?.parts) return [candidate];
    const parts = candidate.content.parts.filter(p => p.thought || typeof p.text !== 'string' || p.functionCall);
    if (!parts.length && (!candidate.finishReason || candidate.finishReason === 'OTHER')) return [];
    return [{ ...candidate, content: { ...candidate.content, parts } }];
  });
}
