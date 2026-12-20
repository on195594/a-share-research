console.log = console.error;
import { parseArgs } from "node:util";
import type { Readable, Writable } from "node:stream";
import type { McpClient } from "@earendil-works/pi-mcp";
import { createRuntime, loadPi, resolveClassifiers, resolveModels } from "./runtime.ts";
import type { Pi } from "./runtime.ts";
import { readProfile, RunnerError } from "./profile.ts";
import type { Profile } from "./profile.ts";
import { runResearch } from "./research.ts";
import { runFast } from "./fast.ts";
import { runLabel } from "./label.ts";

export async function withWorker(pi: Pi, input: Readable, output: Writable, work: (client: McpClient) => Promise<void>,
                                 requestTimeoutMs: number) {
  // Worker tools run synchronously and are bounded by the run deadline, not by a per-request timer.
  const client = new pi.mcp.McpClient({ name: "a-share-agent-runner", version: "0.1.0", protocol: "2026-07-28", requestTimeoutMs });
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

// Release preflight: resolves every configured purpose with credentials exactly as runs do, without a worker or model call.
async function check(pi: Pi, profile: Profile) {
  const runtime = await createRuntime(pi);
  try {
    const models = await resolveModels(pi, runtime, profile, { checkAuth: true });
    const classifiers = await resolveClassifiers(pi, runtime, profile, { checkAuth: true });
    const roles = Object.fromEntries(Object.entries(models).map(([role, resolved]) => {
      const { config, model_source, extension } = resolved!;
      return [role, { provider: config.provider, model: config.model, reasoning: config.reasoning, model_source, extension }];
    }));
    const classifierSummary = Object.fromEntries(Object.entries(classifiers).map(([purpose, resolved]) => {
      const { config, model_source, extension } = resolved;
      return [purpose, { ...config, model_source, extension }];
    }));
    process.stdout.write(JSON.stringify({
      pi_version: pi.version, profile_sha256: profile.sha256, roles, classifiers: classifierSummary,
    }) + "\n");
  } finally {
    try {
      await runtime.settleCredentialWrites();
    } finally {
      pi.ai.cleanupSessionResources();
    }
  }
}

async function main() {
  const [mode, ...argv] = process.argv.slice(2);
  const { values } = parseArgs({ args: argv, options: {
    profile: { type: "string" }, "run-id": { type: "string" }, "task-id": { type: "string" }, "scan-id": { type: "string" },
    "session-dir": { type: "string" },
  } });
  const positiveId = (value?: string) => /^\d+$/.test(value ?? "") && Number.isSafeInteger(Number(value)) && Number(value) > 0;
  const ids = { run: "run-id", fast: "task-id", label: "scan-id", check: undefined } as const;
  if (!values.profile || !Object.hasOwn(ids, mode)
      || (mode === "run" ? !values["session-dir"] : values["session-dir"] !== undefined)
      || Object.values(ids).some(name => name && (name === ids[mode as keyof typeof ids]
        ? !positiveId(values[name]) : values[name] !== undefined))) {
    throw new RunnerError(2, "Expected run --run-id N --session-dir PATH, fast --task-id N, label --scan-id N or check, "
      + "with --profile PATH");
  }
  const pi = await loadPi();
  const profile = await readProfile(values.profile, pi.schema);
  if (mode === "check") return check(pi, profile);
  const shutdown = new AbortController();
  const onSigterm = () => shutdown.abort();
  process.once("SIGTERM", onSigterm);
  try {
    await withWorker(pi, process.stdin, process.stdout, async client => {
      const runtime = await createRuntime(pi);
      try {
        const stream = runtime.streamSimple.bind(runtime);
        try {
          if (mode === "fast") {
            return await runFast(client, pi, role => resolveModels(pi, runtime, profile, { roles: [role], checkAuth: true }),
              profile, stream, Number(values["task-id"]), shutdown.signal);
          }
          if (mode === "label") {
            const role = profile.role_for.announcement_label;
            const models = await resolveModels(pi, runtime, profile, {
              roles: [role], checkAuth: true, purposeNames: { [role]: "announcement_label" },
            });
            return await runLabel(client, pi, models, profile, stream, Number(values["scan-id"]), shutdown.signal);
          }
          const roles = [...new Set((["author", "review"] as const).map(stage => profile.role_for[stage]))];
          const models = await resolveModels(pi, runtime, profile, { roles, checkAuth: true });
          const classifiers = await resolveClassifiers(pi, runtime, profile, { checkAuth: true });
          await runResearch(client, pi, models, profile, stream, runtime, Number(values["run-id"]), values["session-dir"]!,
            classifiers, shutdown.signal);
        } catch (error) {
          if (shutdown.signal.aborted) throw new RunnerError(143, "SIGTERM");
          if (error instanceof RunnerError) throw error;
          console.error(error);
          throw new RunnerError(1, `${({ run: "Research", fast: "Fast" } as Record<string, string>)[mode] ?? "Announcement label"} MCP protocol failed`);
        }
      } finally {
        try {
          await runtime.settleCredentialWrites();
        } finally {
          // Pooled Codex WebSockets stay open for minutes after the last request and would keep the runner alive.
          pi.ai.cleanupSessionResources();
        }
      }
    }, profile.limits.run_seconds * 1000);
  } finally {
    process.off("SIGTERM", onSigterm);
  }
}

if (import.meta.main) {
  try {
    await main();
  } catch (error) {
    const safe = error instanceof RunnerError ? error : new RunnerError(2, "Check runner arguments, pi installation and configuration files");
    process.exitCode = safe.code;
    if (safe.code !== 143) console.error(safe.message);
  }
}
