import { Agent } from "@earendil-works/pi-agent-core";
import type { AgentTool, StreamFn } from "@earendil-works/pi-agent-core";
import { getCurrentTools, toToolDeclaration } from "@earendil-works/pi-ai";
import { toLlmContent } from "@earendil-works/pi-mcp";
import type { McpClient } from "@earendil-works/pi-mcp";
import * as s from "@earendil-works/pi-schema";
import { auditedStream, sessionId } from "./calls.ts";
import { bindNotices } from "./notices.ts";
import wording from "./prompts/fast.json" with { type: "json" };
import { generativePurposes, RunnerError, safeInt } from "./profile.ts";
import type { GenerativePurpose, Profile } from "./profile.ts";
import type { ResolvedRole } from "./runtime.ts";

export async function runFast(client: McpClient, resolve: (role: GenerativePurpose, purpose: string) => Promise<ResolvedRole>,
                              profile: Profile, stream: StreamFn, taskId: number, shutdownSignal?: AbortSignal) {
  const limits = profile.limits;
  const resource = await client.readResource("fast://task/context");
  const contents = resource.contents[0];
  if (!contents || !("text" in contents)) throw new RunnerError(1, "Missing fast task context");
  const name = s.str({ minLength: 1 });
  const context = s.obj({
    task_id: s.lit(taskId), profile_sha256: s.lit(profile.sha256), max_attempts: safeInt(1),
    step: name, role: s.oneOf(generativePurposes),
    budget: s.oneOf(["capital_decision_attempts", "portfolio_analysis_calls", "model_calls"]),
    tools: s.arr(name), submit: s.nullable(name), remaining_ms: s.num(), system_prompt: name, prompt: name,
  });
  const validated = s.compile(context).validate(JSON.parse(contents.text));
  if (!validated.ok) throw new RunnerError(1, "Invalid fast task or frozen profile mismatch");
  const task = validated.value;
  const notice = bindNotices(wording, {
    last: [], submit: ["submit"], finish: [], wrapUp: ["calls?"], closed: [],
  });
  const deadline = performance.now() + Math.min(task.remaining_ms, limits.run_seconds * 1000);
  const role = await resolve(task.role, task.step);
  if (task.max_attempts > limits[task.budget]) throw new RunnerError(4, "Fast task attempt limit reached");
  const catalog = await client.listTools();
  const submit = task.submit;
  const record = catalog.find(t => t.name === "record_call");
  if (new Set(task.tools).size !== task.tools.length || (submit && !task.tools.includes(submit)) ||
      !record || (!submit && !catalog.some(t => t.name === "finish_text"))) {
    throw new RunnerError(1, "Invalid fast task tools");
  }
  // The worker's audit schema decides whether a task keeps its transcript.
  const keepsTranscript = Object.hasOwn(record.inputSchema.properties ?? {}, "messages");
  // Each attempt is exactly one provider request, so the worker's attempt limit counts requests.
  let callsLeft = task.max_attempts;
  let reminded = false;
  let sealed = false;
  let fatal: RunnerError | undefined;

  function fail(error: unknown) {
    if (!(error instanceof RunnerError) && !shutdownSignal?.aborted) console.error(error);
    fatal = error instanceof RunnerError ? error : new RunnerError(1, "Fast task MCP or agent failed");
    sealed = true;
    agent.abort();
  }

  function makeTool(declared: (typeof catalog)[number], isSubmit: boolean): AgentTool {
    return {
      name: declared.name, label: declared.name, description: declared.description ?? "",
      parameters: declared.inputSchema, constrainedSampling: { type: "json_schema", strict: "prefer" },
      async execute(_id, args, signal) {
        try {
          const result = await client.callTool(declared.name, args as Record<string, unknown>, { signal });
          const content = toLlmContent(result);
          // A rejected submission or invalid evaluation names its problems; the model may correct them in later calls.
          if (result.isError) return { content, details: null, isError: true };
          if (!isSubmit) return { content, details: null };
          sealed = true;
          return { content, details: null, terminate: true };
        } catch (error) {
          fail(error);
          return { content: [], details: null, terminate: true };
        }
      },
    };
  }

  const tools = task.tools.map(name => {
    const declared = catalog.find(t => t.name === name);
    if (!declared || name === "record_call" || name === "finish_text") throw new RunnerError(1, "Invalid fast task tool");
    return makeTool(declared, name === submit);
  });

  const agent = new Agent({
    initialState: { systemPrompt: task.system_prompt, model: role.model, thinkingLevel: role.config.reasoning, tools },
    sessionId: sessionId(task.system_prompt, tools.map(toToolDeclaration)),
    ...(submit ? { toolExecution: "sequential" as const } : {}),
    async beforeToolCall() {
      if (sealed) return { block: true, reason: notice("closed"), terminate: true };
      return undefined;
    },
    finishTurn({ toolResults, message }) {
      if (sealed || message.stopReason === "error" || message.stopReason === "aborted") return { action: "end" };
      if (callsLeft <= 0 || performance.now() >= deadline) return { action: "end" };
      if (!submit && message.stopReason === "stop") return { action: "end" };
      if (callsLeft === 1 || (submit && !toolResults.length)) {
        const prefix = callsLeft === 1 ? notice("last") : "";
        const action = submit ? notice("submit", { submit }) : notice("finish");
        agent.steer({ role: "user", content: prefix + action, timestamp: Date.now() });
      } else if (!submit && !reminded && callsLeft === 2) {
        reminded = true;
        agent.steer({ role: "user", content: notice("wrapUp", { calls: callsLeft }), timestamp: Date.now() });
      }
      if (submit) return { action: "continue" };
    },
    streamFn(_model, context, options = {}) {
      const timeoutMs = Math.min(limits.model_call_seconds * 1000, deadline - performance.now());
      if (callsLeft <= 0 || timeoutMs <= 0) {
        fail(new RunnerError(4, "Fast task attempt or time limit reached"));
        throw fatal;
      }
      callsLeft--;
      const messages = keepsTranscript ? structuredClone(context.messages) : undefined;
      return auditedStream({
        stream, role, context, options, timeoutMs, abort: () => agent.abort(),
      }, async (meta, response) => {
        const receipt = await client.callTool("record_call", {
          step: task.step, ...(messages ? { messages, tools: getCurrentTools(messages), response } : {}), ...meta,
        });
        if (receipt.isError) throw new RunnerError(1, "record_call failed");
      }, fail, submit ? undefined : {
        available: () => callsLeft,
        consume: () => { callsLeft--; },
      });
    },
  });
  if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
  const onAbort = () => agent.abort();
  shutdownSignal?.addEventListener("abort", onAbort, { once: true });
  try {
    await agent.prompt(task.prompt);
  } finally {
    shutdownSignal?.removeEventListener("abort", onAbort);
  }
  if (shutdownSignal?.aborted) throw new RunnerError(143, "SIGTERM");
  if (fatal) throw fatal;
  if (!submit) {
    const last = agent.state.messages.at(-1);
    if (last?.role !== "assistant" || last.stopReason !== "stop" || performance.now() >= deadline) {
      throw new RunnerError(4, "No complete final response");
    }
    const text = last.content.filter(b => b.type === "text").map(b => b.text).join("").trim();
    if (!text || (await client.callTool("finish_text", { text })).isError) throw new RunnerError(1, "Text rejected");
    return;
  }
  const last = agent.state.messages.findLast(m => m.role === "assistant");
  if (!last || last.stopReason === "error" || last.stopReason === "aborted") throw new RunnerError(3, "pi_runtime");
}
