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

type ModelsStore = NonNullable<NonNullable<Parameters<typeof CodingAgent.ModelRuntime.create>[0]>["modelsStore"]>;
type LoadExtensions = (paths: string[], cwd: string) => Promise<CodingAgent.LoadExtensionsResult>;

// pi 1.8.0 exports neither the locked catalog file store nor the explicit extension loader, so these fall back
// to its build layout. Checking them when pi loads turns a moved build file into a named failure on every run,
// including the release preflight, instead of a module error when a run first needs the symbol.
async function piSymbol<T>(codingAgent: typeof CodingAgent, base: string, file: string, name: string): Promise<T> {
  const exported = (codingAgent as Record<string, unknown>)[name];
  if (typeof exported === "function") return exported as T;
  let value: unknown;
  let reason = "not a function";
  try {
    value = (await load(join(base, "dist/core", file)))[name];
  } catch (error) {
    reason = (error as NodeJS.ErrnoException).code ?? "load failed";
  }
  if (typeof value !== "function") {
    throw new RunnerError(2, `Incompatible pi ${codingAgent.VERSION}: ${name} is neither exported nor in dist/core/${file} (${reason})`);
  }
  return value as T;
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
    getModelOfType: codingAgent.ModelRuntime?.prototype?.getModelOfType,
    checkAuth: codingAgent.ModelRuntime?.prototype?.checkAuth,
    McpClient: mcp.McpClient, PipeTransport: mcp.PipeTransport, toLlmContent: mcp.toLlmContent,
    retryAssistantCall: ai.retryAssistantCall, createAssistantMessageEventStream: ai.createAssistantMessageEventStream,
    toToolDeclaration: ai.toToolDeclaration, getCurrentTools: ai.getCurrentTools, cleanupSessionResources: ai.cleanupSessionResources,
  };
  for (const [name, value] of Object.entries(required)) {
    if (typeof value !== "function") throw new RunnerError(2, `Incompatible pi ${actualVersion}: missing ${name}`);
  }
  const loader = () => piSymbol<LoadExtensions>(codingAgent, base, "extensions/loader.js", "loadExtensions");
  const FileModelsStore = await piSymbol<new (path: string) => ModelsStore>(codingAgent, base, "models-store.js", "FileModelsStore");
  const SessionManager = await piSymbol<typeof CodingAgent.SessionManager>(codingAgent, base, "session-manager.js", "SessionManager");
  if (process.env.PI_EXTENSION) await loader();
  return {
    codingAgent, core, ai, mcp, schema, version: actualVersion,
    FileModelsStore, SessionManager, loadExtensions: loader, base, agentDir,
  };
}
export type Pi = Awaited<ReturnType<typeof loadPi>>;

// ModelRuntime ignores modelsStorePath when modelsPath is null, so runs pass the locked file store explicitly:
// the host pi shares this agent dir and may rewrite the catalog cache while a run starts.
export async function createRuntime(pi: Pi): Promise<CodingAgent.ModelRuntime> {
  return pi.codingAgent.ModelRuntime.create({
    modelsPath: null, refreshOnCreate: false, allowModelNetwork: false,
    authPath: join(pi.agentDir, "auth.json"), modelsStore: new pi.FileModelsStore(join(pi.agentDir, "models-store.json")),
  });
}

export interface ResolvedRole {
  config: ModelConfig;
  model: Ai.Model<Ai.Api>;
  model_source: "catalog" | "extension";
  extension: { path: string } | null;
}
export type Models = Partial<Record<GenerativePurpose, ResolvedRole>>;

export interface ResolvedClassifier {
  config: ClassifierConfig;
  model: Ai.ClassifierModel<Ai.ClassifierApi>;
  model_source: "catalog" | "extension";
  extension: { path: string } | null;
}
export type Classifiers = Record<ClassifierPurpose, ResolvedClassifier>;

const runtimeExtensions = new WeakMap<CodingAgent.ModelRuntime, Map<string, { path: string }>>();

