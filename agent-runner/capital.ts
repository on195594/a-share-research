import type { AgentTool, StreamFn } from "@earendil-works/pi-agent-core";
import type { McpClient } from "@earendil-works/pi-mcp";
import { auditedStream, sessionId } from "./calls.ts";
import { RunnerError, safeInt } from "./profile.ts";
import type { Profile } from "./profile.ts";
import type { Models, Pi } from "./runtime.ts";

export async function runCapital(client: McpClient, pi: Pi, models: Models, profile: Profile, stream: StreamFn,
                                 taskId: number, shutdownSignal?: AbortSignal) {
  const limits = profile.limits;
  const resource = await client.readResource("capital://task/context");
  const contents = resource.contents[0];
  if (!contents || !("text" in contents)) throw new RunnerError(1, "Missing capital context");
  const task = JSON.parse(contents.text);
  const s = pi.schema;
  const context = s.obj({
    task_id: s.lit(taskId), profile_sha256: s.lit(profile.sha256), max_attempts: safeInt(s, 1),
    remaining_ms: s.num(), system_prompt: s.str({ minLength: 1 }), prompt: s.str({ minLength: 1 }),
  }, { open: true });
  if (!s.compile(context).check(task)) throw new RunnerError(1, "Invalid capital task or frozen profile mismatch");
  const catalog = await client.listTools();
  const submitDeclared = catalog.find(tool => tool.name === "submit_proposal");
  if (!submitDeclared) throw new RunnerError(1, "Missing submit_proposal");
  const evaluateDeclared = catalog.find(tool => tool.name === "evaluate_legs");
  if (!evaluateDeclared) throw new RunnerError(1, "Missing evaluate_legs");
  if (task.max_attempts > limits.capital_decision_attempts) {
    throw new RunnerError(4, "Capital attempt limit reached");
  }
  const roleName = profile.role_for.capital_decide;
  const resolvedRole = models[roleName];
  if (!resolvedRole) throw new RunnerError(2, `Role ${roleName} was not resolved for stage capital_decide`);
  const role = resolvedRole;
  const deadline = performance.now() + task.remaining_ms;
  // Each attempt is exactly one provider request, so the worker's attempt limit counts requests.
  let callsLeft = task.max_attempts;
  let truncationRecovered = false;
  let sealed = false;
  let fatal: RunnerError | undefined;

  function fail(error: unknown) {
    if (!(error instanceof RunnerError) && !shutdownSignal?.aborted) console.error(error);
    fatal = error instanceof RunnerError ? error : new RunnerError(1, "Capital MCP or agent failed");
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
          const content = pi.mcp.toLlmContent(result);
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

  const tools = [makeTool(evaluateDeclared, false), makeTool(submitDeclared, true)];

  const agent = new pi.core.Agent({
    initialState: { systemPrompt: task.system_prompt, model: role.model, thinkingLevel: role.config.reasoning, tools },
    sessionId: sessionId(task.system_prompt, tools.map(pi.ai.toToolDeclaration)),
    toolExecution: "sequential",
    async beforeToolCall() {
      if (sealed) return { block: true, reason: "本轮已提交，后续调用已关闭。", terminate: true };
      return undefined;
    },
    finishTurn({ toolResults, message }) {
      if (sealed || message.stopReason === "error" || message.stopReason === "aborted") return { action: "end" };
      if (callsLeft <= 0 || performance.now() >= deadline) return { action: "end" };
      // The loop polls steering right after this hook and appends the message to the next turn.
      if (callsLeft === 1) {
        agent.steer({
          role: "user",
          content: "下一次为最后一次调用，须直接调用 submit_proposal 提交最终建议（不要只调用 evaluate_legs）。",
          timestamp: Date.now(),
        });
      } else if (!toolResults.length) {
        agent.steer({ role: "user", content: "请用 submit_proposal 提交本轮结果。", timestamp: Date.now() });
      }
      return { action: "continue" };
    },
    streamFn(_model, context, options = {}) {
      const timeoutMs = Math.min(limits.model_call_seconds * 1000, deadline - performance.now());
      if (callsLeft <= 0 || timeoutMs <= 0) {
        fail(new RunnerError(4, "Capital attempt or time limit reached"));
        throw fatal;
      }
      callsLeft--;
      return auditedStream({
        pi, stream, role, context, options, timeoutMs, abort: () => agent.abort(),
        recovery: {
          canRecover: () => !truncationRecovered && callsLeft > 0,
          consume: () => { truncationRecovered = true; },
        },
      }, async call => {
        const receipt = await client.callTool("record_call", { step: "capital_decide", ...call });
        if (receipt.isError) throw new RunnerError(1, "record_call failed");
      }, fail);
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
  const last = agent.state.messages.findLast(m => m.role === "assistant");
  if (!last || last.stopReason === "error" || last.stopReason === "aborted") throw new RunnerError(3, "pi_runtime");
}
