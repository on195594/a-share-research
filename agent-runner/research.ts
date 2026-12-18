import type { AgentTool, AgentToolResult, StreamFn } from "@earendil-works/pi-agent-core";
import type { JsonObject, SimpleStreamOptions, TranscriptContext } from "@earendil-works/pi-ai";
import type { McpClient } from "@earendil-works/pi-mcp";
import type * as Schema from "@earendil-works/pi-schema";
import { attachSessionRecorder, auditedStream, sessionId } from "./calls.ts";
import type { SessionRecorder } from "./calls.ts";
import { RunnerError, safeInt } from "./profile.ts";
import type { Profile } from "./profile.ts";
import type { Models, Pi, ResolvedRole } from "./runtime.ts";
import { Confinement, FILE_TOOLS, workspaceTools } from "./workspace.ts";
import type * as CodingAgent from "@earendil-works/pi-coding-agent";

const WRAP_UP_CALLS = 4;
const WRAP_UP_MS = 180_000;

// The worker owns all prompt wording; the runner only forwards it to the role chosen by the profile.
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

type ReviewOutcome =
  | { status: "complete"; result: AgentToolResult }
  | { status: "rejected"; problems: unknown; result: AgentToolResult }
  | { status: "budget_exhausted" | "failed" };

export type RunOutcome = { status: "complete" | "failed" | "budget_exhausted" };

/** The model runtime's classifier entry points; classifier calls route checks and do not spend the model budget. */
export type Classifier = Pick<CodingAgent.ModelRuntime, "getModelOfType" | "classify">;
type ClassifyRequest = { model: { provider: string; model: string }; context: { state: JsonObject; questions: JsonObject } };

