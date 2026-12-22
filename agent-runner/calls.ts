import { chmodSync, closeSync, constants, mkdirSync, openSync } from "node:fs";
import { join } from "node:path";
import type { Agent, AgentMessage, StreamFn } from "@earendil-works/pi-agent-core";
import { createAssistantMessageEventStream, retryAssistantCall } from "@earendil-works/pi-ai";
import type { AssistantMessage, SimpleStreamOptions, TranscriptContext } from "@earendil-works/pi-ai";
import { SessionManager, VERSION } from "@earendil-works/pi-coding-agent";
import { RunnerError, sha256 } from "./profile.ts";
import type { ResolvedRole } from "./runtime.ts";

type ErrorKind = "timeout" | "provider_error" | "pi_runtime" | "incomplete:length" | "incomplete"
  | "empty_output" | "invalid_output";

export const ERROR_KINDS: ReadonlySet<string> = new Set<ErrorKind>([
  "timeout", "provider_error", "pi_runtime", "incomplete:length", "incomplete", "empty_output", "invalid_output",
]);

function failure(message: AssistantMessage, role: ResolvedRole): ErrorKind | null {
  const stop = message.stopReason;
  if (stop === "aborted") return "timeout";
  if (stop === "error") return "provider_error";
  if (stop !== "stop" && stop !== "toolUse" && stop !== "length") return "incomplete";
  if (message.provider !== role.config.provider || message.model !== role.config.model) return "invalid_output";
  const hasTools = message.content.some(block => block.type === "toolCall");
  if (stop === "length") return hasTools ? null : "incomplete:length";
  const hasText = message.content.some(block => block.type === "text" && block.text.trim());
  if (!hasTools && !hasText) return "empty_output";
  if (hasTools !== (stop === "toolUse")) return "invalid_output";
  return null;
}

interface Invocation {
  stream: StreamFn;
  role: ResolvedRole;
  context: TranscriptContext;
  options: SimpleStreamOptions;
  timeoutMs: number;
  abort: () => void;
}

// Each retry is another provider request: the caller grants how many it can pay for and is charged before each one.
interface RetryBudget {
  available: () => number;
  consume: () => void;
}

// Only the reviewed fields cross the audit boundary. Provider error text may contain credentials.
async function attempt({ stream, role, context, options }: Invocation, number: number, timeout: number) {
  const { provider, model, reasoning, max_tokens } = role.config;
  const sessionId = options.sessionId!;
  const parameters = { maxTokens: max_tokens, reasoning, transport: "auto" as const, maxRetries: 0, sessionId };
  let response: AssistantMessage | null = null;
  let error_kind: ErrorKind | null;
  const started = performance.now();
  const request_started_at = new Date().toISOString();
  try {
    const events = await stream(role.model, context, {
      ...options, ...parameters, reasoning: reasoning === "off" ? undefined : reasoning,
    });
    // Draining keeps the event stream from buffering every delta until result() is read.
    for await (const event of events) {
      if (event.type === "done" || event.type === "error") break;
    }
    response = await events.result();
    error_kind = options.signal?.aborted ? "timeout" : failure(response, role);
  } catch {
    error_kind = options.signal?.aborted ? "timeout" : "pi_runtime";
  }
  const stop_reason = response?.stopReason ?? null;
  const meta = {
    error_kind, stop_reason, usage: response?.usage ?? null,
    seconds: (performance.now() - started) / 1000,
    identity: {
      request_started_at, requested: { provider, model },
      actual: response?.provider === provider && response.model === model ? { provider, model } : null,
      pi_version: VERSION, node_version: process.version,
      request_parameters: { max_tokens, reasoning, session_id: sessionId, timeout },
      parameters: { ...parameters, timeout, attempt: number }, stop_reason,
    },
  };
  return { meta, accepted: error_kind ? null : response, raw: response };
}

type CallMeta = Awaited<ReturnType<typeof attempt>>["meta"];
type AttemptOutcome = Awaited<ReturnType<typeof attempt>>;
const ended = new Error("attempt ended without a message");

// Transient provider failures restart the request inside this call's timeout, at most twice and only while the
// budget pays for it; aborts and other errors never retry. Every attempt reaches `record` before the next starts.
async function complete(request: Invocation, record: (meta: CallMeta, response: AssistantMessage | null) => Promise<void>,
                        budget?: RetryBudget) {
  const { options, timeoutMs, abort } = request;
  const maxRetries = Math.min(2, budget?.available() ?? 0);
  const policy = { enabled: maxRetries > 0, maxRetries, baseDelayMs: 1000, maxAgentDelayMs: 15_000 };
  let attempts = 0;
  let last: AttemptOutcome | undefined;
  const timer = setTimeout(abort, timeoutMs);
  timer.unref();
  try {
    await retryAssistantCall(async () => {
      const outcome = await attempt(request, ++attempts, timeoutMs / 1000);
      last = outcome;
      await record(outcome.meta, outcome.accepted);
      return outcome.raw ?? Promise.reject(ended);
    }, policy, options.signal, { onRetryAttemptStart: () => budget?.consume() });
  } catch (error) {
    if (error !== ended) throw error;
  } finally {
    clearTimeout(timer);
  }
  return last!;
}

