import type { AgentTool, AgentToolResult, StreamFn } from "@earendil-works/pi-agent-core";
import type { JsonObject } from "@earendil-works/pi-ai";
import type { McpClient } from "@earendil-works/pi-mcp";
import type * as Schema from "@earendil-works/pi-schema";
import { auditedStream, sessionId } from "./calls.ts";
import { RunnerError, safeInt } from "./profile.ts";
import type { Profile, Stage } from "./profile.ts";
import type { Models, Pi } from "./runtime.ts";

// The worker owns all prompt wording; the runner only forwards it to the role chosen by the profile.
function runContextSchema(s: typeof Schema, runId: number, profileSha256: string) {
  const name = s.str({ minLength: 1 });
  const stage = s.obj({ evidence: s.arr(name), submit: name, fallback_submit: s.opt(name) });
  return s.obj({
    stage_tools: s.obj({ explore: stage, compose: stage, review: stage, repair: stage }),
    compute_tools: s.arr(name),
    run_id: s.lit(runId), mode: s.oneOf(["run", "replay"]), effective_model_call_limit: safeInt(s),
    remaining_ms: s.num(), profile_sha256: s.lit(profileSha256),
    system_prompt: s.str({ minLength: 1 }), prompt: s.str({ minLength: 1 }), output_schema: s.str(),
  }, { open: true });
}

type Decision = { status: "review" | "repair"; system_prompt: string; prompt: string; continuation_prompt?: string }
  | { status: "complete" | "failed" };

function decision(data: JsonObject): Decision {
  const { status, system_prompt, prompt, continuation_prompt } = data;
  if (status === "complete" || status === "failed") return { status };
  if ((status === "review" || status === "repair") && typeof system_prompt === "string" && system_prompt
      && typeof prompt === "string" && prompt) {
    return typeof continuation_prompt === "string" && continuation_prompt
      ? { status, system_prompt, prompt, continuation_prompt }
      : { status, system_prompt, prompt };
  }
  throw new RunnerError(1, "Invalid worker control receipt");
}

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

type Submission = Decision & { result?: AgentToolResult };
type Receipt = JsonObject & { charged?: boolean; evidence_delta?: 0 | 1 };

