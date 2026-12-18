import { constants, realpathSync } from "node:fs";
import { access, mkdir, readFile, stat, writeFile } from "node:fs/promises";
import { basename, dirname, isAbsolute, relative, resolve, sep } from "node:path";
import type { AgentTool } from "@earendil-works/pi-agent-core";
import type { Pi } from "./runtime.ts";

export const FILE_TOOLS = new Set(["read", "grep", "edit", "write"]);

export class WorkspaceError extends Error {}

// Resolve through the nearest existing ancestor, so a path whose parents do not exist yet is judged
// by where it would land, not by its spelling.
function landing(path: string): string {
  const rest: string[] = [];
  let probe = path;
  for (;;) {
    try {
      return resolve(realpathSync(probe), ...rest);
    } catch {
      const parent = dirname(probe);
      if (parent === probe) throw new WorkspaceError(`路径 ${path} 无法解析`);
      rest.unshift(basename(probe));
      probe = parent;
    }
  }
}

function inside(rel: string): boolean {
  return rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel);
}

/** A role's file access: everything under its root may be read; only the listed paths may be written. */
export class Confinement {
  readonly root: string;
  readonly writable: readonly string[];
  constructor(root: string, writable: readonly string[] = []) {
    this.root = realpathSync(root);
    this.writable = writable;
  }

  private rel(path: string): string {
    const rel = relative(this.root, landing(resolve(this.root, path)));
    if (!inside(rel)) throw new WorkspaceError(`路径 ${path} 不在工作区内`);
    return rel.split(sep).join("/");
  }

  readable(path: string): string {
    this.rel(path);
    return resolve(this.root, path);
  }

  writableFile(path: string): string {
    const rel = this.rel(path);
    const ok = this.writable.some(w => w.endsWith("/") ? rel.startsWith(w) && rel.length > w.length : rel === w);
    if (!ok) throw new WorkspaceError(`只能写 ${this.writable.join("、")}，不能写 ${rel || "."}`);
    return resolve(this.root, path);
  }

  writableDir(path: string): string {
    const rel = this.rel(path);
    const ok = rel === "" || this.writable.some(w => w.endsWith("/") && (rel === w.slice(0, -1) || rel.startsWith(w)));
    if (!ok) throw new WorkspaceError(`不能在 ${rel} 下建目录`);
    return resolve(this.root, path);
  }

  /** Early, model-facing refusal for a tool call's path argument; the operations check again before any I/O. */
  check(tool: string, args: Record<string, unknown>): string | undefined {
    const raw = args.path;
    if (raw === undefined && tool === "grep") return undefined;
    if (typeof raw !== "string" || !raw) return "path 必填";
    if (raw.startsWith("~")) return `路径 ${raw} 不在工作区内`;
    const path = raw.replace(/^@/, "");
    try {
      if (tool === "edit" || tool === "write") this.writableFile(path);
      else this.readable(path);
    } catch (error) {
      if (error instanceof WorkspaceError) return error.message;
      throw error;
    }
    return undefined;
  }
}

/** pi's native file tools bound to one role's workspace; reviewers get read and grep only. */
export function workspaceTools(pi: Pi, confinement: Confinement, { write, recordRead }: {
  write: boolean; recordRead?: (source: string, page: number) => Promise<void>;
}): AgentTool[] {
  const { root } = confinement;
  const ca = pi.codingAgent;
  const tools = [
    ca.createReadTool(root, { operations: {
      readFile: async path => {
        const resolved = confinement.readable(path);
        const bytes = await readFile(resolved);
        const match = /^disclosures\/(D\d+)\/p(\d+)\.txt$/.exec(relative(root, resolved));
        if (match && recordRead) await recordRead(match[1], Number(match[2]));
        return bytes;
      },
      access: path => access(confinement.readable(path), constants.R_OK),
    } }),
    ca.createGrepTool(root, { operations: {
      isDirectory: async path => (await stat(confinement.readable(path))).isDirectory(),
    } }),
  ];
  if (write) {
    tools.push(
      ca.createEditTool(root, { operations: {
        readFile: path => readFile(confinement.writableFile(path)),
        writeFile: (path, content) => writeFile(confinement.writableFile(path), content, { encoding: "utf-8", mode: 0o600 }),
        access: path => access(confinement.writableFile(path), constants.R_OK | constants.W_OK),
      } }),
      ca.createWriteTool(root, { operations: {
        writeFile: (path, content) => writeFile(confinement.writableFile(path), content, { encoding: "utf-8", mode: 0o600 }),
        mkdir: dir => mkdir(confinement.writableDir(dir), { recursive: true, mode: 0o700 }).then(() => {}),
      } }),
    );
  }
  return tools as unknown as AgentTool[];
}