// The runner is headless: an attempt may fail mid-stream and be retried, so the agent only sees the final message,
// and only after the worker acknowledges every attempt.
export function auditedStream(request: Invocation,
                              record: (meta: CallMeta, response: AssistantMessage | null) => Promise<void>,
                              fail: (error: unknown) => void, budget?: RetryBudget,
                              onTerminalError?: (kind: ErrorKind) => Promise<void>) {
  const { role, options } = request;
  const output = createAssistantMessageEventStream();
  async function deliver() {
    const { meta, accepted } = await complete(request, record, budget);
    const kind: ErrorKind | null = options.signal?.aborted ? "timeout" : meta.error_kind;
    if (!accepted || kind) {
      const resolved = kind ?? "invalid_output";
      if (resolved === "incomplete:length" || resolved !== meta.error_kind) await onTerminalError?.(resolved);
      throw new RunnerError(3, resolved);
    }
    output.push({ type: "start", partial: accepted });
    output.push({ type: "done", reason: accepted.stopReason as "stop" | "toolUse" | "length", message: accepted });
  }
  void deliver().catch(error => {
    fail(error);
    const kind = error instanceof RunnerError && ERROR_KINDS.has(error.message) ? error.message : undefined;
    const reason = kind === "timeout" ? "aborted" as const : "error" as const;
    const message: AssistantMessage = {
      role: "assistant", content: [], api: role.model.api, provider: role.model.provider, model: role.model.id,
      usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      stopReason: reason, ...(kind ? { errorMessage: kind } : {}), timestamp: Date.now(),
    };
    output.push({ type: "error", reason, error: message });
  });
  return output;
}

interface SessionRecorderOptions {
  sessionDir: string;
  filename: string;
  step: "author" | "review";
  role: ResolvedRole;
  runId: number;
  profileSha256: string;
}

export interface SessionRecorder {
  recordAttempt: (meta: CallMeta) => void;
  unsubscribe: () => void;
}

// Persist one Agent's full transcript via pi's SessionManager without AgentSession/compaction,
// enforcing 0700/0600 permissions and redacting raw provider errorMessage to our ErrorKind enum.
export function attachSessionRecorder(agent: Agent, options: SessionRecorderOptions): SessionRecorder {
  const { sessionDir, filename, step, role, runId, profileSha256 } = options;
  mkdirSync(sessionDir, { recursive: true, mode: 0o700 });
  chmodSync(sessionDir, 0o700);
  const filePath = join(sessionDir, filename);
  try {
    closeSync(openSync(filePath, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL, 0o600));
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
  }
  chmodSync(filePath, 0o600);
  const sm = SessionManager.open(filePath, sessionDir);
  if (sm.getEntryCount() > 0) sm.resetLeaf();
  sm.appendModelChange(role.config.provider, role.config.model);
  sm.appendThinkingLevelChange(role.config.reasoning);
  sm.appendCustomEntry("run_meta", {
    run_id: runId, step, pi_version: VERSION,
    profile_sha256: profileSha256, cache_session_id: agent.sessionId ?? null,
  });

  let lastErrorKind: ErrorKind | null = null;
  // Summaries belong to compaction and branching, which this runner never uses.
  type Recorded = Parameters<SessionManager["appendMessage"]>[0];
  const sanitize = (message: AgentMessage): Recorded => {
    if (message.role !== "assistant" || message.errorMessage === undefined) return message as Recorded;
    const kind = ERROR_KINDS.has(message.errorMessage)
      ? message.errorMessage
      : (lastErrorKind ?? failure(message, role) ?? "provider_error");
    return { ...message, errorMessage: kind };
  };

  // The leading SystemMessage is seeded directly into agent.state.messages and never emits message_end.
  for (const message of agent.state.messages) {
    sm.appendMessage(sanitize(message));
  }
  const unsubscribe = agent.subscribe(event => {
    if (event.type === "message_end") sm.appendMessage(sanitize(event.message));
  });
  return {
    recordAttempt(meta: CallMeta) {
      lastErrorKind = meta.error_kind;
      sm.appendCustomEntry("model_attempt", { step, ...meta });
    },
    unsubscribe,
  };
}

export function sessionId(systemPrompt: string, tools: unknown[]) {
  return sha256(JSON.stringify({ system: systemPrompt, tools })).slice(0, 32);
}