export async function runResearch(client: McpClient, pi: Pi, models: Models, profile: Profile, stream: StreamFn,
                                  runId: number, shutdownSignal?: AbortSignal) {
  const resource = await client.readResource("research://run/context");
  const contents = resource.contents[0];
  if (!contents || !("text" in contents)) throw new RunnerError(1, "Missing research context");
  const checked = pi.schema.compile(runContextSchema(pi.schema, runId, profile.sha256)).validate(JSON.parse(contents.text));
  if (!checked.ok) {
    throw new RunnerError(2, "Research context or frozen profile mismatch");
  }
  const start = checked.value;
  const computeTools = new Set(start.compute_tools);
  const limits = profile.limits;
  const deadline = performance.now() + Math.min(start.remaining_ms, limits.run_seconds * 1000);
  const catalog = await client.listTools();
  const acquisitionEnd = performance.now() + limits.acquisition_seconds * 1000;
  let callsLeft = Math.min(start.effective_model_call_limit, limits.model_calls);
  let rounds = 0, stale = 0, charged = 0, fetches = 0;
  // review_rounds bounds independent reviews; a draft sent back by the mechanical check is not reviewed.
  let reviews = 0;
  let canReturnDraft = false;

  function acquisitionStop(step: Stage, fetch: boolean) {
    const toolLimit = limits.explore_tool_calls + (step === "repair" ? limits.repair_extra_tool_calls : 0);
    if (performance.now() >= acquisitionEnd) return "time_limit";
    if (charged >= toolLimit) return "tool_limit";
    if (stale >= limits.no_progress_rounds) return "no_new_evidence";
    if (rounds >= limits.acquisition_rounds) return "round_limit";
    if (fetch && fetches >= limits.fetch_calls) return "fetch_limit";
  }

  async function ask(step: keyof typeof start.stage_tools, systemPrompt: string, prompt: string): Promise<Submission> {
    if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
    const roleName = profile.role_for[step];
    const resolvedRole = models[roleName];
    if (!resolvedRole) throw new RunnerError(2, `Role ${roleName} was not resolved for stage ${step}`);
    const role = resolvedRole;
    const canWarmRepair = step !== "review" && profile.role_for.repair === roleName;
    function begin(stage: keyof typeof start.stage_tools) {
      const { evidence, submit, fallback_submit } = start.stage_tools[stage];
      return {
        stage, evidence, control: submit, fallback: stage === "repair" ? fallback_submit : undefined,
        reportedStops: new Set<string>(), rewritesLeft: limits.full_rewrites_per_invalid_patch,
        triedSubmission: false, truncationRecovered: false, sealed: false,
      };
    }
    let turn = begin(step);
    let outcome: Submission | undefined;
    let rejectedReviews = 0;
    let fatal: RunnerError | undefined;

    async function recordStop(reason: string) {
      if (turn.reportedStops.has(reason)) return;
      await client.request("research/acquisition_stop", { reason });
      turn.reportedStops.add(reason);
    }

    function fail(error: unknown) {
      if (!(error instanceof RunnerError) && !shutdownSignal?.aborted) console.error(error);
      fatal = error instanceof RunnerError ? error : new RunnerError(1, "Research MCP or agent failed");
      turn.sealed = true;
      agent.abort();
    }

    // Admission (sealed batches, one submission per batch, acquisition limits) runs in beforeToolCall.
    async function execute(name: string, args: Record<string, unknown>, signal?: AbortSignal): Promise<AgentToolResult> {
      try {
        const reply = await client.callTool(name, args, { signal });
        const data = reply.structuredContent as Receipt | undefined;
        const result: AgentToolResult = {
          content: pi.mcp.toLlmContent(reply), structuredContent: data, isError: reply.isError,
          details: null,
        };
        if (turn.evidence.includes(name)) {
          if (!data) throw new RunnerError(1, "Missing evidence receipt");
          result.details = { charged: data.charged, evidence_delta: data.evidence_delta };
          if (data.charged) {
            charged++;
            if (!computeTools.has(name)) fetches++;
          }
          return result;
        }
        if (reply.isError) return result;
        // No more calls in this batch may mutate the draft or its material, including during nested review.
        turn.sealed = true;
        if (!data) throw new RunnerError(1, "Missing worker control receipt");
        outcome = { ...decision(data), result };
        canReturnDraft = outcome.status !== "review";
        if (outcome.status === "review") {
          if (turn.stage === "review") throw new RunnerError(1, "Unexpected nested review receipt");
          if (callsLeft <= 0 || performance.now() >= deadline) throw new RunnerError(4, "No budget for required review");
          reviews++;
          outcome = await ask("review", outcome.system_prompt, outcome.prompt);
        }
        if (turn.stage !== "review" && outcome.status === "repair") {
          const compact = { status: "repair" };
          return { content: [{ type: "text", text: JSON.stringify(compact) }], structuredContent: compact,
                   isError: false, details: null, terminate: true };
        }
        return { ...(outcome.result ?? result), terminate: true };
      } catch (error) {
        // Agent normally turns exceptions in tools into correctable results. Transport/audit failures are fatal.
        fail(error);
        return { content: [], details: null, terminate: true };
      }
    }

    const repairStage = start.stage_tools.repair;
    const repairTools = canWarmRepair ? new Set([repairStage.submit,
      ...(repairStage.fallback_submit ? [repairStage.fallback_submit] : []), ...repairStage.evidence]) : new Set<string>();
    const availableEvidence = () => catalog.some(tool => turn.evidence.includes(tool.name));
    const available: AgentTool[] = catalog.filter(tool => tool.name === turn.control || tool.name === turn.fallback
      || turn.evidence.includes(tool.name) || repairTools.has(tool.name)).map(tool => ({
      name: tool.name, label: tool.name, description: tool.description ?? "", parameters: tool.inputSchema,
      ...researchSampling(tool.inputSchema),
      execute: (_id, args, signal) => execute(tool.name, args as Record<string, unknown>, signal),
    }));
    function loadout() {
      return available.filter(tool => tool.name === turn.control || (turn.evidence.includes(tool.name)
        && callsLeft > limits.draft_call_reserve && !acquisitionStop(turn.stage, !computeTools.has(tool.name))));
    }

    const initialTools = loadout();
    const agent = new pi.core.Agent({
      initialState: { systemPrompt, model: role.model, thinkingLevel: role.config.reasoning, tools: initialTools },
      sessionId: sessionId(systemPrompt, initialTools.map(pi.ai.toToolDeclaration)),
      toolExecution: "sequential",
      async beforeToolCall({ toolCall }) {
        const isEvidence = turn.evidence.includes(toolCall.name);
        if (turn.sealed || (!isEvidence && turn.triedSubmission)) {
          return { block: true, reason: "该次提交已处理，本批后续调用已关闭。", terminate: turn.sealed };
        }
        if (!isEvidence) {
          turn.triedSubmission = true;
          return undefined;
        }
        const reason = acquisitionStop(turn.stage, !computeTools.has(toolCall.name));
        if (!reason) return undefined;
        try {
          await recordStop(reason);
        } catch (error) {
          fail(error);
          return { block: true, reason: "", terminate: true };
        }
        return { block: true, reason: "本项取证已到上限，请用已有资料完成提交。" };
      },
      async prepareRequest() {
        if (!availableEvidence()) return;
        const reason = acquisitionStop(turn.stage, true) ?? (callsLeft <= limits.draft_call_reserve ? "model_limit" : null);
        if (!reason) return;
        try {
          await recordStop(reason);
        } catch (error) {
          fail(error);
          throw fatal;
        }
      },
      // Runs before the loop declares tool changes, so the model sees exactly the tools the worker will execute.
      prepareNextTurnWithContext: ({ context }) => ({ context: { ...context, tools: loadout() } }),
      finishTurn({ toolResults, message }) {
        // Only calls that reached the evidence executor have a delta (including cached failures).
        const evidenceResults = toolResults.filter(r => (r.details as Receipt | undefined)?.evidence_delta !== undefined);
        if (evidenceResults.length) {
          rounds++;
          stale = evidenceResults.some(r => (r.details as Receipt | undefined)?.evidence_delta === 1) ? 0 : stale + 1;
        }
        if (turn.sealed || message.stopReason === "error" || message.stopReason === "aborted") return { action: "end" };
        turn.triedSubmission = false;
        if (turn.control === turn.fallback && message.stopReason !== "length"
            && toolResults.some(r => r.toolName === turn.fallback)) turn.rewritesLeft--;
        let correction: string | undefined;
        if (turn.stage === "review") {
          // The worker can classify an audited review with no valid decision as review_format.
          canReturnDraft = true;
          if (++rejectedReviews > limits.review_format_corrections) return { action: "end" };
          correction = `请用 ${turn.control} 提交完整、有效的本轮决议。`;
        } else if (turn.fallback && turn.control !== turn.fallback && message.stopReason !== "length"
            && toolResults.some(r => r.toolName === turn.control && r.isError)) {
          turn.control = turn.fallback;
          correction = `补丁无效，请用 ${turn.fallback} 提交一份完整修订稿。\n${start.output_schema}`;
        } else if (!toolResults.length) {
          correction = `请用 ${turn.control} 提交本轮结果。`;
        }
        if (turn.control === turn.fallback && turn.rewritesLeft <= 0) return { action: "end" };
        if (canReturnDraft && (callsLeft <= 0 || performance.now() >= deadline)) return { action: "end" };
        // The loop polls steering right after this hook and appends the message to the next turn.
        if (correction) agent.steer({ role: "user", content: correction, timestamp: Date.now() });
        return { action: "continue" };
      },
      streamFn(_model, context, options = {}) {
        const timeoutMs = Math.min(limits.model_call_seconds * 1000, deadline - performance.now());
        if (callsLeft <= 0 || timeoutMs <= 0) {
          fail(new RunnerError(4, "Research call or time limit reached"));
          throw fatal;
        }
        const acquiring = pi.ai.getCurrentTools(context.messages).some(t => turn.evidence.includes(t.name));
        callsLeft--;
        // Pi adds assistant partials and tool results to the live transcript during streaming.
        return auditedStream({
          pi, stream, role, context, options, timeoutMs, abort: () => agent.abort(),
          recovery: {
            canRecover: () => !turn.truncationRecovered && callsLeft > 0,
            consume: () => { turn.truncationRecovered = true; },
          },
        }, async call => {
          const receipt = await client.callTool("record_call", { step: turn.stage, ...call });
          if (receipt.isError) throw new RunnerError(1, "record_call failed");
        }, fail, {
          available: () => Math.max(0, callsLeft - (acquiring ? limits.draft_call_reserve : 0)),
          consume: () => { callsLeft--; },
        }, async kind => { await client.request("research/model_error", { kind }); });
      },
    });
    async function promptTurn(inputPrompt: string) {
      if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
      const onAbort = () => agent.abort();
      shutdownSignal?.addEventListener("abort", onAbort, { once: true });
      try {
        await agent.prompt(inputPrompt);
      } finally {
        shutdownSignal?.removeEventListener("abort", onAbort);
      }
      if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
      if (fatal) throw fatal;
      const last = agent.state.messages.findLast(m => m.role === "assistant");
      if (!last || last.stopReason === "error" || last.stopReason === "aborted") throw new RunnerError(3, "pi_runtime");
    }
    await promptTurn(prompt);
    while (canWarmRepair && outcome?.status === "repair" && outcome.continuation_prompt
        && reviews < limits.review_rounds && callsLeft >= limits.draft_call_reserve
        && performance.now() < deadline) {
      const nextPrompt = outcome.continuation_prompt;
      turn = begin("repair");
      canReturnDraft = true;
      outcome = undefined;
      agent.state.tools = loadout();
      await promptTurn(nextPrompt);
    }
    if (outcome) return outcome;
    // Rejected review/patch attempts leave the worker's last draft and unresolved issues intact.
    if (canReturnDraft) return { status: "failed" };
    throw new RunnerError(1, "Missing submitted draft");
  }

  let result = await ask(start.mode === "replay" ? "compose" : "explore", start.system_prompt, start.prompt);
  // Check-only repairs stay bounded by the call reserve and the run deadline.
  while (result.status === "repair" && reviews < limits.review_rounds) {
    if (callsLeft < limits.draft_call_reserve || performance.now() >= deadline) break;
    result = await ask("repair", result.system_prompt, result.prompt);
  }
}
