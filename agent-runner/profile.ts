import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import type * as Schema from "@earendil-works/pi-schema";

export const roles = ["author", "reviewer", "capital", "portfolio"] as const;
const steps = ["author", "review", "capital_decide", "portfolio", "announcement_label"] as const;
export type Stage = (typeof steps)[number];
export type Role = (typeof roles)[number];
const allLimits = [
  "model_calls", "run_seconds", "model_call_seconds", "capital_decision_attempts",
  "portfolio_analysis_calls", "portfolio_run_seconds",
] as const;

export const safeInt = (s: typeof Schema, minimum = Number.MIN_SAFE_INTEGER) =>
  s.int({ minimum, maximum: Number.MAX_SAFE_INTEGER });
const fields = <const K extends string, T>(keys: readonly K[], value: Schema.Schema<T>) =>
  Object.fromEntries(keys.map(key => [key, value])) as Record<K, Schema.Schema<T>>;

function profileSchema(s: typeof Schema) {
  const role = s.obj({
    provider: s.str({ minLength: 1 }), model: s.str({ minLength: 1 }),
    reasoning: s.oneOf(["off", "minimal", "low", "medium", "high", "xhigh", "max"]), max_tokens: safeInt(s, 1),
  });
  return s.obj({
    roles: s.obj(fields(roles, role)),
    role_for: s.obj(fields(steps, s.oneOf(roles))),
    limits: s.obj(fields(allLimits, safeInt(s, 1))),
    rationale: s.obj(fields(allLimits, s.str({ minLength: 1 }))),
  });
}
type ProfileData = Schema.Static<ReturnType<typeof profileSchema>>;
export type ModelConfig = ProfileData["roles"][Role];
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

export async function readProfile(path: string, s: typeof Schema): Promise<Profile> {
  const bytes = await readFile(path);
  const result = s.compile(profileSchema(s)).validate(JSON.parse(bytes.toString("utf8")));
  if (!result.ok) {
    const { path: at, message } = result.errors[0];
    throw new RunnerError(2, `Invalid profile ${at || "/"}: ${message}`);
  }
  return { ...result.value, sha256: sha256(bytes) };
}
