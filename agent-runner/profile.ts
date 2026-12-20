import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import type * as Schema from "@earendil-works/pi-schema";

export const roles = ["author", "reviewer", "capital", "portfolio"] as const;
export const generativePurposes = [...roles, "announcement_label"] as const;
export const classifierPurposes = ["support", "issues"] as const;
const baseSteps = ["author", "review", "capital_decide", "portfolio"] as const;
const steps = [...baseSteps, "announcement_label"] as const;
export type Stage = (typeof steps)[number];
export type Role = (typeof roles)[number];
export type GenerativePurpose = (typeof generativePurposes)[number];
export type ClassifierPurpose = (typeof classifierPurposes)[number];
const allLimits = [
  "model_calls", "run_seconds", "model_call_seconds", "capital_decision_attempts",
  "portfolio_analysis_calls", "portfolio_run_seconds",
] as const;

export const safeInt = (s: typeof Schema, minimum = Number.MIN_SAFE_INTEGER) =>
  s.int({ minimum, maximum: Number.MAX_SAFE_INTEGER });
const fields = <const K extends string, T>(keys: readonly K[], value: Schema.Schema<T>) =>
  Object.fromEntries(keys.map(key => [key, value])) as Record<K, Schema.Schema<T>>;

function classifierSchema(s: typeof Schema) {
  return s.obj({ provider: s.str({ pattern: "\\S" }), model: s.str({ pattern: "\\S" }) });
}

function roleSchema(s: typeof Schema) {
  return s.obj({
    provider: s.str({ pattern: "\\S" }), model: s.str({ pattern: "\\S" }),
    reasoning: s.oneOf(["off", "minimal", "low", "medium", "high", "xhigh", "max"]), max_tokens: safeInt(s, 1),
  });
}

function profileSchema(s: typeof Schema, hasLabelRole: boolean) {
  const role = roleSchema(s);
  const classifier = classifierSchema(s);
  return s.obj({
    roles: hasLabelRole ? s.obj(fields(generativePurposes, role)) : s.obj(fields(roles, role)),
    role_for: hasLabelRole
      ? s.obj({ ...fields(baseSteps, s.oneOf(roles)), announcement_label: s.lit("announcement_label") })
      : s.obj({ ...fields(baseSteps, s.oneOf(roles)), announcement_label: s.lit("author") }),
    classifiers: s.obj(fields(classifierPurposes, classifier)),
    limits: s.obj(fields(allLimits, safeInt(s, 1))),
    rationale: s.obj(fields(allLimits, s.str({ minLength: 1 }))),
  });
}

export type ModelConfig = Schema.Static<ReturnType<typeof roleSchema>>;
export type ClassifierConfig = Schema.Static<ReturnType<typeof classifierSchema>>;
export interface ProfileData {
  roles: Record<Role, ModelConfig> & { announcement_label?: ModelConfig };
  role_for: Record<(typeof baseSteps)[number], Role> & { announcement_label: GenerativePurpose };
  classifiers: Record<ClassifierPurpose, ClassifierConfig>;
  limits: Record<(typeof allLimits)[number], number>;
  rationale: Record<(typeof allLimits)[number], string>;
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

export async function readProfile(path: string, s: typeof Schema): Promise<Profile> {
  const bytes = await readFile(path);
  let raw: unknown;
  try {
    raw = JSON.parse(bytes.toString("utf8"));
  } catch (error) {
    throw new RunnerError(2, `Invalid profile /: ${(error as Error).message}`);
  }
  const record = typeof raw === "object" && raw !== null ? raw as Record<string, unknown> : null;
  // The standalone check also accepts legacy complete profiles, not just Python's frozen bytes.
  if (record && !("classifiers" in record)) {
    const shipped = new URL("../a_share_research/model_profile.json", import.meta.url);
    record.classifiers = JSON.parse(await readFile(shipped, "utf8")).classifiers;
  }
  const label = (record?.roles as Record<string, unknown> | undefined)?.announcement_label;
  const result = s.compile(profileSchema(s, label !== undefined)).validate(raw);
  if (!result.ok) {
    const { path: at, message } = result.errors[0];
    throw new RunnerError(2, `Invalid profile ${at || "/"}: ${message}`);
  }
  return { ...(result.value as ProfileData), sha256: sha256(bytes) };
}
