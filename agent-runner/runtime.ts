import { readFile, realpath } from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import type * as Core from "@earendil-works/pi-agent-core";
import type * as Ai from "@earendil-works/pi-ai";
import type * as Mcp from "@earendil-works/pi-mcp";
import type * as CodingAgent from "@earendil-works/pi-coding-agent";
import type * as Schema from "@earendil-works/pi-schema";
import { classifierPurposes, RunnerError } from "./profile.ts";
import type {
  ClassifierConfig, ClassifierPurpose, GenerativePurpose, ModelConfig, Profile,
} from "./profile.ts";

const load = (path: string) => import(pathToFileURL(path).href);
const PI_PACKAGES = ["pi-coding-agent", "pi-agent-core", "pi-ai", "pi-mcp", "pi-schema"] as const;

// Python pins the canonical coding-agent package. Check each actual entry point
// before importing anything, including siblings whose dist/ could be a symlink.
async function entryPoint(dir: string, name: string, version: string): Promise<string> {
  try {
    const root = await realpath(dir);
    const entry = await realpath(join(root, "dist/index.js"));
    if (entry !== join(root, "dist/index.js")) throw new RunnerError(2, `Unexpected pi entry point for ${name}`);
    const meta = JSON.parse(await readFile(join(root, "package.json"), "utf8"));
    if (meta?.name !== `@earendil-works/${name}` || meta.version !== version) {
      throw new RunnerError(2, `Incompatible pi package ${name}: expected version ${version}`);
    }
    return entry;
  } catch (error) {
    if (error instanceof RunnerError) throw error;
    throw new RunnerError(2, `Cannot verify pi package ${name} (${(error as NodeJS.ErrnoException).code ?? "invalid package"})`);
  }
}

export async function loadPi() {
  const configuredAgentDir = process.env.PI_AGENT_DIR;
  if (configuredAgentDir !== undefined && !configuredAgentDir.trim()) {
    throw new RunnerError(2, "PI_AGENT_DIR cannot be empty");
  }
  const agentDir = configuredAgentDir ? resolve(configuredAgentDir) : join(homedir(), ".pi/agent");
  process.env.PI_OFFLINE = "1";
  delete process.env.PI_PACKAGE_DIR;
  const base = process.env.PI_RUNTIME;
  const expected = process.env.PI_EXPECTED_VERSION;
  if (!base || !isAbsolute(base) || !expected?.trim() || expected === "0.0.0") {
    throw new RunnerError(2, "PI_RUNTIME and PI_EXPECTED_VERSION must be selected by the launcher");
  }
  const entries = await Promise.all(PI_PACKAGES.map(name =>
    entryPoint(name === "pi-coding-agent" ? base : join(dirname(base), name), name, expected)));
  let packages;
  try {
    packages = await Promise.all(entries.map(load));
  } catch (error) {
    throw new RunnerError(2, `Cannot load pi ${expected} (${(error as NodeJS.ErrnoException).code ?? "load failed"})`);
  }
  const [codingAgent, core, ai, mcp, schema] = packages as [typeof CodingAgent, typeof Core, typeof Ai, typeof Mcp, typeof Schema];
  const actualVersion = codingAgent.VERSION;
  if (actualVersion !== expected) {
    throw new RunnerError(2, `Loaded pi version does not match selected runtime ${expected}`);
  }
  if (typeof codingAgent.getPackageDir !== "function" || await realpath(codingAgent.getPackageDir()) !== base) {
    throw new RunnerError(2, `Loaded pi ${expected} package does not match selected runtime directory`);
  }
  const required = {
    create: codingAgent.ModelRuntime?.create, Agent: core.Agent, compile: schema.compile,
    getModelOfType: codingAgent.ModelRuntime?.prototype?.getModelOfType, classify: codingAgent.ModelRuntime?.prototype?.classify,
    checkAuth: codingAgent.ModelRuntime?.prototype?.checkAuth, dispose: codingAgent.ModelRuntime?.prototype?.dispose,
    "SessionManager.open": codingAgent.SessionManager?.open,
    McpClient: mcp.McpClient, PipeTransport: mcp.PipeTransport, toLlmContent: mcp.toLlmContent,
    retryAssistantCall: ai.retryAssistantCall, createAssistantMessageEventStream: ai.createAssistantMessageEventStream,
    toToolDeclaration: ai.toToolDeclaration, getCurrentTools: ai.getCurrentTools, cleanupSessionResources: ai.cleanupSessionResources,
  };
  for (const [name, value] of Object.entries(required)) {
    if (typeof value !== "function") throw new RunnerError(2, `Incompatible pi ${actualVersion}: missing ${name}`);
  }
  return { codingAgent, core, ai, mcp, schema, version: actualVersion, base, agentDir };
}
export type Pi = Awaited<ReturnType<typeof loadPi>>;

