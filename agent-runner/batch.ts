import type { AgentTool, StreamFn } from "@earendil-works/pi-agent-core";
import type { McpClient } from "@earendil-works/pi-mcp";
import { auditedStream, sessionId } from "./calls.ts";
import { RunnerError, safeInt } from "./profile.ts";
import type { Profile } from "./profile.ts";
import type { Models, Pi } from "./runtime.ts";

function receipts(s: Pi["schema"], id: number, profileSha256: string) {
  return {
    next: s.compile(s.union([
      s.obj({ status: s.lit("done") }, { open: true }),
      s.obj({
        status: s.lit("task"), task_id: s.lit(id),
        task: s.lit("capital_decide"),
        tool: s.lit("submit_proposal"),
        max_attempts: safeInt(s, 1), system_prompt: s.str({ minLength: 1 }), prompt: s.str({ minLength: 1 }),
        profile_sha256: s.lit(profileSha256), remaining_ms: s.num(),
      }, { open: true }),
    ])),
    call: s.compile(s.obj({ attempt: safeInt(s, 1) }, { open: true })),
  };
}

export async function runComparisons(client: McpClient, pi: Pi, models: Models, profile: Profile, stream: StreamFn,
                                     id: number) {
  const valid = receipts(pi.schema, id, profile.sha256);
  const limits = profile.limits;
  const catalog = await client.listTools();
  for (;;) {
    const reply = await client.callTool("next_comparison", {});
    const task = reply.structuredContent;
    if (reply.isError || !valid.next.check(task)) throw new RunnerError(1, "Invalid comparison task");
    if (task.status === "done") return;
    const submitDeclared = catalog.find(tool => tool.name === task.tool);
    if (!submitDeclared) throw new RunnerError(1, `Missing ${task.tool}`);
    const evaluateDeclared = catalog.find(tool => tool.name === "evaluate_legs");
    if (!evaluateDeclared) throw new RunnerError(1, "Missing evaluate_legs");
    if (task.max_attempts > limits.capital_decision_attempts) {
      throw new RunnerError(4, "Comparison attempt limit reached");
    }
    const roleName = profile.role_for[task.task];
    const resolvedRole = models[roleName];
    if (!resolvedRole) throw new RunnerError(2, `Role ${roleName} was not resolved for stage ${task.task}`);
    const role = resolvedRole;
    const deadline = performance.now() + task.remaining_ms;
    // Each attempt is exactly one provider request, so the worker's attempt limit counts requests.
    let callsLeft = task.max_attempts;
    let sealed = false;
    let fatal: RunnerError | undefined;

    function fail(error: unknown) {
      if (!(error instanceof RunnerError)) console.error(error);
      fatal = error instanceof RunnerError ? error : new RunnerError(1, "Comparison MCP or agent failed");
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
      initialState: { model: role.model, thinkingLevel: role.config.reasoning },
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
            content: `下一次为最后一次调用，须直接调用 ${task.tool} 提交最终建议（不要只调用 evaluate_legs）。`,
            timestamp: Date.now(),
          });
        } else if (!toolResults.length) {
          agent.steer({ role: "user", content: `请用 ${task.tool} 提交本轮结果。`, timestamp: Date.now() });
        }
        return { action: "continue" };
      },
      streamFn(_model, context, options = {}) {
        const timeoutMs = Math.min(limits.model_call_seconds * 1000, deadline - performance.now());
        if (callsLeft <= 0 || timeoutMs <= 0) {
          fail(new RunnerError(4, "Comparison attempt or time limit reached"));
          throw fatal;
        }
        callsLeft--;
        return auditedStream({
          pi, stream, role, context, options, timeoutMs, abort: () => agent.abort(),
        }, async call => {
          const receipt = await client.callTool("record_call", { step: task.task, ...call });
          if (receipt.isError || !valid.call.check(receipt.structuredContent)) {
            throw new RunnerError(1, "record_call failed");
          }
        }, fail, { available: () => 0, consume: () => {} });
      },
    });
    // A fresh transcript per task: the worker's instructions and declared tools lead as a cacheable prefix.
    const declaredTools = tools.map(pi.ai.toToolDeclaration);
    agent.state.tools = tools;
    const system = pi.ai.createInitialSystemMessage(task.system_prompt, declaredTools);
    agent.state.messages = system ? [system] : [];
    agent.sessionId = sessionId(task.system_prompt, declaredTools);
    await agent.prompt(task.prompt);
    if (fatal) throw fatal;
    const last = agent.state.messages.findLast(m => m.role === "assistant");
    if (!last || last.stopReason === "error" || last.stopReason === "aborted") throw new RunnerError(3, "pi_runtime");
  }
}