// pi's strict conversion closes an object that declares no properties to {}, and Codex rejects the request outright.
// Other schemas prefer strict sampling; the submission tools' oneOf unions fall back to plain calls that the host checks.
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
                                  shutdownSignal?: AbortSignal): Promise<RunOutcome> {
  const resource = await client.readResource("research://run/context");
  const contents = resource.contents[0];
  if (!contents || !("text" in contents)) throw new RunnerError(1, "Missing research context");
  const checked = pi.schema.compile(runContextSchema(pi.schema, runId, profile.sha256)).validate(JSON.parse(contents.text));
  if (!checked.ok) throw new RunnerError(2, "Research context or frozen profile mismatch");
  const start = checked.value;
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
    const evidenceSet = new Set(author.evidence);
    const authorFiles = new Confinement(start.workspace.author, start.workspace.author_writable);
    const reviewFiles = new Confinement(start.workspace.review);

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

    async function classify(request: ClassifyRequest, signal?: AbortSignal): Promise<JsonObject> {
      const started = performance.now();
      const identity = { provider: request.model.provider, model: request.model.model };
      const failed = (error: string) => ({
        answers: null, stop_reason: "error", error, usage: null, seconds: (performance.now() - started) / 1000, identity,
      });
      const model = classifier.getModelOfType("classifier", request.model.provider, request.model.model);
      if (!model) return failed("classifier model not in catalog");
      try {
        const timeout = AbortSignal.timeout(limits.model_call_seconds * 1000);
        const result = await classifier.classify(model, request.context as never, {
          signal: AbortSignal.any([runAbort, timeout, ...(signal ? [signal] : [])]),
        });
        return {
          answers: result.stopReason === "stop" ? result.answers as unknown as JsonObject : null,
          stop_reason: result.stopReason, error: result.stopReason === "stop" ? null : "classifier did not finish",
          usage: (result.usage ?? null) as JsonObject | null, seconds: (performance.now() - started) / 1000, identity,
        };
      } catch {
        return failed("classifier request failed");
      }
    }

    // A worker receipt may ask for classifier answers before it decides; the runner only does the I/O.
    async function callAndSettle(name: string, args: Record<string, unknown>, signal?: AbortSignal) {
      let current = await callWorker(name, args, signal);
      while (!current.reply.isError && current.data?.status === "classify") {
        const requests = current.data.requests as unknown as ClassifyRequest[];
        if (!Array.isArray(requests) || !requests.length) throw new RunnerError(1, "Invalid worker control receipt");
        const results = await Promise.all(requests.map(request => classify(request, signal)));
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
        const receipt = await client.callTool("record_call", { step, ...meta });
        if (receipt.isError) throw new RunnerError(1, "record_call failed");
      }, fail, {
        available: () => runAbort.aborted ? 0 : Math.max(0, callsLeft),
        consume: () => { callsLeft--; },
      }, async kind => { await client.request("research/model_error", { kind }); });
    }

    // One reviewer Agent per run, exposing only review_decide and sharing the run's budget and AbortSignal.
    // Later rounds append to its transcript: the reviewer keeps its own findings and the material prefix stays cached.
    let reviewAgent: InstanceType<Pi["core"]["Agent"]> | undefined;
    let reviewRecorder: SessionRecorder | undefined;
    let reviewSealed = false;
    let reviewTried = false;
    let reviewOutcome: ReviewOutcome | undefined;
    let reviewFatal: RunnerError | undefined;

    const failReview = (error: unknown) => {
      if (!(error instanceof RunnerError) && !shutdownSignal?.aborted) console.error(error);
      reviewFatal = error instanceof RunnerError ? error : new RunnerError(1, "Research MCP or agent failed");
      reviewSealed = true;
      reviewAgent?.abort();
    };

    function reviewer(systemPrompt: string): InstanceType<Pi["core"]["Agent"]> {
      if (reviewAgent) return reviewAgent;
      const reviewEvidence = review.evidence.map(name => makeTool(name, "review", async (args, signal) => {
        try {
          return (await callWorker(name, args, signal)).result;
        } catch (error) {
          return handleToolError(error, failReview, () => { reviewSealed = true; });
        }
      }));
      const reviewTools = [...workspaceTools(pi, reviewFiles, { write: false }), ...reviewEvidence,
        makeTool(review.submit, "review", async (args, signal) => {
        try {
          const { reply, data, result } = await callAndSettle(review.submit, args, signal);
          // ReviewFormatError or schema error stays in the reviewer session for self-correction.
          if (reply.isError) return result;
          if (!data || (data.status !== "complete" && data.status !== "rejected" && data.status !== "failed")) {
            throw new RunnerError(1, "Invalid worker control receipt");
          }
          reviewSealed = true;
          reviewOutcome = data.status === "complete" ? { status: "complete", result }
            : data.status === "failed" ? { status: "failed" }
            : { status: "rejected", problems: data.problems ?? [], result };
          return { ...result, terminate: true };
        } catch (error) {
          return handleToolError(error, failReview, () => { reviewSealed = true; });
        }
      })];
      const agent = new pi.core.Agent({
        initialState: {
          systemPrompt, model: reviewRole.model, thinkingLevel: reviewRole.config.reasoning, tools: reviewTools,
        },
        sessionId: sessionId(systemPrompt, reviewTools.map(pi.ai.toToolDeclaration)),
        toolExecution: "sequential",
        async beforeToolCall({ toolCall }) {
          if (reviewSealed || reviewTried) {
            return { block: true, reason: "该次复核决议已处理，本批后续调用已关闭。", terminate: reviewSealed };
          }
          if (FILE_TOOLS.has(toolCall.name)) {
            const refused = reviewFiles.check(toolCall.name, toolCall.arguments as Record<string, unknown>);
            if (refused) return { block: true, reason: refused };
          }
          if (toolCall.name === review.submit) reviewTried = true;
          return undefined;
        },
        finishTurn({ toolResults, message }) {
          reviewTried = false;
          if (reviewSealed || message.stopReason === "error" || message.stopReason === "aborted") {
            return { action: "end" };
          }
          // An audited review turn with no valid decision lets the worker classify review_format.
          canReturnDraft = true;
          if (budgetOut()) return { action: "end" };
          if (toolResults.length) return { action: "continue" };
          agent.steer({
            role: "user", content: `请用 ${review.submit} 提交本轮复核。`, timestamp: Date.now(),
          });
          return { action: "continue" };
        },
        streamFn(_model, context, options) {
          return streamCall("review", reviewRole, agent, reviewRecorder!, context, options, failReview);
        },
      });
      reviewRecorder = attachSessionRecorder(pi, agent, {
        sessionDir, filename: `run-${runId}-review.jsonl`,
        step: "review", role: reviewRole, runId, profileSha256: profile.sha256,
      });
      reviewAgent = agent;
      return agent;
    }

    async function runReview(systemPrompt: string, prompt: string): Promise<ReviewOutcome> {
      if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
      if (budgetOut()) throw new RunnerError(4, "budget_exhausted");
      reviewSealed = false;
      reviewTried = false;
      reviewOutcome = undefined;
      reviewFatal = undefined;
      const agent = reviewer(systemPrompt);

      const previousAgent = activeAgent;
      activeAgent = agent;
      try {
        await agent.prompt(prompt);
      } finally {
        activeAgent = previousAgent;
      }
      if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
      if (reviewFatal) throw reviewFatal;
      if (reviewOutcome) return reviewOutcome;
      if (canReturnDraft) return { status: runAbort.aborted || callsLeft <= 0 ? "budget_exhausted" : "failed" };
      const last = agent.state.messages.findLast(m => m.role === "assistant");
      if (!last || last.stopReason === "error" || last.stopReason === "aborted") throw new RunnerError(3, "pi_runtime");
      throw new RunnerError(1, "Missing review decision");
    }

    let sealed = false;
    let triedSubmission = false;
    let outcome: RunOutcome | undefined;
    let fatal: RunnerError | undefined;

    const failAuthor = (error: unknown) => {
      if (!(error instanceof RunnerError) && !shutdownSignal?.aborted) console.error(error);
      fatal = error instanceof RunnerError ? error : new RunnerError(1, "Research MCP or agent failed");
      sealed = true;
      authorAgent.abort();
    };

    const authorTools = [...workspaceTools(pi, authorFiles, { write: true }), ...[...author.evidence, author.submit].map(name =>
      makeTool(name, "author", async (args, signal) => {
        try {
          const { reply, data, result } = await callAndSettle(name, args, signal);
          if (evidenceSet.has(name) || reply.isError) return result;
          if (!data) throw new RunnerError(1, "Missing worker control receipt");
          if (data.status === "failed") {
            canReturnDraft = true;
            sealed = true;
            outcome = { status: "failed" };
            return { ...result, terminate: true };
          }
          if (data.status === "rejected") {
            canReturnDraft = true;
            if (budgetOut()) {
              sealed = true;
              outcome = { status: "budget_exhausted" };
              return terminalResult({ status: "budget_exhausted", problems: data.problems ?? [] });
            }
            return result;
          }
          if (data.status !== "review" || typeof data.system_prompt !== "string" || !data.system_prompt
              || typeof data.prompt !== "string" || !data.prompt) {
            throw new RunnerError(1, "Invalid worker control receipt");
          }
          // Draft passed the hard gate and requires independent review before it can be returned.
          canReturnDraft = false;
          const rev = await runReview(data.system_prompt, data.prompt);
          if (rev.status === "complete") {
            sealed = true;
            outcome = { status: "complete" };
            return { ...rev.result, terminate: true };
          }
          if (rev.status === "budget_exhausted" || rev.status === "failed") {
            sealed = true;
            outcome = { status: rev.status };
            return terminalResult(outcome);
          }
          canReturnDraft = true;
          if (budgetOut()) {
            sealed = true;
            outcome = { status: "budget_exhausted" };
            return terminalResult({ status: "budget_exhausted", problems: rev.problems });
          }
          return rev.result;
        } catch (error) {
          return handleToolError(error, failAuthor, () => { sealed = true; });
        }
      }))];

    let authorRecorder!: SessionRecorder;
    const authorAgent = new pi.core.Agent({
      initialState: {
        systemPrompt: start.system_prompt, model: authorRole.model, thinkingLevel: authorRole.config.reasoning,
        tools: authorTools,
      },
      sessionId: sessionId(start.system_prompt, authorTools.map(pi.ai.toToolDeclaration)),
      toolExecution: "sequential",
      async beforeToolCall({ toolCall }) {
        if (sealed || triedSubmission) {
          return { block: true, reason: "该次提交已处理，本批后续调用已关闭。", terminate: sealed };
        }
        if (FILE_TOOLS.has(toolCall.name)) {
          const refused = authorFiles.check(toolCall.name, toolCall.arguments as Record<string, unknown>);
          if (refused) return { block: true, reason: refused };
        }
        if (toolCall.name === author.submit) triedSubmission = true;
        return undefined;
      },
      prepareNextTurnWithContext() {
        const leftMs = Math.max(0, deadline - performance.now());
        if (remindedWrapUp || runAbort.aborted || callsLeft <= 0 || (callsLeft > WRAP_UP_CALLS && leftMs > WRAP_UP_MS)) {
          return undefined;
        }
        // Appended messages stay in the transcript, so the reminder is sent once.
        remindedWrapUp = true;
        return {
          messages: [{
            role: "user",
            content: `预算提醒：剩余模型调用 ${callsLeft} 次、剩余时长约 ${Math.ceil(leftMs / 1000)} 秒，请尽快收口并用 ${author.submit} 提交 report.md 与 decision.json。`,
            timestamp: Date.now(),
          }],
        };
      },
      finishTurn({ toolResults, message }) {
        triedSubmission = false;
        if (sealed || message.stopReason === "error" || message.stopReason === "aborted") return { action: "end" };
        if (budgetOut()) return { action: "end" };
        if (!toolResults.length) {
          authorAgent.steer({ role: "user", content: `请用 ${author.submit} 提交本轮结果。`, timestamp: Date.now() });
        }
        return { action: "continue" };
      },
      streamFn(_model, context, options) {
        return streamCall("author", authorRole, authorAgent, authorRecorder, context, options, failAuthor);
      },
    });
    authorRecorder = attachSessionRecorder(pi, authorAgent, {
      sessionDir, filename: `run-${runId}-author.jsonl`,
      step: "author", role: authorRole, runId, profileSha256: profile.sha256,
    });

    activeAgent = authorAgent;
    try {
      if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
      await authorAgent.prompt(start.prompt);
    } finally {
      authorRecorder.unsubscribe();
      reviewRecorder?.unsubscribe();
    }
    if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
    if (fatal) throw fatal;
    if (outcome) return outcome;
    if (runAbort.aborted || callsLeft <= 0) {
      if (canReturnDraft) return { status: "budget_exhausted" };
      throw new RunnerError(4, "budget_exhausted");
    }
    const last = authorAgent.state.messages.findLast(m => m.role === "assistant");
    if (!last || last.stopReason === "error" || last.stopReason === "aborted") throw new RunnerError(3, "pi_runtime");
    if (canReturnDraft) return { status: "failed" };
    throw new RunnerError(1, "Missing submitted draft");
  } finally {
    runAbort.removeEventListener("abort", forwardAbort);
    clearTimeout(deadlineTimer);
  }
}
