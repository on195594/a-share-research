import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import * as s from "@earendil-works/pi-schema";

// The Python host owns which roles, tasks, classifiers and limits exist. The runner names only what its own code reads.
export const researchStages = ["author", "review"] as const;
export type Stage = (typeof researchStages)[number];
const runnerLimits = ["model_calls", "run_seconds", "model_call_seconds"] as const;

export const safeInt = (minimum = Number.MIN_SAFE_INTEGER) =>
  s.int({ minimum, maximum: Number.MAX_SAFE_INTEGER });
const text = s.str({ pattern: "\\S" });
const classifier = s.obj({ provider: text, model: text });
const role = s.obj({
  provider: text, model: text,
  reasoning: s.oneOf(["off", "minimal", "low", "medium", "high", "xhigh", "max"]), max_tokens: safeInt(1),
});

const schema = s.compile(s.obj({
  roles: s.map(role), role_for: s.map(text), classifiers: s.map(classifier),
  limits: s.map(safeInt(1)), rationale: s.map(text),
}));

export type ModelConfig = s.Static<typeof role>;
export type ClassifierConfig = s.Static<typeof classifier>;
export interface ProfileData {
  roles: Record<string, ModelConfig>;
  role_for: Record<Stage, string> & Record<string, string>;
  classifiers: Record<string, ClassifierConfig>;
  limits: Record<(typeof runnerLimits)[number], number> & Record<string, number>;
  rationale: Record<string, string>;
}
export type Profile = ProfileData & { sha256: string };

export class RunnerError extends Error {
  code: number;
  constructor(code: number, message: string) {
    super(message);
    this.code = code;
  }
}

export function sha256(bytes: string | Buffer): string {
  return createHash("sha256").update(bytes).digest("hex");
}

export async function readProfile(path: string): Promise<Profile> {
  const bytes = await readFile(path);
  let raw: unknown;
  try {
    raw = JSON.parse(bytes.toString("utf8"));
  } catch (error) {
    throw new RunnerError(2, `Invalid profile /: ${(error as Error).message}`);
  }
  const result = schema.validate(raw);
  if (!result.ok) {
    const { path: at, message } = result.errors[0];
    throw new RunnerError(2, `Invalid profile ${at || "/"}: ${message}`);
  }
  const { roles, role_for, limits } = result.value;
  const missing = [
    ...researchStages.filter(stage => !Object.hasOwn(role_for, stage)).map(stage => `/role_for/${stage}`),
    ...Object.values(role_for).filter(name => !Object.hasOwn(roles, name)).map(name => `/roles/${name}`),
    ...runnerLimits.filter(name => !Object.hasOwn(limits, name)).map(name => `/limits/${name}`),
  ];
  if (missing.length) throw new RunnerError(2, `Invalid profile ${missing[0]}: missing`);
  return { ...(result.value as ProfileData), sha256: sha256(bytes) };
}
