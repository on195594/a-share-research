console.log = console.error;
import { parseArgs } from "node:util";
import type { Readable, Writable } from "node:stream";
import type { McpClient } from "@earendil-works/pi-mcp";
import { createRuntime, loadPi, resolveModels } from "./runtime.ts";
import type { Pi, ResolvedRole } from "./runtime.ts";
import { readProfile, RunnerError } from "./profile.ts";
import { runResearch } from "./research.ts";
import { runComparisons } from "./batch.ts";

export async function withWorker(pi: Pi, input: Readable, output: Writable, work: (client: McpClient) => Promise<void>,
                                 requestTimeoutMs: number) {
  // Worker tools run synchronously and are bounded by the run deadline, not by a per-request timer.
  const client = new pi.mcp.McpClient({ name: "a-share-agent-runner", version: "1", requestTimeoutMs });
  const transport = new pi.mcp.PipeTransport({
    closeTimeoutMs: 0,
    async open({ onStdout }) {
      const { promise: exited, resolve } = Promise.withResolvers<void>();
      input.on("data", onStdout);
      input.once("end", resolve);
      return { write: data => output.write(data), closeStdin: () => output.end(resolve), close: resolve, exited };
    },
  });
  try {
    try {
      await client.connect(transport);
    } catch {
      throw new RunnerError(1, "Cannot connect to the worker MCP server");
    }
    await work(client);
  } finally {
    try {
      await client.close();
    } finally {
      input.destroy();
    }
  }
}

function roleInfo(role: ResolvedRole) {
  const { provider, model, reasoning } = role.config;
  return { provider, model, reasoning, model_source: role.model_source, extension: role.extension };
}

async function main() {
  const [mode, ...argv] = process.argv.slice(2);
  const { values } = parseArgs({ args: argv, options: {
    profile: { type: "string" }, "run-id": { type: "string" }, "batch-id": { type: "string" }, "task-id": { type: "string" }, replay: { type: "string" },
  } });
  const check = mode === "--check";
  const positiveId = (value?: string) => /^\d+$/.test(value ?? "") && Number.isSafeInteger(Number(value)) && Number(value) > 0;
  if (!values.profile || (!check && mode !== "batch" && mode !== "run" && mode !== "capital")
      || (mode === "batch" && !positiveId(values["batch-id"])) || (mode === "run" && !positiveId(values["run-id"]))
      || (mode === "capital" && !positiveId(values["task-id"]))
      || (values.replay !== undefined && (mode !== "run" || !positiveId(values.replay)))) {
    throw new RunnerError(2, "Expected run --run-id N [--replay N], batch --batch-id B, capital --task-id N or --check, with --profile PATH");
  }
  const pi = await loadPi();
  const profile = await readProfile(values.profile, pi.schema);
  async function work(client?: McpClient) {
    const runtime = await createRuntime(pi, check);
    let readiness;
    try {
      const models = await resolveModels(pi, runtime, profile, check);
      const stream = runtime.streamSimple.bind(runtime);
      if (client) {
        try {
          if (mode === "run") {
            await runResearch(client, pi, models, profile, stream, Number(values["run-id"]));
          } else if (mode === "capital" || mode === "batch") {
            await runComparisons(client, pi, models, profile, stream, mode,
              Number(values[mode === "capital" ? "task-id" : "batch-id"]));
          }
        } catch (error) {
          if (error instanceof RunnerError) throw error;
          console.error(error);
          throw new RunnerError(1, mode === "run" ? "Research MCP protocol failed" : "Batch MCP protocol failed");
        }
      } else if (check) {
        readiness = { ready: true, pi_version: pi.version, node_version: process.version,
          ...roleInfo(models.author), review: roleInfo(models.reviewer) };
      }
    } finally {
      await runtime.settleCredentialWrites();
    }
    if (readiness) process.stdout.write(JSON.stringify(readiness) + "\n");
  }
  if (!check) {
    const { run_seconds, comparison_attempts_per_task, model_call_seconds } = profile.limits;
    const timeoutMs = (mode === "batch" ? 3 * comparison_attempts_per_task * (model_call_seconds + 30) : run_seconds) * 1000;
    await withWorker(pi, process.stdin, process.stdout, work, timeoutMs);
  } else {
    await work();
  }
}

if (import.meta.main) {
  try {
    await main();
  } catch (error) {
    const safe = error instanceof RunnerError ? error : new RunnerError(2, "Check runner arguments, pi installation and configuration files");
    process.exitCode = safe.code;
    if (process.argv[2] === "--check") process.stdout.write(JSON.stringify({ ready: false, error: safe.message }) + "\n");
    else console.error(safe.message);
  }
}