function extensionsFor(runtime: CodingAgent.ModelRuntime): Map<string, { path: string }> {
  let map = runtimeExtensions.get(runtime);
  if (!map) {
    map = new Map();
    runtimeExtensions.set(runtime, map);
  }
  return map;
}

async function registerExtensionProvider(
  pi: Pi,
  runtime: CodingAgent.ModelRuntime,
  provider: string,
  purpose: string,
  label: string,
  extensions: Map<string, { path: string }>,
) {
  if (!process.env.PI_EXTENSION || extensions.has(provider)) return;
  const loaded = await (await pi.loadExtensions())([process.env.PI_EXTENSION], pi.base);
  if (loaded.errors.length || loaded.extensions.some((ext: { tools: Map<string, unknown> }) => ext.tools.size)) {
    throw new RunnerError(2, `Cannot load PI_EXTENSION for ${purpose} (${label}) as a provider-only extension`);
  }
  for (const entry of loaded.runtime.pendingProviderRegistrations) {
    if (entry.name !== provider) continue;
    runtime.registerProvider(provider, entry.config);
    const path = loaded.extensions[0].resolvedPath;
    extensions.set(provider, { path });
  }
}

async function resolvePurpose<T extends "chat" | "classifier">(
  pi: Pi, runtime: CodingAgent.ModelRuntime, profile: Profile, purpose: string, type: T,
  { provider, model: id }: ClassifierConfig, checkAuth: boolean,
) {
  const label = `${provider}/${id}`;
  const signal = AbortSignal.timeout(profile.limits.model_call_seconds * 1000);
  const extensions = extensionsFor(runtime);
  async function lookup() {
    const result = await runtime.refresh({ providers: [provider], allowNetwork: false, signal });
    if (result.aborted || result.errors.has(provider)) {
      throw new RunnerError(2, `Cannot refresh ${purpose} model catalog (${label})`);
    }
    return runtime.getModelOfType(type, provider, id);
  }
  let model = await lookup();
  if (!model && process.env.PI_EXTENSION) {
    await registerExtensionProvider(pi, runtime, provider, purpose, label, extensions);
    model = await lookup();
  }
  if (!model) throw new RunnerError(2, `Cannot resolve ${purpose} model ${label} in pi catalog or PI_EXTENSION`);
  if (checkAuth && !await runtime.checkAuth(provider, { signal })) {
    throw new RunnerError(2, `No configured credentials for ${purpose} (${label})`);
  }
  const extension = extensions.get(provider) ?? null;
  return { model, model_source: extension ? "extension" as const : "catalog" as const, extension };
}

export async function resolveModels(
  pi: Pi,
  runtime: CodingAgent.ModelRuntime,
  profile: Profile,
  { roles, checkAuth = false, purposeNames = {} }: {
    roles?: readonly GenerativePurpose[];
    checkAuth?: boolean;
    purposeNames?: Partial<Record<GenerativePurpose, string>>;
  } = {},
): Promise<Models> {
  const selected = roles ?? (Object.keys(profile.roles) as GenerativePurpose[]);
  const models: Models = {};
  for (const role of new Set(selected)) {
    const purpose = purposeNames[role] ?? role;
    const config = profile.roles[role];
    if (!config) throw new RunnerError(2, `Unconfigured model role: ${purpose}`);
    models[role] = { config, ...await resolvePurpose(pi, runtime, profile, purpose, "chat", config, checkAuth) };
  }
  return models;
}

export async function resolveClassifiers(
  pi: Pi, runtime: CodingAgent.ModelRuntime, profile: Profile, { checkAuth = true } = {},
): Promise<Classifiers> {
  if (typeof runtime.classify !== "function") {
    throw new RunnerError(2, `Incompatible pi ${pi.version}: missing classifier runtime`);
  }
  const classifiers = {} as Classifiers;
  for (const purpose of classifierPurposes) {
    const config = profile.classifiers[purpose];
    const resolved = await resolvePurpose(pi, runtime, profile, `${purpose} classifier`, "classifier", config, checkAuth);
    classifiers[purpose] = { config, ...resolved };
  }
  return classifiers;
}
