import { readFile, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import type * as Core from "@earendil-works/pi-agent-core";
import type * as Ai from "@earendil-works/pi-ai";
import type * as Mcp from "@earendil-works/pi-mcp";
import type * as CodingAgent from "@earendil-works/pi-coding-agent";
import type * as Schema from "@earendil-works/pi-schema";
import { RunnerError } from "./profile.ts";
import type { ModelConfig, Profile, Role } from "./profile.ts";

const load = (path: string) => import(pathToFileURL(path).href);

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
  const agentDir = process.env.PI_AGENT_DIR || join(homedir(), ".pi/agent");
  process.env.PI_OFFLINE = "1";
  let base = process.env.PI_RUNTIME;
  if (base) {
    base = resolve(base);
    const packageDir = join(base, "node_modules/@earendil-works/pi-coding-agent");
    try {
      if ((await stat(join(packageDir, "dist/index.js"))).isFile()) base = packageDir;
    } catch (error) {
      const { code } = error as NodeJS.ErrnoException;
      if (code !== "ENOENT" && code !== "ENOTDIR") throw error;
    }
  } else {
    const install = join(agentDir, "install");
    let version;
    try {
      version = (await readFile(join(install, "current-version"), "utf8")).trim();
    } catch (error) {
      throw new RunnerError(2, `Cannot read pi current-version in ${install} (${(error as NodeJS.ErrnoException).code})`);
    }
    if (!version || /[/\\]/.test(version) || version === "..") throw new RunnerError(2, "Invalid pi current-version");
    base = resolve(install, "releases", version, "node_modules/@earendil-works/pi-coding-agent");
  }
  const sibling = (name: string) => load(join(dirname(base), name, "dist/index.js"));
  let packages;
  try {
    packages = await Promise.all([load(join(base, "dist/index.js")), sibling("pi-agent-core"), sibling("pi-ai"),
      sibling("pi-mcp"), sibling("pi-schema")]);
  } catch (error) {
    throw new RunnerError(2, `Cannot load pi packages from ${base} (${(error as NodeJS.ErrnoException).code ?? "load failed"})`);
  }
  const [codingAgent, core, ai, mcp, schema] = packages as [typeof CodingAgent, typeof Core, typeof Ai, typeof Mcp, typeof Schema];
  const loader = () => piSymbol<LoadExtensions>(codingAgent, base, "extensions/loader.js", "loadExtensions");
  const FileModelsStore = await piSymbol<new (path: string) => ModelsStore>(codingAgent, base, "models-store.js", "FileModelsStore");
  const SessionManager = await piSymbol<typeof CodingAgent.SessionManager>(codingAgent, base, "session-manager.js", "SessionManager");
  if (process.env.PI_EXTENSION) await loader();
  return {
    codingAgent, core, ai, mcp, schema, version: codingAgent.VERSION,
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
export type Models = Partial<Record<Role, ResolvedRole>>;

export async function resolveModels(
  pi: Pi,
  runtime: CodingAgent.ModelRuntime,
  profile: Profile,
  { roles = ["author", "reviewer"] as readonly Role[], checkAuth = false }: {
    roles?: readonly Role[];
    checkAuth?: boolean;
  } = {},
): Promise<Models> {
  const models: Models = {};
  const extensions = new Map<string, NonNullable<ResolvedRole["extension"]>>();
  for (const role of new Set(roles)) {
    const config = profile.roles[role];
    const { provider } = config;
    const label = `${provider}/${config.model}`;
    const signal = AbortSignal.timeout(profile.limits.model_call_seconds * 1000);
    async function refresh() {
      const result = await runtime.refresh({ providers: [provider], allowNetwork: false, signal });
      if (result.aborted || result.errors.has(provider)) {
        throw new RunnerError(2, `Cannot refresh ${role} model catalog (${label})`);
      }
    }
    await refresh();
    let model = runtime.getModel(provider, config.model);
    if (!model && process.env.PI_EXTENSION) {
      const loaded = await (await pi.loadExtensions())([process.env.PI_EXTENSION], pi.base);
      if (loaded.errors.length || loaded.extensions.some((ext: { tools: Map<string, unknown> }) => ext.tools.size)) {
        throw new RunnerError(2, `Cannot load PI_EXTENSION for ${role} (${label}) as a provider-only extension`);
      }
      for (const entry of loaded.runtime.pendingProviderRegistrations) {
        if (entry.name !== provider) continue;
        runtime.registerProvider(provider, entry.config);
        const path = loaded.extensions[0].resolvedPath;
        extensions.set(provider, { path });
      }
      await refresh();
      model = runtime.getModel(provider, config.model);
    }
    if (!model) throw new RunnerError(2, `Cannot resolve ${role} model ${label} in pi catalog or PI_EXTENSION`);
    if (checkAuth && !await runtime.checkAuth(provider, { signal })) {
      throw new RunnerError(2, `No configured credentials for ${role} (${label})`);
    }
    const extension = extensions.get(provider) ?? null;
    models[role] = { config, model, model_source: extension ? "extension" : "catalog", extension };
  }
  return models;
}
