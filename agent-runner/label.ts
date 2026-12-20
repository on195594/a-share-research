import type { AgentTool, StreamFn } from "@earendil-works/pi-agent-core";
import type { McpClient } from "@earendil-works/pi-mcp";
import { auditedStream, sessionId } from "./calls.ts";
import { RunnerError, safeInt } from "./profile.ts";
import type { Profile } from "./profile.ts";
import type { Models, Pi } from "./runtime.ts";

// One provider request labels one frozen title batch; the worker validates every id and label.
export async function runLabel(client: McpClient, pi: Pi, models: Models, profile: Profile, stream: StreamFn,
                               scanId: number, shutdownSignal?: AbortSignal) {
  const resource = await client.readResource("announcements://batch/context");
  const contents = resource.contents[0];
  if (!contents || !("text" in contents)) throw new RunnerError(1, "Missing announcement batch context");
  const task = JSON.parse(contents.text);
  const s = pi.schema;
  const context = s.obj({
    scan_id: s.lit(scanId), profile_sha256: s.lit(profile.sha256), remaining_ms: safeInt(s, 0),
    system_prompt: s.str({ minLength: 1 }), prompt: s.str({ minLength: 1 }),
  });
  if (!s.compile(context).check(task)) throw new RunnerError(1, "Invalid announcement batch or frozen profile mismatch");
  const declared = (await client.listTools()).find(tool => tool.name === "submit_labels");
  if (!declared) throw new RunnerError(1, "Missing submit_labels");
  const roleName = profile.role_for.announcement_label;
  const role = models[roleName];
  if (!role) throw new RunnerError(2, `Role ${roleName} was not resolved for stage announcement_label`);
  const deadline = performance.now() + task.remaining_ms;
  let called = false;
  let fatal: RunnerError | undefined;

  function fail(error: unknown) {
    if (!(error instanceof RunnerError) && !shutdownSignal?.aborted) console.error(error);
    fatal = error instanceof RunnerError ? error : new RunnerError(1, "Announcement label MCP or agent failed");
    agent.abort();
  }

  const tool: AgentTool = {
    name: declared.name, label: declared.name, description: declared.description ?? "",
    parameters: declared.inputSchema, constrainedSampling: { type: "json_schema", strict: "prefer" },
    async execute(_id, args, signal) {
      try {
        // A rejected submission is final: the worker records the problem and the scan reports it.
        const result = await client.callTool(declared.name, args as Record<string, unknown>, { signal });
        return { content: pi.mcp.toLlmContent(result), details: null, isError: result.isError, terminate: true };
      } catch (error) {
        fail(error);
        return { content: [], details: null, terminate: true };
      }
    },
  };

  const agent = new pi.core.Agent({
    initialState: { systemPrompt: task.system_prompt, model: role.model, thinkingLevel: role.config.reasoning, tools: [tool] },
    sessionId: sessionId(task.system_prompt, [pi.ai.toToolDeclaration(tool)]),
    toolExecution: "sequential",
    finishTurn: () => ({ action: "end" }),
    streamFn(_model, context, options = {}) {
      const timeoutMs = Math.min(profile.limits.model_call_seconds * 1000, deadline - performance.now());
      if (called || timeoutMs <= 0) {
        fail(new RunnerError(4, "Announcement label call or time limit reached"));
        throw fatal;
      }
      called = true;
      const request_started_at = new Date().toISOString();
      return auditedStream({
        pi, stream, role, context, options, timeoutMs, abort: () => agent.abort(),
      }, async meta => {
        const receipt = await client.callTool("record_call", {
          step: "announcement_label", ...meta, identity: { ...meta.identity, request_started_at },
        });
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
