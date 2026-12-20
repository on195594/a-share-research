import type * as Schema from "@earendil-works/pi-schema";
import { RunnerError } from "./profile.ts";

/** Bind the shipped wording once, before entering Pi's turn hooks. Trailing `?` marks an optional slot. */
export function bindNotices<const K extends string>(s: typeof Schema, source: unknown, slots: Record<K, string[]>) {
  const keys = Object.keys(slots) as K[];
  const fields = Object.fromEntries(keys.map(key => [key, s.str({ pattern: "\\S" })]));
  const checked = s.compile(s.obj(fields)).validate(source);
  if (!checked.ok) throw new RunnerError(2, "Invalid runner notices");
  const texts = checked.value;
  const slot = /\{(\w+)\}/g;
  for (const key of keys) {
    const allowed = new Set(slots[key].map(spec => spec.replace(/\?$/, "")));
    const required = slots[key].filter(spec => !spec.endsWith("?"));
    const names = new Set(Array.from(texts[key].matchAll(slot), m => m[1]));
    if (/[{}]/.test(texts[key].replace(slot, "")) ||
        [...names].some(name => !allowed.has(name)) ||
        required.some(name => !names.has(name))) {
      throw new RunnerError(2, `Invalid notice slots: ${key}`);
    }
  }
  return (key: K, values: Record<string, number | string> = {}) =>
    texts[key].replace(slot, (_, name: string) => {
      if (!Object.hasOwn(values, name)) throw new RunnerError(2, `Missing notice value: ${name}`);
      return String(values[name]);
    });
}
