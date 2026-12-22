import { homedir } from "node:os";
import { join, resolve } from "node:path";
import type * as Ai from "@earendil-works/pi-ai";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";
import { classifierPurposes, RunnerError } from "./profile.ts";
import type {
  ClassifierConfig, ClassifierPurpose, GenerativePurpose, ModelConfig, Profile,
} from "./profile.ts";

function hostAgentDir(): string {
  const configured = process.env.PI_AGENT_DIR;
  if (configured !== undefined && !configured.trim()) throw new RunnerError(2, "PI_AGENT_DIR cannot be empty");
  return configured ? resolve(configured) : join(homedir(), ".pi/agent");
}

// The host pi shares this agent dir and may rewrite the catalog cache while a run starts, so runs read it through
// pi's locked file store. pi opens that store only with a modelsPath; the named file never exists, which keeps the
// host's models.json overrides out of runs.
export async function createRuntime(agentDir = hostAgentDir()): Promise<ModelRuntime> {
  return ModelRuntime.create({
    modelsPath: join(agentDir, "a-share-no-model-overrides.json"), modelsStorePath: join(agentDir, "models-store.json"),
    authPath: join(agentDir, "auth.json"), refreshOnCreate: false, allowModelNetwork: false,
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
  runtime: ModelRuntime, profile: Profile, purpose: string, type: T,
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
  runtime: ModelRuntime, profile: Profile, role: GenerativePurpose,
  { purpose = role, checkAuth = false }: { purpose?: string; checkAuth?: boolean } = {},
): Promise<ResolvedRole> {
  const config = profile.roles[role];
  if (!config) throw new RunnerError(2, `Unconfigured model role: ${purpose}`);
  return { config, model: await resolvePurpose(runtime, profile, purpose, "chat", config, checkAuth) };
}

export async function resolveModels(
  runtime: ModelRuntime, profile: Profile,
  { roles = Object.keys(profile.roles) as GenerativePurpose[], checkAuth = false }: {
    roles?: readonly GenerativePurpose[]; checkAuth?: boolean;
  } = {},
): Promise<Models> {
  const models: Models = {};
  for (const role of new Set(roles)) models[role] = await resolveRole(runtime, profile, role, { checkAuth });
  return models;
}

export async function resolveClassifiers(
  runtime: ModelRuntime, profile: Profile, { checkAuth = true } = {},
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
