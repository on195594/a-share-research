import type { AgentTool, AgentToolResult, StreamFn } from "@earendil-works/pi-agent-core";
import type { JsonObject, SimpleStreamOptions, TranscriptContext } from "@earendil-works/pi-ai";
import type { McpClient } from "@earendil-works/pi-mcp";
import type * as Schema from "@earendil-works/pi-schema";
import { attachSessionRecorder, auditedStream, sessionId } from "./calls.ts";
import type { SessionRecorder } from "./calls.ts";
import { bindNotices } from "./notices.ts";
import wording from "./prompts/research.json" with { type: "json" };
import { RunnerError, safeInt, sha256 } from "./profile.ts";
import type { Profile } from "./profile.ts";
import type { Classifiers, Models, Pi, ResolvedClassifier, ResolvedRole } from "./runtime.ts";
import { Confinement, FILE_TOOLS, workspaceTools } from "./workspace.ts";
import type * as CodingAgent from "@earendil-works/pi-coding-agent";

const WRAP_UP_CALLS = 4;
const WRAP_UP_MS = 180_000;

// Task prompts and stage tools come from the worker. Turn notices use live runner state.
function runContextSchema(s: typeof Schema, runId: number, profileSha256: string) {
  const name = s.str({ minLength: 1 });
  return s.obj({
    stage_tools: s.obj({
      author: s.obj({ evidence: s.arr(name), submit: name }),
      review: s.obj({ evidence: s.arr(name), submit: name }),
    }),
    workspace: s.obj({ author: name, review: name, author_writable: s.arr(name) }),
    run_id: s.lit(runId), effective_model_call_limit: safeInt(s),
    remaining_ms: s.num(), profile_sha256: s.lit(profileSha256),
    system_prompt: s.str({ minLength: 1 }), prompt: s.str({ minLength: 1 }),
  }, { open: true });
}

type RunOutcome = { status: "complete" | "failed" | "budget_exhausted" };

/** The model runtime's classifier entry points; classifier calls route checks and do not spend the model budget. */
export type Classifier = Pick<CodingAgent.ModelRuntime, "classify">;
type ClassifyRequest = { context: { state: JsonObject; questions: JsonObject } };

// pi's strict conversion closes an object that declares no properties to {}, and Codex rejects the request outright.
export function researchSampling(schema: unknown): Pick<AgentTool, "constrainedSampling"> {
  return declaresEveryObject(schema) ? { constrainedSampling: { type: "json_schema", strict: "prefer" } } : {};
}

function declaresEveryObject(schema: unknown): boolean {
  if (Array.isArray(schema)) return schema.every(declaresEveryObject);
  if (typeof schema !== "object" || schema === null) return true;
  const node = schema as Record<string, unknown>;
  if (node.type === "object" && node.properties === undefined) return false;
  return Object.values(node).every(declaresEveryObject);
}

function terminalResult(payload: JsonObject): AgentToolResult {
  return {
    content: [{ type: "text", text: JSON.stringify(payload) }],
    structuredContent: payload, isError: false, details: null, terminate: true,
  };
}