// The host pi shares this agent dir and may rewrite the catalog cache while a run starts, so runs read it through
// pi's locked file store. pi opens that store only with a modelsPath; the named file never exists, which keeps the
// host's models.json overrides out of runs.
export async function createRuntime(pi: Pi): Promise<CodingAgent.ModelRuntime> {
  return pi.codingAgent.ModelRuntime.create({
    modelsPath: join(pi.agentDir, "a-share-no-model-overrides.json"), modelsStorePath: join(pi.agentDir, "models-store.json"),
    authPath: join(pi.agentDir, "auth.json"), refreshOnCreate: false, allowModelNetwork: false,
  });
}

export interface ResolvedRole {
  config: ModelConfig;
  model: Ai.Model<Ai.Api>;
}
export type Models = Partial<Record<GenerativePurpose, ResolvedRole>>;

export interface ResolvedClassifier {
  config: ClassifierConfig;
  model: Ai.ClassifierModel<Ai.ClassifierApi>;
}
export type Classifiers = Record<ClassifierPurpose, ResolvedClassifier>;

async function resolvePurpose<T extends "chat" | "classifier">(
  runtime: CodingAgent.ModelRuntime, profile: Profile, purpose: string, type: T,
  { provider, model: id }: ClassifierConfig, checkAuth: boolean,
) {
  const label = `${provider}/${id}`;
  const signal = AbortSignal.timeout(profile.limits.model_call_seconds * 1000);
  const result = await runtime.refresh({ providers: [provider], allowNetwork: false, signal });
  if (result.aborted || result.errors.has(provider)) {
    throw new RunnerError(2, `Cannot refresh ${purpose} model catalog (${label})`);
  }
  const model = runtime.getModelOfType(type, provider, id);
  if (!model) throw new RunnerError(2, `Cannot resolve ${purpose} model ${label} in pi catalog`);
  if (checkAuth && !await runtime.checkAuth(provider, { signal })) {
    throw new RunnerError(2, `No configured credentials for ${purpose} (${label})`);
  }
  return model;
}

/** `purpose` names the task in errors when it runs on another role's model. */
export async function resolveRole(
  runtime: CodingAgent.ModelRuntime, profile: Profile, role: GenerativePurpose,
  { purpose = role, checkAuth = false }: { purpose?: string; checkAuth?: boolean } = {},
): Promise<ResolvedRole> {
  const config = profile.roles[role];
  if (!config) throw new RunnerError(2, `Unconfigured model role: ${purpose}`);
  return { config, model: await resolvePurpose(runtime, profile, purpose, "chat", config, checkAuth) };
}

export async function resolveModels(
  runtime: CodingAgent.ModelRuntime, profile: Profile,
  { roles = Object.keys(profile.roles) as GenerativePurpose[], checkAuth = false }: {
    roles?: readonly GenerativePurpose[]; checkAuth?: boolean;
  } = {},
): Promise<Models> {
  const models: Models = {};
  for (const role of new Set(roles)) models[role] = await resolveRole(runtime, profile, role, { checkAuth });
  return models;
}

export async function resolveClassifiers(
  runtime: CodingAgent.ModelRuntime, profile: Profile, { checkAuth = true } = {},
): Promise<Classifiers> {
  const classifiers = {} as Classifiers;
  for (const purpose of classifierPurposes) {
    const config = profile.classifiers[purpose];
    classifiers[purpose] = {
      config, model: await resolvePurpose(runtime, profile, `${purpose} classifier`, "classifier", config, checkAuth),
    };
  }
  return classifiers;
}