export async function runResearch(client: McpClient, pi: Pi, models: Models, profile: Profile, stream: StreamFn,
                                  classifier: Classifier, runId: number, sessionDir: string,
                                  classifiers: Classifiers, shutdownSignal?: AbortSignal): Promise<RunOutcome> {
  const resource = await client.readResource("research://run/context");
  const contents = resource.contents[0];
  if (!contents || !("text" in contents)) throw new RunnerError(1, "Missing research context");
  const checked = pi.schema.compile(runContextSchema(pi.schema, runId, profile.sha256)).validate(JSON.parse(contents.text));
  if (!checked.ok) throw new RunnerError(2, "Research context or frozen profile mismatch");
  const start = checked.value;
  const notice = bindNotices(pi.schema, wording, {
    wrapUp: ["calls", "seconds", "submit"], author: ["submit"], review: ["submit"], closed: [],
  });
  const authorRole = models[profile.role_for.author];
  if (!authorRole) throw new RunnerError(2, `Role ${profile.role_for.author} was not resolved for stage author`);
  const reviewRole = models[profile.role_for.review];
  if (!reviewRole) throw new RunnerError(2, `Role ${profile.role_for.review} was not resolved for stage review`);
  const limits = profile.limits;
  const remainingMs = Math.max(0, Math.min(start.remaining_ms, limits.run_seconds * 1000));
  const deadline = performance.now() + remainingMs;
  const budgetCtrl = new AbortController();
  const deadlineCtrl = new AbortController();
  let deadlineTimer: ReturnType<typeof setTimeout> | undefined;
  if (remainingMs <= 0) {
    deadlineCtrl.abort();
  } else {
    deadlineTimer = setTimeout(() => deadlineCtrl.abort(), remainingMs);
    deadlineTimer.unref();
  }
  const runAbort = AbortSignal.any([
    deadlineCtrl.signal, budgetCtrl.signal, ...(shutdownSignal ? [shutdownSignal] : []),
  ]);
  let activeAgent: InstanceType<Pi["core"]["Agent"]> | null = null;
  const forwardAbort = () => activeAgent?.abort();
  runAbort.addEventListener("abort", forwardAbort);

  let callsLeft = Math.min(start.effective_model_call_limit, limits.model_calls);
  let canReturnDraft = false;
  let remindedWrapUp = false;

  function budgetOut(): boolean {
    if (deadline - performance.now() <= 0) deadlineCtrl.abort();
    if (callsLeft <= 0 && !deadlineCtrl.signal.aborted) budgetCtrl.abort();
    return runAbort.aborted || callsLeft <= 0;
  }

  function handleToolError(error: unknown, fail: (err: unknown) => void, seal: () => void): AgentToolResult {
    if (shutdownSignal?.aborted) fail(new RunnerError(143, "SIGTERM"));
    else if (error instanceof RunnerError) fail(error);
    else if (deadlineCtrl.signal.aborted || budgetCtrl.signal.aborted) seal();
    else fail(error);
    return { content: [], details: null, terminate: true };
  }

  try {
    const byName = new Map((await client.listTools()).map(tool => [tool.name, tool]));
    const { author, review } = start.stage_tools;
    function makeTool(name: string, label: string,
                      execute: (args: Record<string, unknown>, signal?: AbortSignal) => Promise<AgentToolResult>): AgentTool {
      const declared = byName.get(name);
      if (!declared) throw new RunnerError(1, `Missing ${label} tool ${name}`);
      return {
        name: declared.name, label: declared.name, description: declared.description ?? "",
        parameters: declared.inputSchema, ...researchSampling(declared.inputSchema),
        execute: (_id, args, signal) => execute(args as Record<string, unknown>, signal),
      };
    }

    async function callWorker(name: string, args: Record<string, unknown>, signal?: AbortSignal) {
      const reply = await client.callTool(name, args, { signal });
      const data = reply.structuredContent as JsonObject | undefined;
      const result: AgentToolResult = {
        content: pi.mcp.toLlmContent(reply), structuredContent: data, isError: reply.isError, details: null,
      };
      return { reply, data, result };
    }

    async function classify(resolved: ResolvedClassifier, request: ClassifyRequest, signal?: AbortSignal): Promise<JsonObject> {
      const started = performance.now();
      const requested = { provider: resolved.config.provider, model: resolved.config.model };
      const baseIdentity = {
        request_started_at: new Date().toISOString(),
        questions_sha256: sha256(JSON.stringify(request.context.questions)),
        provider: requested.provider,
        model: requested.model,
        requested,
        pi_version: pi.version,
        node_version: process.version,
        model_source: resolved.model_source,
        extension: resolved.extension,
      };
      try {
        const timeout = AbortSignal.timeout(limits.model_call_seconds * 1000);
        const result = await classifier.classify(resolved.model, request.context as never, {
          signal: AbortSignal.any([runAbort, timeout, ...(signal ? [signal] : [])]),
        });
        const actual = result.provider && result.model ? { provider: result.provider, model: result.model } : null;
        const identity = { ...baseIdentity, ...actual, actual };
        const modelMatches = actual?.provider === requested.provider && actual.model === requested.model;
        const ok = result.stopReason === "stop" && modelMatches;
        const stopReason = modelMatches ? result.stopReason : "error";
        return {
          answers: ok ? result.answers as unknown as JsonObject : null,
          stop_reason: stopReason,
          error: ok ? null : (!modelMatches ? "unexpected classifier model" : "classifier did not finish"),
          usage: (result.usage ?? null) as JsonObject | null,
          seconds: (performance.now() - started) / 1000,
          identity,
        };
      } catch {
        return {
          answers: null,
          stop_reason: "error",
          error: "classifier request failed",
          usage: null,
          seconds: (performance.now() - started) / 1000,
          identity: { ...baseIdentity, actual: null },
        };
      }
    }

    // A worker receipt may ask for classifier answers before it decides; the runner only does the I/O.
    async function callAndSettle(name: string, args: Record<string, unknown>, signal?: AbortSignal) {
      let current = await callWorker(name, args, signal);
      while (!current.reply.isError && current.data?.status === "classify") {
        const purpose = current.data.purpose;
        if (purpose !== "support" && purpose !== "issues") throw new RunnerError(1, "Invalid worker control receipt");
        const resolved = classifiers[purpose];
        const requests = current.data.requests as unknown as ClassifyRequest[];
        if (!Array.isArray(requests) || !requests.length || requests.some(r => typeof r?.context !== "object" || r.context === null)) {
          throw new RunnerError(1, "Invalid worker control receipt");
        }
        const results = await Promise.all(requests.map(request => classify(resolved, request, signal)));
        current = await callWorker("classify_result", { results }, signal);
        if (current.reply.isError) throw new RunnerError(1, "classify_result failed");
      }
      return current;
    }

    function streamCall(step: "author" | "review", role: ResolvedRole,
                        agent: InstanceType<Pi["core"]["Agent"]>,
                        recorder: SessionRecorder,
                        context: TranscriptContext, options: SimpleStreamOptions = {},
                        fail: (error: unknown) => void) {
      if (shutdownSignal?.aborted) {
        const err = new RunnerError(143, "SIGTERM");
        fail(err);
        throw err;
      }
      const leftMs = deadline - performance.now();
      if (budgetOut()) {
        const err = new RunnerError(4, "budget_exhausted");
        fail(err);
        throw err;
      }
      callsLeft--;
      const timeoutMs = Math.max(1, Math.min(limits.model_call_seconds * 1000, leftMs));
      const signal = options.signal ? AbortSignal.any([options.signal, runAbort]) : runAbort;
      return auditedStream({
        pi, stream, role, context, options: { ...options, signal }, timeoutMs, abort: () => agent.abort(),
      }, async meta => {
        recorder.recordAttempt(meta);
        const receipt = await client.callTool("record_call", {
          step, ...meta, identity: { ...meta.identity, system_sha256: sha256(agent.state.systemPrompt) },
        });
        if (receipt.isError) throw new RunnerError(1, "record_call failed");
      }, fail, {
        available: () => runAbort.aborted ? 0 : Math.max(0, callsLeft),
        consume: () => { callsLeft--; },
      }, async kind => { await client.request("research/model_error", { kind }); });
    }

    type Stage = "author" | "review";
    type Session = { prompt: (text: string) => Promise<AgentToolResult>; recorder: SessionRecorder };
    let reviewer: Session | undefined;

    // Both roles use the same batch barrier. Each keeps a separate transcript across revisions.
    function session(step: Stage, role: ResolvedRole, systemPrompt: string): Session {
      const writing = step === "author";
      const { evidence, submit } = writing ? author : review;
      const files = new Confinement(start.workspace[step], writing ? start.workspace.author_writable : []);
      let tried = false;
      let sealed: AgentToolResult | undefined;
      let fatal: RunnerError | undefined;
      const fail = (error: unknown) => {
        if (!(error instanceof RunnerError) && !shutdownSignal?.aborted) console.error(error);
        fatal = error instanceof RunnerError ? error : new RunnerError(1, "Research MCP or agent failed");
        agent.abort();
      };
      const tools = [...workspaceTools(pi, files, {
        write: writing,
        recordRead: writing ? async (source, page) => {
          const { reply } = await callWorker("record_read", { source, page });
          if (reply.isError) fail(new RunnerError(1, "record_read failed"));
        } : undefined,
      }), ...[...evidence, submit].map(name => makeTool(name, step, async (args, signal) => {
        try {
          if (name !== submit) return (await callWorker(name, args, signal)).result;
          const { reply, data, result } = await callAndSettle(name, args, signal);
          if (reply.isError) return result;
          let decision = result;
          if (writing && data?.status === "review") {
            if (typeof data.system_prompt !== "string" || !data.system_prompt
                || typeof data.prompt !== "string" || !data.prompt) {
              throw new RunnerError(1, "Invalid worker control receipt");
            }
            canReturnDraft = false;
            reviewer ??= session("review", reviewRole, data.system_prompt);
            decision = await reviewer.prompt(data.prompt);
          } else if (!data || (data.status !== "failed" && data.status !== "rejected"
                     && (writing || data.status !== "complete"))) {
            throw new RunnerError(1, "Invalid worker control receipt");
          }
          canReturnDraft = true;
          if (writing && decision.structuredContent?.status === "rejected") {
            if (!budgetOut()) return decision;
            decision = terminalResult({ status: "budget_exhausted", problems: decision.structuredContent.problems ?? [] });
          }
          sealed = { ...decision, terminate: true };
          return sealed;
        } catch (error) {
          return handleToolError(error, fail, () => {
            if (canReturnDraft) sealed = terminalResult({ status: "budget_exhausted" });
            else fail(new RunnerError(4, "budget_exhausted"));
          });
        }
      }))];

      const agent = new pi.core.Agent({
        initialState: { systemPrompt, model: role.model, thinkingLevel: role.config.reasoning, tools },
        sessionId: sessionId(systemPrompt, tools.map(pi.ai.toToolDeclaration)),
        toolExecution: "sequential",
        async beforeToolCall({ toolCall }) {
          if (sealed || fatal || tried) {
            return { block: true, reason: notice("closed"), terminate: !!sealed || !!fatal };
          }
          if (FILE_TOOLS.has(toolCall.name)) {
            const refused = files.check(toolCall.name, toolCall.arguments as Record<string, unknown>);
            if (refused) return { block: true, reason: refused };
          }
          if (toolCall.name === submit) tried = true;
          return undefined;
        },
        prepareNextTurnWithContext() {
          const leftMs = Math.max(0, deadline - performance.now());
          if (!writing || remindedWrapUp || runAbort.aborted || callsLeft <= 0 || (callsLeft > WRAP_UP_CALLS && leftMs > WRAP_UP_MS)) {
            return undefined;
          }
          // Appended messages stay in the transcript, so the reminder is sent once.
          remindedWrapUp = true;
          return {
            messages: [{
              role: "user",
              content: notice("wrapUp", { calls: callsLeft, seconds: Math.ceil(leftMs / 1000), submit: author.submit }),
              timestamp: Date.now(),
            }],
          };
        },
        finishTurn({ toolResults, message }) {
          tried = false;
          if (sealed || fatal || message.stopReason === "error" || message.stopReason === "aborted") return { action: "end" };
          if (!writing) canReturnDraft = true;
          if (budgetOut()) return { action: "end" };
          if (!toolResults.length) {
            agent.steer({ role: "user", content: notice(step, { submit }), timestamp: Date.now() });
          }
          return { action: "continue" };
        },
        streamFn(_model, context, options) {
          return streamCall(step, role, agent, recorder, context, options, fail);
        },
      });
      const recorder = attachSessionRecorder(pi, agent, {
        sessionDir, filename: `run-${runId}-${step}.jsonl`, step, role, runId, profileSha256: profile.sha256,
      });
      async function prompt(text: string): Promise<AgentToolResult> {
        if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
        if (budgetOut()) throw new RunnerError(4, "budget_exhausted");
        sealed = undefined;
        tried = false;
        const previous = activeAgent;
        activeAgent = agent;
        try {
          await agent.prompt(text);
        } finally {
          activeAgent = previous;
        }
        if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
        if (fatal) throw fatal;
        if (sealed) return sealed;
        if (canReturnDraft) return terminalResult({ status: budgetOut() ? "budget_exhausted" : "failed" });
        if (budgetOut()) throw new RunnerError(4, "budget_exhausted");
        throw new RunnerError(3, "pi_runtime");
      }
      return { prompt, recorder };
    }

    const writer = session("author", authorRole, start.system_prompt);
    try {
      const result = await writer.prompt(start.prompt);
      return { status: result.structuredContent!.status as RunOutcome["status"] };
    } finally {
      writer.recorder.unsubscribe();
      reviewer?.recorder.unsubscribe();
    }
  } finally {
    runAbort.removeEventListener("abort", forwardAbort);
    clearTimeout(deadlineTimer);
  }
}
