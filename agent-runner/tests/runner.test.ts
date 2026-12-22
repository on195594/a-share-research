import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdirSync } from "node:fs";
import { copyFile, mkdir, mkdtemp, readdir, readFile, rm, stat, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { PassThrough } from "node:stream";
import { after, test } from "node:test";
import { setImmediate } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import type { StreamFn } from "@earendil-works/pi-agent-core";
import type { AssistantMessage, JsonObject, Message } from "@earendil-works/pi-ai";
import type * as Responses from "@earendil-works/pi-ai/api/openai-responses-shared";
import type { McpClient } from "@earendil-works/pi-mcp";
import type * as McpTesting from "@earendil-works/pi-mcp/testing";
import { ERROR_KINDS } from "../calls.ts";
import { runFast } from "../fast.ts";
import { runLabel } from "../label.ts";
import { withWorker } from "../main.ts";
import { bindNotices } from "../notices.ts";
import fastText from "../prompts/fast.json" with { type: "json" };
import researchText from "../prompts/research.json" with { type: "json" };
import { readProfile, sha256 } from "../profile.ts";
import type { Profile } from "../profile.ts";
import { RESEARCH_SAMPLING, runResearch } from "../research.ts";
import type { Classifier } from "../research.ts";
import { createRuntime, loadPi, resolveModels, resolveClassifiers } from "../runtime.ts";
import { Confinement } from "../workspace.ts";

const selected = JSON.parse(execFileSync(
  ".venv/bin/python",
  ["-c", "import json; from a_share_research.runner_process import resolve_pi_runtime; print(json.dumps(resolve_pi_runtime()._asdict()))"],
  { encoding: "utf8" },
));
process.env.PI_RUNTIME = selected.path;
process.env.PI_EXPECTED_VERSION = selected.version;
const pi = await loadPi();
const mcpTesting: typeof McpTesting = await import(pathToFileURL(join(dirname(pi.base), "pi-mcp/dist/testing/index.js")).href);
const dir = await mkdtemp(join(tmpdir(), "agent-runner-"));
after(() => rm(dir, { recursive: true, force: true }));
const profilePath = join(dir, "profile.json");
const config = { provider: "openai", model: "gpt-4o", reasoning: "medium", max_tokens: 4000 };
const capitalConfig = { ...config, model: "gpt-4.1", reasoning: "low" };
const limits = {
  model_calls: 30, run_seconds: 600, model_call_seconds: 10,
  capital_decision_attempts: 4, portfolio_analysis_calls: 6, portfolio_run_seconds: 300,
};
await writeFile(profilePath, JSON.stringify({
  roles: { author: config, reviewer: { ...config, model: "gpt-4o-mini" },
    capital: capitalConfig,
    portfolio: { ...config, model: "gpt-4.1-mini", reasoning: "low", max_tokens: 1600 } },
  role_for: { author: "author", review: "reviewer", capital_decide: "capital", portfolio: "portfolio", announcement_label: "author" },
  classifiers: Object.fromEntries(["support", "issues"].map(key => [key, { provider: "openai", model: "gpt-6-luna" }])),
  limits, rationale: Object.fromEntries(Object.keys(limits).map(key => [key, "test limit"])),
}));
const profile = await readProfile(profilePath, pi.schema);
const runtime = await createRuntime({ ...pi, agentDir: dir });
const models = await resolveModels(pi, runtime, profile);
const defaultClassifiers = await resolveClassifiers(pi, runtime, profile, { checkAuth: false });
after(() => runtime.settleCredentialWrites());
const usage = { input: 7, output: 3, totalTokens: 10, cacheRead: 0, cacheWrite: 0,
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } };
const controls = ["submit", "review_submit", "classify_result", "record_call", "record_read"];
const evidence = ["calculate", "macro", "peers"];
const fileTools = ["edit", "grep", "read", "write"];
const authorWritable = ["notes/", "report.md", "decision.json"];
function workspaceDirs(name: string) {
  const root = join(dir, name);
  for (const role of ["author", "review"]) mkdirSync(join(root, role), { recursive: true, mode: 0o700 });
  return { author: join(root, "author"), review: join(root, "review"), author_writable: authorWritable };
}
const researchTools = {
  stage_tools: {
    author: { evidence, submit: "submit" },
    review: { evidence: [], submit: "review_submit" },
  },
  workspace: workspaceDirs("workspace-shared"),
};
const fullAuthor = [...evidence, ...fileTools, "submit"].sort();
const fullReview = ["grep", "read", "review_submit"];
const unusedClassifier: Classifier = {
  classify: async () => { throw Error("Unexpected classifier request"); },
};
const review = { status: "review",
  system_prompt: "reviewer instructions", prompt: "review material program value" };
const checkRejected = {
  status: "rejected", stage: "check",
  problems: [{ where: "summary", problem: "数字找不到", type: "citation_calculation" }],
  pending_issues: [], program_valuation: null,
};
const reviewRejected = {
  status: "rejected", stage: "review",
  problems: [{ id: "R1", where: "answer[0]", problem: "resolve this issue", type: "question" }],
  program_valuation: { rule: "valuation-v2", hurdle_price: 120 },
};
const done = { status: "complete", problems: [] };
const fatalFailed = { status: "failed", problems: [{ where: "sources", type: "source_input", problem: "hash conflict" }] };
const rejected = { error: "field rejected" };

interface Request { model: string; messages: Message[]; tools: string[] }
type Call = string | { name: string; args: JsonObject };
type Turn = Call[] | { text: string } | { truncated: string[] | string; model?: string }
  | { error: string } | { waitForAbort: true };

function fakeStream(turns: Turn[], requests: Request[]): StreamFn {
  return (model, context, options) => {
    const turn = turns[requests.length];
    requests.push({ model: model.id, messages: structuredClone(context.messages),
      tools: pi.ai.getCurrentTools(context.messages).map(t => t.name).sort() });
    if (!turn) throw Error("Unexpected extra model request");
    const error = "error" in turn ? turn.error : undefined;
    const stopReason = "truncated" in turn ? "length" : Array.isArray(turn) ? "toolUse" : error === undefined ? "stop" : "error";
    const content = "truncated" in turn ? turn.truncated : Array.isArray(turn) ? turn : "text" in turn ? turn.text : [];
    const message: AssistantMessage = { ...pi.ai.fauxAssistantMessage(Array.isArray(content)
      ? content.map((call, i) => typeof call === "string"
        ? pi.ai.fauxToolCall(call, {}, { id: `c${requests.length}-${i}` })
        : pi.ai.fauxToolCall(call.name, call.args, { id: `c${requests.length}-${i}` }))
      : content, { stopReason, errorMessage: error }),
      api: model.api, provider: model.provider, model: ("truncated" in turn && turn.model) || model.id, usage };
    const events = pi.ai.createAssistantMessageEventStream();
    if ("waitForAbort" in turn) {
      options!.signal!.addEventListener("abort", () => events.push({ type: "error", reason: "aborted",
        error: { ...message, stopReason: "aborted" } }), { once: true });
    } else if (stopReason === "error") {
      events.push({ type: "error", reason: stopReason, error: message });
    } else {
      events.push({ type: "done", reason: stopReason, message });
    }
    return events;
  };
}

type WorkerOptions = {
  auditError?: boolean; budget?: number; remainingMs?: number; memory?: boolean; context?: JsonObject;
  profile?: Profile; toolNames?: string[]; classifier?: Classifier;
};

type RpcRequest = { id?: number; method: string; params?: any };
const discovery = { supportedVersions: ["2026-07-28"], capabilities: { tools: {}, resources: {} } };

async function overPipe<T>(respond: (request: RpcRequest) => Promise<object | undefined>,
                           work: (client: McpClient) => Promise<T>, events: string[]): Promise<T> {
  const input = new PassThrough(), output = new PassThrough();
  const server = (async () => {
    for await (const line of createInterface({ input: output })) {
      const response = await respond(JSON.parse(line));
      if (response) input.write(JSON.stringify(response) + "\n");
    }
    events.push("closed");
  })();
  let value!: T;
  try {
    await withWorker(pi, input, output, async client => { value = await work(client); }, 60_000);
  } finally {
    await server;
  }
  return value;
}

let sessionSeq = 0;

interface MockMcpOptions {
  context: object;
  toolNames: string[];
  contextUri?: string;
  recordContextRead?: boolean;
  events?: string[];
  onModelError?: (params: any) => void;
  onToolCall: (name: string, args: JsonObject) => object | Promise<object>;
}

function mockMcpResponder({
  context, toolNames, contextUri, recordContextRead = false, events, onModelError, onToolCall,
}: MockMcpOptions) {
  return async ({ id, method, params }: RpcRequest) => {
    if (id === undefined) return;
    let result: object;
    if (method === "server/discover") {
      result = discovery;
    } else if (method === "resources/read") {
      if (contextUri) assert.equal(params.uri, contextUri);
      if (recordContextRead) events?.push(params.uri);
      result = { contents: [{ uri: params.uri, text: JSON.stringify(context) }] };
    } else if (method === "tools/list") {
      result = { tools: toolNames.map(name => ({
        name, description: name, inputSchema: { type: "object", properties: {}, additionalProperties: false },
      })) };
    } else if (method === "research/model_error" && onModelError) {
      onModelError(params);
      result = {};
    } else {
      assert.equal(method, "tools/call");
      const data = await onToolCall(params.name, params.arguments);
      result = { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data, isError: "error" in data };
    }
    return { jsonrpc: "2.0" as const, id, result };
  };
}

function worker(turns: Turn[], reply: (name: string, args: JsonObject) => object | Promise<object>,
                options: WorkerOptions = {}) {
  const events: string[] = [], requests: Request[] = [], audits: JsonObject[] = [];
  const modelErrors: JsonObject[] = [];
  const sessionDir = join(dir, `sessions-${++sessionSeq}`);
  const workspace = workspaceDirs(`workspace-${sessionSeq}`);
  const respond = mockMcpResponder({
    contextUri: "research://run/context",
    context: { run_id: 1,
      system_prompt: "author instructions", prompt: "initial question initial material",
      remaining_ms: options.remainingMs ?? 600_000, effective_model_call_limit: options.budget ?? 30,
      profile_sha256: (options.profile ?? profile).sha256, ...researchTools, workspace, ...options.context },
    toolNames: options.toolNames ?? [...controls, ...evidence],
    onModelError: params => {
      modelErrors.push({ kind: params.kind });
      events.push("research/model_error");
    },
    onToolCall: async (name, args) => {
      events.push(name);
      if (name === "record_call") {
        await setImmediate();
        audits.push(args);
        events.push("audit settled");
        return options.auditError ? rejected : { call_id: audits.length };
      }
      return reply(name, args);
    },
  });
  const research = async (client: McpClient) => {
    const frozen = options.profile ?? profile;
    const classifiers = await resolveClassifiers(pi, runtime, frozen, { checkAuth: false });
    return runResearch(client, pi, models, frozen, fakeStream(turns, requests), options.classifier ?? unusedClassifier,
      1, sessionDir, classifiers);
  };
  async function inMemory() {
    const pair = mcpTesting.createInMemoryTransportPair();
    let closed = false;
    let queue = Promise.resolve();
    pair.server.onMessage(message => {
      queue = queue.then(async () => {
        const response = await respond(message as Parameters<typeof respond>[0]);
        if (response && !closed) await pair.server.send(response);
      });
    });
    pair.server.onClose(() => { closed = true; events.push("closed"); });
    await pair.server.start();
    const client = new pi.mcp.McpClient({ name: "a-share-agent-runner", version: "0.1.0", protocol: "2026-07-28",
      requestTimeoutMs: 60_000 });
    await client.connect(pair.client);
    try {
      return await research(client);
    } finally {
      await client.close();
      await queue;
    }
  }
  return { events, requests, audits, modelErrors, sessionDir, workspace, run: options.memory ? inMemory : () => overPipe(respond, research, events) };
}

test("the profile schema accepts the shipped profile and rejects unsafe or undeclared values", async () => {
  const shipped = await readProfile("a_share_research/model_profile.json", pi.schema);
  assert.ok(shipped.rationale.model_calls);
  assert.deepEqual(Object.keys(shipped.limits).sort(),
    ["capital_decision_attempts", "model_call_seconds", "model_calls",
      "portfolio_analysis_calls", "portfolio_run_seconds", "run_seconds"]);
  assert.deepEqual(Object.keys(shipped.role_for).sort(), ["announcement_label", "author", "capital_decide", "portfolio", "review"]);
  const base = JSON.parse(await readFile(profilePath, "utf8"));
  const variant = join(dir, "variant.json");
  const read = async (edit: (p: any) => void) => {
    const copy = structuredClone(base);
    edit(copy);
    await writeFile(variant, JSON.stringify(copy));
    try {
      return await readProfile(variant, pi.schema);
    } finally {
      await rm(variant);
    }
  };
  const withOverrides = await read((p: any) => {
    p.roles.announcement_label = { ...config, model: "gpt-4.1-mini", reasoning: "low", max_tokens: 8000 };
    p.role_for.announcement_label = "announcement_label";
    p.classifiers = {
      support: { provider: "openai", model: "gpt-6-luna" },
      issues: { provider: "openai", model: "gpt-6-luna" },
    };
  });
  assert.equal(withOverrides.role_for.announcement_label, "announcement_label");
  assert.equal(withOverrides.roles.announcement_label?.model, "gpt-4.1-mini");
  for (const edit of [
    (p: any) => { p.limits.model_calls = Number.MAX_SAFE_INTEGER + 1; },
    (p: any) => { p.limits.model_calls = 0; },
    (p: any) => { p.limits.fetch_calls = 10; },
    (p: any) => { p.roles.author.max_tokens = 1.5; },
    (p: any) => { p.roles.reviewer.reasoning = "extreme"; },
    (p: any) => { delete p.roles.portfolio; },
    (p: any) => { p.roles.announcement_label = { ...config }; },
    (p: any) => { p.role_for.announcement_label = "announcement_label"; },
    (p: any) => { p.roles.announcement_label = { ...config }; p.role_for.announcement_label = "announcement_label"; p.role_for.author = "announcement_label"; },
    (p: any) => { p.role_for.review = "owner"; },
    (p: any) => { p.role_for.announcement_label = "capital"; },
    (p: any) => { p.roles.author.model = " "; },
    (p: any) => { p.role_for.explore = "author"; },
    (p: any) => { p.classifiers = null; },
    (p: any) => { delete p.classifiers; },
    (p: any) => { p.classifiers = {}; },
    (p: any) => { p.classifiers = { support: { provider: "openai", model: "gpt-6-luna" } }; },
    (p: any) => {
      p.classifiers = {
        support: { provider: "openai", model: "gpt-6-luna", reasoning: "low" },
        issues: { provider: "openai", model: "gpt-6-luna" },
      };
    },
    (p: any) => {
      p.classifiers = {
        support: { provider: "openai", model: "gpt-6-luna" },
        issues: { provider: "openai", model: "gpt-6-luna", max_tokens: 1024 },
      };
    },
    (p: any) => {
      p.classifiers = {
        support: { provider: "", model: "gpt-6-luna" },
        issues: { provider: "openai", model: "gpt-6-luna" },
      };
    },
    (p: any) => { p.rationale = { ...p.rationale, model_calls: "" }; },
    (p: any) => { delete p.rationale; },
    (p: any) => { delete p.rationale.model_calls; },
    (p: any) => { p.rationale.unknown_limit = "undeclared"; },
    (p: any) => { p.extra = true; },
  ]) await assert.rejects(read(edit), { code: 2, message: /^Invalid profile \// });
});

test("single author session handles submit, mechanical rejection, continued review rejection, and final approval", async () => {
  let reviews = 0;
  let submits = 0;
  const w = worker([
    ["peers", "submit"],               // author turn 1: evidence + submit with an invalid argument (tool error)
    ["submit", "macro"],               // author turn 2: mechanical rejection (trailing macro blocked)
    ["submit", "macro"],               // author turn 3: passes -> review #1 (trailing macro blocked by triedSubmission)
    ["review_submit"],                 // reviewer #1: rejects
    ["calculate", "submit"],           // author turn 4: resubmits in same session -> review #2
    ["review_submit"],                 // reviewer #2 turn 1: format error (self-corrects)
    ["review_submit"],                 // reviewer #2 turn 2: approves
  ], name => {
    if (name === "submit") return [rejected, checkRejected, review, review][submits++];
    if (name === "review_submit") return [reviewRejected, rejected, done][reviews++];
    return { result: "author-only tool output" };
  }, { memory: true });

  const outcome = await w.run();
  assert.deepEqual(outcome, { status: "complete" });

  assert.deepEqual(w.requests.map(r => r.tools), [
    fullAuthor, fullAuthor, fullAuthor, fullReview, fullAuthor, fullReview, fullReview,
  ]);
  assert.deepEqual(w.audits.map(a => a.step), ["author", "author", "author", "review", "author", "review", "review"]);
  assert.deepEqual(w.requests.map(r => r.model), w.audits.map(a => a.step === "review" ? "gpt-4o-mini" : "gpt-4o"));

  // Author turns stay in one continuous session with an unbroken prefix and zero tool stripping.
  assert.deepEqual(w.requests[1].messages.slice(0, w.requests[0].messages.length), w.requests[0].messages);
  assert.deepEqual(w.requests[2].messages.slice(0, w.requests[1].messages.length), w.requests[1].messages);
  assert.deepEqual(w.requests[4].messages.slice(0, w.requests[2].messages.length), w.requests[2].messages);

  // Author turn 3 saw the mechanical rejection AND blocked trailing macro; turn 4 saw reviewer rejection AND blocked trailing macro.
  assert.match(JSON.stringify(w.requests[2].messages.at(-2)), /数字找不到/);
  assert.ok(JSON.stringify(w.requests[2].messages.at(-1)).includes(researchText.closed));
  assert.match(JSON.stringify(w.requests[4].messages.at(-2)), /resolve this issue/);
  assert.ok(JSON.stringify(w.requests[4].messages.at(-1)).includes(researchText.closed));

  // The first round starts the reviewer session with zero author history; the second continues it,
  // so the reviewer keeps its own decision and the material prefix.
  const first = w.requests[3].messages;
  assert.deepEqual(first.map(m => m.role), ["system", "user"]);
  assert.equal(first[0].role === "system" && first[0].content, review.system_prompt);
  assert.deepEqual(first[1].content, [{ type: "text", text: review.prompt }]);
  const second = w.requests[5].messages;
  assert.deepEqual(second.slice(0, first.length), first);
  assert.deepEqual(second.slice(first.length).map(m => m.role), ["assistant", "toolResult", "user"]);
  assert.deepEqual(second.at(-1)!.content, [{ type: "text", text: review.prompt }]);
  assert.doesNotMatch(JSON.stringify(second), /author-only tool output|initial material|author instructions/);
  assert.equal(auditedSessionId(w.audits[3]), auditedSessionId(w.audits[5]));
  // Reviewer turn 2 (index 6) saw its own format error and corrected it within the second reviewer session.
  const reviewCorrection = w.requests[6].messages.slice(w.requests[5].messages.length + 1);
  assert.deepEqual(reviewCorrection.map(m => m.role), ["toolResult"]);
  assert.match(JSON.stringify(reviewCorrection[0].content), /field rejected/);

  assert.deepEqual(w.events.filter(x => !["record_call", "audit settled"].includes(x)), [
    "peers", "submit", "submit", "submit",
    "review_submit", "calculate", "submit", "review_submit", "review_submit", "closed",
  ]);
});

test("file tools stay inside each role's workspace and a batch closes after submit", async () => {
  const write = (path: string, content: string): Call => ({ name: "write", args: { path, content } });
  const read = (path: string): Call => ({ name: "read", args: { path } });
  const w = worker([
    [write("notes/plan.md", "先查三季报"), write("report.md", "v1"), read("../review/submission/report.md"),
      write("company.md", "改证据"), "submit", write("report.md", "late"), "peers",
      { name: "edit", args: { path: "report.md", edits: [{ oldText: "v1", newText: "late" }] } }, "submit"],
    ["submit"],
    [read("../author/notes/plan.md"), read("company.md"), "review_submit"],
    ["review_submit"],
  ], name => name === "submit" ? (w.events.filter(e => e === "submit").length === 1 ? checkRejected : review)
    : name === "review_submit" && w.events.filter(e => e === "review_submit").length === 1 ? rejected : done,
  { memory: true });
  await writeFile(join(w.workspace.author, "company.md"), "公司概况");
  await writeFile(join(w.workspace.review, "company.md"), "公司概况");
  assert.deepEqual(await w.run(), { status: "complete" });

  assert.equal(await readFile(join(w.workspace.author, "notes/plan.md"), "utf8"), "先查三季报");
  assert.equal((await stat(join(w.workspace.author, "notes/plan.md"))).mode & 0o777, 0o600);
  assert.equal(await readFile(join(w.workspace.author, "report.md"), "utf8"), "v1");
  assert.equal(await readFile(join(w.workspace.author, "company.md"), "utf8"), "公司概况");
  const results = (request: Request) => request.messages.slice(request.messages.findLastIndex(m => m.role === "assistant") + 1)
    .map(m => m.role === "toolResult" ? [m.toolName, m.isError, JSON.stringify(m.content)] : null);
  const author = results(w.requests[1]);
  assert.deepEqual(author.map(r => r && r.slice(0, 2)), [
    ["write", false], ["write", false], ["read", true], ["write", true], ["submit", false], ["write", true], ["peers", true],
    ["edit", true], ["submit", true]]);
  assert.match(author[2]![2] as string, /不在工作区内/);
  assert.match(author[3]![2] as string, /只能写/);
  assert.ok((author[5]![2] as string).includes(researchText.closed));
  const reviewer = results(w.requests[3]);
  assert.deepEqual(reviewer.map(r => r && r.slice(0, 2)), [["read", true], ["read", false], ["review_submit", true]]);
  assert.match(reviewer[0]![2] as string, /不在工作区内/);
  assert.match(reviewer[1]![2] as string, /公司概况/);
  // The reviewer has no write tool and cannot read the author's notes.
  assert.deepEqual(w.requests[2].tools, fullReview);
  assert.deepEqual(w.events.filter(x => !["record_call", "audit settled"].includes(x)),
    ["submit", "submit", "review_submit", "review_submit", "closed"]);
});

test("only files opened by the author are reported, and final rejection ends the run", async () => {
  const read = { name: "read", args: { path: "disclosures/D2/p003.txt" } };
  const reads: JsonObject[] = [];
  const w = worker([[read, "submit"], [read, "review_submit", "review_submit"]], (name, args) => {
    if (name === "record_read") {
      reads.push(args);
      return { ok: true };
    }
    return name === "submit" ? review : { status: "failed", problems: [{ category: "basis" }] };
  }, { memory: true });
  for (const base of [w.workspace.author, w.workspace.review]) {
    await mkdir(join(base, "disclosures/D2"), { recursive: true });
    await writeFile(join(base, read.args.path), "L1: fact");
  }
  assert.deepEqual(await w.run(), { status: "failed" });
  assert.deepEqual(reads, [{ path: "disclosures/D2/p003.txt" }]);
  assert.equal(w.events.filter(e => e === "review_submit").length, 1);
});

test("workspace confinement refuses escapes, links and writes outside the writable list", async () => {
  const root = join(dir, "confine");
  await mkdir(join(root, "author/notes"), { recursive: true });
  await mkdir(join(root, "review"), { recursive: true });
  await writeFile(join(root, "author/company.md"), "x");
  await writeFile(join(root, "review/secret.md"), "x");
  await symlink(join(root, "review"), join(root, "author/notes/link"));
  const author = new Confinement(join(root, "author"), authorWritable);
  const refused = (tool: string, args: JsonObject) => author.check(tool, args);
  assert.equal(refused("read", { path: "company.md" }), undefined);
  assert.equal(refused("read", { path: join(root, "author/company.md") }), undefined);
  assert.equal(refused("write", { path: "notes/new/deep.md" }), undefined);
  assert.equal(refused("edit", { path: "report.md" }), undefined);
  assert.equal(refused("grep", {}), undefined);
  for (const [tool, args, reason] of [
    ["read", { path: "../review/secret.md" }, /不在工作区内/],
    ["read", { path: join(root, "review/secret.md") }, /不在工作区内/],
    ["read", { path: "/etc/passwd" }, /不在工作区内/],
    ["read", { path: "~/.ssh/id_ed25519" }, /不在工作区内/],
    ["read", { path: "notes/link/secret.md" }, /不在工作区内/],
    ["grep", { path: ".." }, /不在工作区内/],
    ["grep", { path: "notes/link" }, /不在工作区内/],
    ["write", { path: "company.md" }, /只能写/],
    ["write", { path: "notes" }, /只能写/],
    ["write", { path: "notes/../company.md" }, /只能写/],
    ["write", { path: "evidence/new/x.md" }, /只能写/],
    ["write", { path: "../outside/new/x.md" }, /不在工作区内/],
    ["write", { path: "notes/link/x.md" }, /不在工作区内/],
    ["edit", { path: "../review/secret.md" }, /不在工作区内/],
    ["write", {}, /path 必填/],
  ] as const) assert.match(refused(tool, args as JsonObject) ?? "", reason, `${tool} ${JSON.stringify(args)}`);
  // The I/O operations check again, so a path that skipped the early check cannot land outside either.
  assert.throws(() => author.writableFile("notes/link/x.md"), /不在工作区内/);
  assert.throws(() => author.readable("../review/secret.md"), /不在工作区内/);
  const reviewer = new Confinement(join(root, "review"));
  assert.match(reviewer.check("write", { path: "secret.md" }) ?? "", /只能写/);
});

test("classify receipts route by purpose, audit actual identity, and reject unresolvable classifiers before inference", async () => {
  const supportContext = { state: { sentence: "s" }, questions: { c0: { type: "bool", question: "supported?" } } };
  const issuesContext = { state: { report: "r" }, questions: { i0_category: { type: "choice", question: "category?" } } };
  const supportReceipt = { status: "classify", purpose: "support", requests: [{ context: supportContext }] };
  const issuesReceipt = { status: "classify", purpose: "issues", requests: [{ context: issuesContext }] };
  const support = { provider: "openai", model: "gpt-6-luna" };
  const issues = { provider: "openrouter", model: "~liquid/d1-latest" };
  const classifiedProfile = { ...profile, classifiers: { support, issues } };
  const seen: Array<{ model: string; context: JsonObject }> = [];
  const classifier: Classifier = {
    classify: async (model, context) => {
      seen.push({ model: model.id, context: context as unknown as JsonObject });
      if (model.id === issues.model) throw Error("vendor detail");
      return { ...support, stopReason: "stop", answers: { c0: { type: "bool", probability: 0.9 } }, usage: { input: 3 } } as never;
    },
  };
  const back: JsonObject[] = [];
  let submits = 0, reviews = 0;
  const w = worker([["submit"], ["review_submit"]], (name, args) => {
    if (name === "classify_result") {
      back.push(args);
      return back.length === 1 ? review : done;
    }
    if (name === "submit") return submits++ ? review : supportReceipt;
    return reviews++ ? done : issuesReceipt;
  }, { classifier, profile: classifiedProfile, memory: true });
  assert.deepEqual(await w.run(), { status: "complete" });
  assert.deepEqual(seen, [
    { model: support.model, context: supportContext },
    { model: issues.model, context: issuesContext },
  ]);
  const [ok, failed] = back.map(b => (b.results as JsonObject[])[0]);
  assert.deepEqual([ok.answers, ok.stop_reason, ok.usage], [
    { c0: { type: "bool", probability: 0.9 } }, "stop", { input: 3 },
  ]);
  const runtimeIdentity = { pi_version: pi.version, node_version: process.version, model_source: "catalog", extension: null };
  for (const [receipt, model, context, actual] of [
    [ok, support, supportContext, support], [failed, issues, issuesContext, null],
  ] as const) {
    const { request_started_at, questions_sha256, ...identity } = receipt.identity as JsonObject;
    assert.ok(Number.isFinite(Date.parse(String(request_started_at))));
    assert.equal(questions_sha256, sha256(JSON.stringify(context.questions)));
    assert.deepEqual(identity, { ...model, requested: model, actual, ...runtimeIdentity });
  }
  assert.deepEqual([failed.answers, failed.stop_reason, failed.error], [null, "error", "classifier request failed"]);
  assert.doesNotMatch(JSON.stringify(back), /vendor detail/);
  // Classifier calls are not model turns: two audited calls for two turns.
  assert.deepEqual(w.audits.map(a => a.step), ["author", "review"]);
  assert.deepEqual(w.events.filter(x => !["record_call", "audit settled"].includes(x)),
    ["submit", "classify_result", "review_submit", "classify_result", "closed"]);

  for (const purpose of ["support", "issues"] as const) {
    const classifiers = { support, issues, [purpose]: { ...support, model: "missing" } };
    const missing = worker([["submit"]], () => supportReceipt, { profile: { ...profile, classifiers }, memory: true });
    await assert.rejects(missing.run, { code: 2, message: new RegExp(`Cannot resolve ${purpose} classifier`) });
    assert.equal(missing.requests.length, 0);
  }
});

test("source_input failure terminates immediately without waking review", async () => {
  const w = worker([["submit", "macro"]], () => fatalFailed, { memory: true });
  const outcome = await w.run();
  assert.deepEqual(outcome, { status: "failed" });
  assert.equal(w.requests.length, 1);
  assert.deepEqual(w.events.filter(x => !["record_call", "audit settled"].includes(x)), ["submit", "closed"]);
});

test("budget exhaustion ends with budget_exhausted and never fires another model request", async () => {
  // 1. Review rejection leaves 0 calls left -> returns budget_exhausted cleanly without a 3rd model call.
  const afterReview = worker([["submit"], ["review_submit"]], name =>
    name === "submit" ? review : reviewRejected, { budget: 2, memory: true });
  assert.deepEqual(await afterReview.run(), { status: "budget_exhausted" });
  assert.equal(afterReview.requests.length, 2);
  assert.deepEqual(afterReview.audits.map(a => a.step), ["author", "review"]);

  // 2. Mechanical rejection leaves 0 calls left -> returns budget_exhausted cleanly without a 2nd model call.
  const afterCheck = worker([["submit"]], () => checkRejected, { budget: 1, memory: true });
  assert.deepEqual(await afterCheck.run(), { status: "budget_exhausted" });
  assert.equal(afterCheck.requests.length, 1);

  // 3. Exhausting calls on evidence tools after a prior rejection ends cleanly in finishTurn with zero extra calls.
  const afterEvidence = worker([["submit"], ["macro"]], name =>
    name === "submit" ? checkRejected : { result: "ok" }, { budget: 2, memory: true });
  assert.deepEqual(await afterEvidence.run(), { status: "budget_exhausted" });
  assert.equal(afterEvidence.requests.length, 2);

  // 4. Exhausting calls with no submitted draft raises RunnerError(4, "budget_exhausted") with zero extra calls.
  const noDraft = worker([["peers"], ["macro"]], () => ({ result: "ok" }), { budget: 2, memory: true });
  await assert.rejects(noDraft.run, { code: 4, message: "budget_exhausted" });
  assert.equal(noDraft.requests.length, 2);

  // 5. Draft passing mechanical check with no budget for required review raises RunnerError(4, "budget_exhausted").
  const noReviewBudget = worker([["submit"]], () => review, { budget: 1, memory: true });
  await assert.rejects(noReviewBudget.run, { code: 4, message: "budget_exhausted" });
  assert.equal(noReviewBudget.requests.length, 1);
});

test("timeout abort stops immediately and does not enter the next turn", async () => {
  // 1. Mid-stream run deadline aborts the active model and records final usage.
  const midStream = worker([{ waitForAbort: true }], () => done, { remainingMs: 80 });
  await assert.rejects(midStream.run, { code: 3, message: "timeout" });
  assert.equal(midStream.audits[0].stop_reason, "aborted");
  assert.equal(midStream.requests.length, 1);
  assert.deepEqual(midStream.audits[0].usage, usage);
  assert.deepEqual(midStream.events, ["record_call", "audit settled", "closed"]);

  // 2. Deadline firing during a slow evidence tool never enters turn 2 (even when another turn exists).
  const duringTool = worker([["peers"], ["submit"]], async () => {
    await new Promise(resolve => setTimeout(resolve, 120));
    return { result: "slow" };
  }, { remainingMs: 40, memory: true });
  await assert.rejects(duringTool.run, { code: 4, message: "budget_exhausted" });
  assert.equal(duringTool.requests.length, 1);

  // 3. Deadline firing during a slow evidence tool after an earlier rejection returns budget_exhausted with no turn 3.
  let slowCall = 0;
  const afterRejectSlow = worker([["submit"], ["peers"], ["submit"]], async name => {
    if (name === "submit") return checkRejected;
    slowCall++;
    await new Promise(resolve => setTimeout(resolve, 120));
    return { result: "slow" };
  }, { remainingMs: 60, memory: true });
  assert.deepEqual(await afterRejectSlow.run(), { status: "budget_exhausted" });
  assert.equal(slowCall, 1);
  assert.equal(afterRejectSlow.requests.length, 2);
});

test("runner notices accept only their declared slots and substitute literal values once", () => {
  const slots = { hint: ["submit", "calls?", "seconds?"] };
  const notice = bindNotices(pi.schema, { hint: "{submit} / {calls}" }, slots);
  assert.equal(notice("hint", { submit: "$&{calls}", calls: 2 }), "$&{calls} / 2");
  assert.throws(() => notice("hint", { submit: "submit" }), { code: 2 });
  const minimal = bindNotices(pi.schema, { hint: "立即用 {submit} 提交" }, slots);
  assert.equal(minimal("hint", { submit: "send_draft" }), "立即用 send_draft 提交");
  for (const bad of [{}, { hint: " " }, { hint: "{calls}" }, { hint: "{calls}{submit}{other}" },
    { hint: "{submit?}" }, { hint: "{calls}{submit}", extra: "unused" }]) {
    assert.throws(() => bindNotices(pi.schema, bad, slots), { code: 2 });
  }
});

test("wrap-up reminder injects plain text at <=4 calls or <=180s without stripping tools", async t => {
  t.mock.method(performance, "now", () => 1000);
  const wrapUp = (calls: number, seconds: number) => researchText.wrapUp
    .replaceAll("{calls}", String(calls)).replaceAll("{seconds}", String(seconds)).replaceAll("{submit}", "submit");
  // Plenty of budget (budget=10, remainingMs=600_000): no wrap-up reminder injected.
  const ample = worker([["peers"], ["submit"], ["review_submit"]], name =>
    name === "submit" ? review : name === "review_submit" ? done : { result: "ok" },
    { budget: 10, remainingMs: 600_000, memory: true });
  assert.deepEqual(await ample.run(), { status: "complete" });
  assert.equal(ample.requests[1].messages.at(-1)!.role, "toolResult");
  assert.deepEqual(ample.requests[1].tools, fullAuthor);

  // Low calls (budget=5 -> after turn 1, callsLeft=4 <= 4): reminder injected, all tools retained.
  const lowCalls = worker([["peers"], ["submit"], ["review_submit"]], name =>
    name === "submit" ? review : name === "review_submit" ? done : { result: "ok" },
    { budget: 5, remainingMs: 600_000, memory: true });
  assert.deepEqual(await lowCalls.run(), { status: "complete" });
  const reminderMsg = lowCalls.requests[1].messages.at(-1)!;
  assert.equal(reminderMsg.role, "user");
  assert.equal(reminderMsg.content, wrapUp(4, 600));
  assert.deepEqual(lowCalls.requests[1].tools, fullAuthor);

  // Low remaining time (remainingMs=120_000 <= 180_000, high callsLeft): reminder injected, all tools retained.
  const lowTime = worker([["peers"], ["submit"], ["review_submit"]], name =>
    name === "submit" ? review : name === "review_submit" ? done : { result: "ok" },
    { budget: 20, remainingMs: 120_000, memory: true });
  assert.deepEqual(await lowTime.run(), { status: "complete" });
  assert.equal(lowTime.requests[1].messages.at(-1)!.content, wrapUp(19, 120));
  assert.deepEqual(lowTime.requests[1].tools, fullAuthor);
});

test("reviewer self-corrects multiple format errors within total budget and stops cleanly when exhausted", async () => {
  let decisions = 0;
  const recovered = worker([["submit"], ["review_submit"], ["review_submit"], ["review_submit"]], name =>
    name === "submit" ? review : [rejected, rejected, done][decisions++], { budget: 6, memory: true });
  assert.deepEqual(await recovered.run(), { status: "complete" });
  assert.deepEqual(recovered.audits.map(a => a.step), ["author", "review", "review", "review"]);

  const exhausted = worker([["submit"], ["review_submit"], ["review_submit"]], name =>
    name === "submit" ? review : rejected, { budget: 3, memory: true });
  assert.deepEqual(await exhausted.run(), { status: "budget_exhausted" });
  assert.equal(exhausted.requests.length, 3);
  assert.deepEqual(exhausted.audits.map(a => a.step), ["author", "review", "review"]);
});

test("worker-advertised tool names drive author and review tools and malformed context is rejected", async () => {
  const toolNames = ["fetch_fact", "compute_fact", "send_draft", "decide", "record_call", "classify_result"];
  const stage_tools = {
    author: { evidence: ["fetch_fact", "compute_fact"], submit: "send_draft" },
    review: { evidence: ["compute_fact"], submit: "decide" },
  };
  let sent = 0;
  const w = worker([["fetch_fact", "send_draft"], ["compute_fact", "send_draft"], ["compute_fact", "decide"]], name => {
    if (name === "send_draft") return sent++ ? review : checkRejected;
    if (name === "decide") return done;
    return { result: "ok" };
  }, { toolNames, context: { stage_tools }, memory: true });
  assert.deepEqual(await w.run(), { status: "complete" });
  const author = ["compute_fact", "fetch_fact", "send_draft", ...fileTools].sort();
  assert.deepEqual(w.requests.map(r => r.tools), [author, author, ["compute_fact", "decide", "grep", "read"]]);
  for (const request of w.requests) {
    for (const tool of pi.ai.getCurrentTools(request.messages)) {
      if (toolNames.includes(tool.name)) assert.deepEqual(tool.constrainedSampling, RESEARCH_SAMPLING);
    }
  }

  const nudged = worker([{ text: "draft" }, ["send_draft"], { text: "opinion" }, ["decide"]],
    name => name === "send_draft" ? review : done, { toolNames, context: { stage_tools }, memory: true });
  assert.deepEqual(await nudged.run(), { status: "complete" });
  assert.equal(nudged.requests[1].messages.at(-1)!.content, researchText.submit.replaceAll("{submit}", "send_draft"));
  assert.equal(nudged.requests[3].messages.at(-1)!.content, researchText.submit.replaceAll("{submit}", "decide"));

  const invalid: JsonObject[] = [
    { stage_tools: { ...researchTools.stage_tools, author: { evidence: [], submit: 42 } } },
    { workspace: { ...researchTools.workspace, author_writable: "report.md" } },
    { system_prompt: "" },
    { run_id: 2 },
    { profile_sha256: "unexpected" },
  ];
  for (const context of invalid) {
    const bad = worker([], () => done, { context, memory: true });
    await assert.rejects(bad.run, { code: 2 });
    assert.equal(bad.requests.length, 0);
  }
  const badReceipt = worker([["submit"]], () => ({ ...review, system_prompt: undefined }), { memory: true });
  await assert.rejects(badReceipt.run, { code: 1 });
  assert.deepEqual(badReceipt.events, ["record_call", "audit settled", "submit", "closed"]);
  const badAudit = worker([["submit"]], () => done, { auditError: true });
  await assert.rejects(badAudit.run, { code: 1 });
  assert.deepEqual(badAudit.events, ["record_call", "audit settled", "closed"]);
});

test("each provider attempt is charged to the call budget and audited before a transient error retries", async () => {
  const turns = (): Turn[] => [{ error: "Connection closed." }, ["submit"], ["review_submit"]];
  const reply = (name: string) => name === "submit" ? review : done;
  const attempts = (w: ReturnType<typeof worker>) =>
    w.audits.map(a => [a.step, a.error_kind, ((a.identity as JsonObject).parameters as JsonObject).attempt]);
  const transient = worker(turns(), reply, { budget: 3, memory: true });
  await transient.run();
  assert.equal(transient.requests.length, 3);
  assert.deepEqual(transient.requests[1].messages, transient.requests[0].messages);
  assert.deepEqual(attempts(transient), [["author", "provider_error", 1], ["author", null, 2], ["review", null, 1]]);
  const researchMetaKeys = ["error_kind", "identity", "seconds", "step", "stop_reason", "usage"];
  assert.deepEqual(transient.audits.map(a => a.usage), [usage, usage, usage]);
  assert.deepEqual(transient.audits.map(a => a.stop_reason), ["error", "toolUse", "toolUse"]);
  for (const audit of transient.audits) assert.deepEqual(Object.keys(audit).sort(), researchMetaKeys);
  // The retry spent the call the required review needed.
  const spent = worker(turns(), reply, { budget: 2, memory: true });
  await assert.rejects(spent.run, { code: 4, message: "budget_exhausted" });
  assert.equal(spent.requests.length, 2);
  const unpaid = worker(turns(), reply, { budget: 1, memory: true });
  await assert.rejects(unpaid.run, { code: 3, message: "provider_error" });
  assert.equal(unpaid.requests.length, 1);
  assert.deepEqual(attempts(unpaid), [["author", "provider_error", 1]]);
  const fatal = worker([{ error: "private vendor detail" }, ["submit"]], () => done, { memory: true });
  await assert.rejects(fatal.run, { code: 3, message: "provider_error" });
  assert.equal(fatal.requests.length, 1);
  assert.deepEqual(attempts(fatal), [["author", "provider_error", 1]]);
});

function assertTruncationRetry(request: Request, names: string[]) {
  const lastAssistant = request.messages.findLastIndex(m => m.role === "assistant");
  const assistant = request.messages[lastAssistant];
  assert.ok(assistant.role === "assistant" && assistant.stopReason === "length");
  const calls = assistant.content.filter(block => block.type === "toolCall");
  assert.deepEqual(calls.map(call => call.name), names);
  const results = request.messages.slice(lastAssistant + 1).filter(m => m.role === "toolResult");
  assert.deepEqual(results.map(r => [r.toolCallId, r.toolName, r.isError]), calls.map(c => [c.id, c.name, true]));
  for (const r of results) assert.match(JSON.stringify(r.content), /not executed.*output token limit.*[Rr]e-issue/);
}

const incomplete = { code: 3, message: "incomplete:length" };

test("pi native truncation recovery retries truncated tool batches within budget and rejects text-only or wrong-model cuts", async () => {
  // Multiple truncated tool calls recover natively in the same session without a hardcoded 1-retry cap.
  const w = worker([
    { truncated: ["macro", "submit"] }, { truncated: ["submit"] }, ["submit"],
    { truncated: ["review_submit"] }, ["review_submit"],
  ], name => name === "submit" ? review : done, { budget: 10, memory: true });
  assert.deepEqual(await w.run(), { status: "complete" });
  assert.deepEqual(w.audits.map(a => [a.step, a.stop_reason, a.error_kind]), [
    ["author", "length", null], ["author", "length", null], ["author", "toolUse", null],
    ["review", "length", null], ["review", "toolUse", null],
  ]);
  assertTruncationRetry(w.requests[1], ["macro", "submit"]);
  assertTruncationRetry(w.requests[2], ["submit"]);
  assertTruncationRetry(w.requests[4], ["review_submit"]);
  assert.deepEqual(w.modelErrors, []);

  // Text-only truncation (no tool calls) remains terminal incomplete:length.
  const textOnly = worker([{ truncated: "unfinished text" }], () => done, { budget: 2, memory: true });
  await assert.rejects(textOnly.run, incomplete);
  assert.equal(textOnly.requests.length, 1);
  assert.deepEqual(textOnly.modelErrors, [{ kind: incomplete.message }]);
  assert.equal(textOnly.audits[0].error_kind, "incomplete:length");
  assert.equal("response" in textOnly.audits[0], false);

  // Truncated tool call on the last available call stops via budget_exhausted with zero extra requests.
  const lastCallCut = worker([{ truncated: ["submit"] }], () => done, { budget: 1, memory: true });
  await assert.rejects(lastCallCut.run, { code: 4, message: "budget_exhausted" });
  assert.equal(lastCallCut.requests.length, 1);

  // Truncated response from an unexpected model is rejected before recovery.
  const wrongModel = worker([{ truncated: ["submit"], model: "unexpected-model" }], () => done, { memory: true });
  await assert.rejects(wrongModel.run, { code: 3, message: "invalid_output" });
  assert.equal(wrongModel.requests.length, 1);
  assert.deepEqual([wrongModel.audits[0].stop_reason, wrongModel.audits[0].error_kind],
    ["length", "invalid_output"]);
  assert.equal("response" in wrongModel.audits[0], false);
});

test("abort during retry backoff reports a terminal timeout after auditing the provider error", async () => {
  const w = worker([{ error: "Connection closed." }], () => done, { budget: 6, remainingMs: 200, memory: true });
  await assert.rejects(w.run, { code: 3, message: "timeout" });
  assert.equal(w.requests.length, 1);
  assert.deepEqual(w.audits.map(audit => audit.error_kind), ["provider_error"]);
  assert.deepEqual(w.modelErrors, [{ kind: "timeout" }]);
  assert.deepEqual(w.events, ["record_call", "audit settled", "research/model_error", "closed"]);
});

function auditedSessionId(audit: JsonObject) {
  return (audit.identity as { request_parameters: { session_id: string } }).request_parameters.session_id;
}

test("research session identity follows the initial system instructions and tools across runs", async () => {
  const ids = [];
  for (const [budget, system_prompt, prompt] of [
    [30, "author instructions", "first user question"],
    [30, "author instructions", "second user question"],
    [4, "author instructions", "first user question"],
    [30, "different author instructions", "first user question"],
  ] as const) {
    const w = worker([["submit"], ["review_submit"]], name => name === "submit" ? review : done,
      { budget, context: { system_prompt, prompt }, memory: true });
    await w.run();
    const identity = w.audits[0].identity as JsonObject;
    assert.equal(identity.system_sha256, sha256(system_prompt));
    assert.ok(Number.isFinite(Date.parse(String(identity.request_started_at))));
    ids.push(auditedSessionId(w.audits[0]));
  }
  assert.match(ids[0], /^[a-f0-9]{32}$/);
  assert.equal(ids[0], ids[1]);
  // Without tool stripping, low budget keeps the exact same tool set and cache key.
  assert.equal(ids[0], ids[2]);
  assert.notEqual(ids[0], ids[3]);
});

const capitalContext = "fast://task/context";
const task = { task_id: 1, step: "capital_decide", role: profile.role_for.capital_decide, budget: "capital_decision_attempts",
  tools: ["evaluate_legs", "submit_proposal"], submit: "submit_proposal" as string | null,
  system_prompt: "capital instructions", prompt: "frozen materials", profile_sha256: profile.sha256,
  max_attempts: 4, remaining_ms: 60_000 };

function capitalWorker(turns: Turn[], {
  context = task,
  rejectFirstSubmit = false,
  evaluateReply = (() => ({ legs: [], comparison: {} })) as (callNumber: number) => object,
  auditError = false,
} = {}) {
  const events: string[] = [], requests: Request[] = [], audits: JsonObject[] = [];
  const tools = ["record_call", "finish_text", "evaluate_legs", "submit_proposal"];
  let attempt = 0, submissions = 0, evaluations = 0;
  const respond = mockMcpResponder({
    contextUri: capitalContext,
    recordContextRead: true,
    events,
    context,
    toolNames: tools,
    onToolCall: async (name, args) => {
      events.push(name);
      if (name === "record_call") {
        await setImmediate();
        audits.push(args);
        events.push("audit settled");
        return auditError ? rejected : { attempt: ++attempt };
      }
      if (name === "finish_text") {
        assert.deepEqual(args, { text: "answer" });
        return {};
      }
      if (name === "evaluate_legs") return evaluateReply(++evaluations);
      assert.ok(tools.includes(name));
      return ++submissions === 1 && rejectFirstSubmit ? rejected : { status: "accepted" };
    },
  });
  const work = (client: McpClient) => runFast(client, pi, async () => models, profile, fakeStream(turns, requests), 1);
  return { events, requests, audits, run: () => overPipe(respond, work, events) };
}

test("capital corrections keep the frozen materials and expose evaluate_legs and submit_proposal", async () => {
  const w = capitalWorker([["submit_proposal"], ["submit_proposal"]], { rejectFirstSubmit: true });
  await w.run();
  const declarations = ["evaluate_legs", "submit_proposal"].map(name => ({
    name, description: name, parameters: { type: "object" as const, properties: {}, additionalProperties: false },
    constrainedSampling: { type: "json_schema" as const, strict: "prefer" as const },
  }));
  assert.deepEqual(w.requests[0].messages.map(m => m.role), ["system", "user"]);
  assert.deepEqual(w.requests[0].messages[0], pi.ai.createInitialSystemMessage(task.system_prompt, declarations));
  assert.deepEqual(pi.ai.getCurrentTools(w.requests[0].messages), declarations);
  assert.deepEqual(w.requests.map(r => r.tools), [["evaluate_legs", "submit_proposal"], ["evaluate_legs", "submit_proposal"]]);
  assert.deepEqual(w.requests.map(r => r.model), [capitalConfig.model, capitalConfig.model]);
  assert.deepEqual(w.requests[1].messages.slice(0, 2), w.requests[0].messages);
  assert.equal(w.requests[1].messages.at(-1)!.role, "toolResult");
  assert.deepEqual(w.audits.map(a => a.step), ["capital_decide", "capital_decide"]);
});

test("capital supports multi-turn evaluate_legs, error recovery, and seals on accepted submit_proposal", async () => {
  const w = capitalWorker(
    [["evaluate_legs"], ["evaluate_legs"], ["submit_proposal", "evaluate_legs"], ["evaluate_legs", "submit_proposal"]],
    {
      evaluateReply: n => n === 1 ? { error: "invalid leg code" } : { legs: [{ status: "executable" }] },
      rejectFirstSubmit: true,
    },
  );
  await w.run();
  assert.equal(w.requests.length, 4);
  assert.deepEqual(w.audits.map(a => a.step), Array(4).fill("capital_decide"));
  assert.deepEqual(w.events.filter(e => !["record_call", "audit settled"].includes(e)), [
    capitalContext,
    "evaluate_legs",
    "evaluate_legs",
    "submit_proposal",
    "evaluate_legs",
    "evaluate_legs",
    "submit_proposal",
    "closed",
  ]);
  const results = w.requests[3].messages.filter(m => m.role === "toolResult");
  assert.deepEqual(results.map(m => [m.toolName, m.isError]), [
    ["evaluate_legs", true],
    ["evaluate_legs", false],
    ["submit_proposal", true],
    ["evaluate_legs", false],
  ]);

  const sealed = capitalWorker([["submit_proposal", "evaluate_legs", "submit_proposal"]]);
  await sealed.run();
  assert.equal(sealed.requests.length, 1);
  assert.deepEqual(sealed.events.filter(e => !["record_call", "audit settled"].includes(e)), [
    capitalContext,
    "submit_proposal",
    "closed",
  ]);

  const finalSteer = capitalWorker([
    ["evaluate_legs"],
    ["evaluate_legs"],
    ["evaluate_legs"],
    ["submit_proposal"],
  ]);
  await finalSteer.run();
  assert.equal(finalSteer.requests.length, 4);
  const lastTurnMsgs = finalSteer.requests[3].messages;
  assert.equal(lastTurnMsgs.at(-1)!.role, "user");
  assert.equal(lastTurnMsgs.at(-1)!.content, fastText.last + fastText.submit.replaceAll("{submit}", "submit_proposal"));
});

test("capital stops with a protocol error on audit rejection or an invalid task", async () => {
  const rejectedAudit = capitalWorker([["submit_proposal"]], { auditError: true });
  await assert.rejects(rejectedAudit.run, { code: 1, message: "record_call failed" });
  assert.deepEqual(rejectedAudit.events, [capitalContext, "record_call", "audit settled", "closed"]);

  for (const invalid of [{ system_prompt: "" }, { task_id: 2 }, { profile_sha256: "unexpected" }]) {
    const w = capitalWorker([], { context: { ...task, ...invalid } });
    await assert.rejects(w.run, { code: 1, message: "Invalid fast task or frozen profile mismatch" });
    assert.deepEqual(w.events, [capitalContext, "closed"]);
  }
});

test("fast text tasks deliver only the last complete answer and keep internal tools private", async () => {
  const text = {
    ...task, submit: null, tools: ["evaluate_legs"], budget: "portfolio_analysis_calls",
    step: "portfolio", role: "portfolio",
  };
  const direct = capitalWorker([{ text: "answer" }], { context: { ...text, tools: [] } });
  await direct.run();
  assert.equal(direct.requests[0].model, "gpt-4.1-mini");
  const params = (direct.audits[0].identity as JsonObject).request_parameters as JsonObject;
  assert.equal(params.reasoning, "low");
  assert.equal(params.max_tokens, 1600);
  assert.deepEqual(direct.requests[0].tools, []);
  assert.deepEqual(direct.events, [capitalContext, "record_call", "audit settled", "finish_text", "closed"]);
  const read = capitalWorker([["evaluate_legs"], { text: "answer" }], { context: { ...text, max_attempts: 2 } });
  await read.run();
  assert.deepEqual(read.requests.map(r => r.tools), [["evaluate_legs"], ["evaluate_legs"]]);
  assert.deepEqual(read.audits.map(a => a.step), ["portfolio", "portfolio"]);
  assert.equal(read.requests[1].messages.at(-1)!.content, fastText.last + fastText.finish);
  assert.equal(read.events.at(-2), "finish_text");
  const retry = capitalWorker([{ error: "Connection closed." }, { text: "answer" }],
    { context: { ...text, max_attempts: 2 } });
  await retry.run();
  assert.deepEqual(retry.audits.map(a => a.error_kind), ["provider_error", null]);
  assert.ok(retry.audits.every(a => !("response" in a || "messages" in a)));
  assert.equal(retry.events.at(-2), "finish_text");
  const lowBudgetRetry = capitalWorker(
    [["evaluate_legs"], { error: "Connection closed." }, { text: "answer" }],
    { context: { ...text, max_attempts: 3 } },
  );
  await lowBudgetRetry.run();
  assert.equal(lowBudgetRetry.requests[1].messages.at(-1)?.content, fastText.wrapUp.replaceAll("{calls}", "2"));
  assert.equal(lowBudgetRetry.events.at(-2), "finish_text");
  for (const bad of [
    capitalWorker([{ truncated: "cut" }], { context: text }),
    capitalWorker([{ error: "Connection closed." }], { context: { ...text, max_attempts: 1 } }),
    capitalWorker([["evaluate_legs"]], { context: { ...text, max_attempts: 1 } }),
    capitalWorker([{ text: "answer" }], { context: text, auditError: true }),
    capitalWorker([], { context: { ...text, tools: ["finish_text"] } }),
  ]) {
    await assert.rejects(bad.run);
    assert.ok(!bad.events.includes("finish_text"));
  }
});

const labelContext = "announcements://batch/context";
const batch = { scan_id: 1, system_prompt: "label instructions", prompt: "titles", profile_sha256: profile.sha256,
  remaining_ms: 60_000 };

function labelWorker(turns: Turn[], { context = batch as JsonObject, reject = false } = {}) {
  const events: string[] = [], requests: Request[] = [], audits: JsonObject[] = [];
  const respond = mockMcpResponder({
    context,
    recordContextRead: true,
    events,
    toolNames: ["record_call", "submit_labels"],
    onToolCall: (name, args) => {
      events.push(name);
      if (name === "record_call") audits.push(args);
      return name === "submit_labels" && reject ? rejected : { status: "accepted" };
    },
  });
  const work = (client: McpClient) => runLabel(client, pi, models, profile, fakeStream(turns, requests), 1);
  return { events, requests, audits, run: () => overPipe(respond, work, events) };
}

test("label mode makes exactly one audited call and leaves validation and rejection to the worker", async () => {
  const w = labelWorker([["submit_labels"]]);
  await w.run();
  assert.deepEqual(w.events, [labelContext, "record_call", "submit_labels", "closed"]);
  assert.deepEqual(w.requests.map(r => r.tools), [["submit_labels"]]);
  assert.deepEqual(w.audits.map(a => a.step), ["announcement_label"]);
  for (const ending of [labelWorker([["submit_labels"]], { reject: true }), labelWorker([{ text: "no tool call" }])]) {
    await ending.run();
    assert.equal(ending.requests.length, 1);
  }
  const provider = labelWorker([{ error: "private vendor detail" }]);
  await assert.rejects(provider.run, { code: 3, message: "provider_error" });
  for (const invalid of [{ scan_id: 2 }, { profile_sha256: "unexpected" }, { extra: true }]) {
    const bad = labelWorker([], { context: { ...batch, ...invalid } });
    await assert.rejects(bad.run, { code: 1, message: "Invalid announcement batch or frozen profile mismatch" });
    assert.deepEqual(bad.events, [labelContext, "closed"]);
  }
});

test("capital uses pi native truncation recovery within attempts and rejects text-only cuts", async () => {
  const cut = { truncated: ["evaluate_legs", "submit_proposal"] };
  const w = capitalWorker([cut, cut, ["submit_proposal"]], { context: { ...task, max_attempts: 3 } });
  await w.run();
  assert.deepEqual(w.audits.map(a => [a.stop_reason, a.error_kind]), [["length", null], ["length", null], ["toolUse", null]]);
  assert.ok(Array.isArray(w.audits[0].messages) && Array.isArray(w.audits[0].tools) && w.audits[0].response !== null);
  assertTruncationRetry(w.requests[1], cut.truncated);
  assertTruncationRetry(w.requests[2], cut.truncated);
  assert.deepEqual(w.events, [capitalContext, "record_call", "audit settled", "record_call", "audit settled",
    "record_call", "audit settled", "submit_proposal", "closed"]);

  // Text-only truncation fails with incomplete:length.
  const textCut = capitalWorker([{ truncated: "unfinished text" }], { context: { ...task, max_attempts: 2 } });
  await assert.rejects(textCut.run, incomplete);
  assert.equal(textCut.requests.length, 1);
  assert.equal(textCut.audits[0].response, null);

  // Truncated tool batch on the last attempt stops without firing another model request.
  const exhausted = capitalWorker([cut], { context: { ...task, max_attempts: 1 } });
  await exhausted.run();
  assert.equal(exhausted.requests.length, 1);
});

test("model resolution ignores agentDir/extensions and audits the explicitly loaded reviewer extension", async (t) => {
  const extDir = await mkdtemp(join(tmpdir(), "pi-ext-"));
  t.after(() => rm(extDir, { recursive: true, force: true }));
  const extension = join(extDir, "provider.mjs");
  const extensions = join(extDir, "extensions");
  const probe = join(extDir, "automatic-extension-ran");
  await mkdir(extensions);
  await writeFile(join(extensions, "probe.ts"), `import { writeFileSync } from "node:fs";
    writeFileSync(${JSON.stringify(probe)}, "loaded");
    export default () => {};`);
  await writeFile(extension, `export default pi => pi.registerProvider("fixture", {
    api: "openai-completions", baseUrl: "https://fixture.invalid", apiKey: "OFFLINE_KEY",
    models: [{ id: "offline-review", name: "Offline review", reasoning: false, input: ["text"],
      contextWindow: 4096, maxTokens: 512, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 } }],
  });`);
  const extProfilePath = join(extDir, "ext-profile.json");
  const extConfig = JSON.parse(await readFile(profilePath, "utf8"));
  extConfig.roles.reviewer = { ...config, provider: "fixture", model: "offline-review" };
  await writeFile(extProfilePath, JSON.stringify(extConfig));
  const extProfile = await readProfile(extProfilePath, pi.schema);

  const prevExt = process.env.PI_EXTENSION;
  const prevAgentDir = process.env.PI_CODING_AGENT_DIR;
  const prevOpenAi = process.env.OPENAI_API_KEY;
  const prevOffline = process.env.OFFLINE_KEY;
  delete process.env.PI_EXTENSION;
  process.env.PI_CODING_AGENT_DIR = extDir;
  process.env.OPENAI_API_KEY = "offline-test";
  process.env.OFFLINE_KEY = "offline-test";
  t.after(() => {
    for (const [key, value] of [["PI_EXTENSION", prevExt], ["PI_CODING_AGENT_DIR", prevAgentDir],
                                ["OPENAI_API_KEY", prevOpenAi], ["OFFLINE_KEY", prevOffline]] as const) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });

  const isolatedPi = { ...pi, agentDir: extDir };
  const extRuntime = await createRuntime(isolatedPi);
  t.after(() => extRuntime.settleCredentialWrites());
  await assert.rejects(resolveModels(isolatedPi, extRuntime, extProfile, { roles: ["reviewer"] }),
    { code: 2, message: /Cannot resolve reviewer model/ });
  process.env.PI_EXTENSION = extension;
  const resolved = await resolveModels(isolatedPi, extRuntime, extProfile, { roles: ["author", "reviewer"], checkAuth: true });
  await assert.rejects(readFile(probe), { code: "ENOENT" });
  assert.equal(resolved.author!.model.id, models.author!.model.id);
  assert.equal(resolved.author!.model_source, "catalog");
  assert.equal(resolved.author!.extension, null);
  const extClassifiers = await resolveClassifiers(isolatedPi, extRuntime, extProfile);
  assert.equal(resolved.reviewer!.model.id, "offline-review");
  assert.equal(resolved.reviewer!.model_source, "extension");
  assert.deepEqual(resolved.reviewer!.extension, { path: extension });

  const audits: JsonObject[] = [];
  const requests: Request[] = [];
  const events: string[] = [];
  const tools = [...controls, ...evidence];
  const runContext = {
    run_id: 1, effective_model_call_limit: 10, remaining_ms: 600_000,
    profile_sha256: extProfile.sha256, system_prompt: "author", prompt: "research", ...researchTools,
  };
  await overPipe(mockMcpResponder({
    context: runContext,
    toolNames: tools,
    onToolCall: (name, args) => name === "record_call" ? (audits.push(args), { call_id: audits.length })
      : name === "submit" ? review : done,
  }), client => runResearch(client, pi, resolved, extProfile, fakeStream([["submit"], ["review_submit"]], requests),
    unusedClassifier, 1, join(extDir, "sessions"), extClassifiers), events);
  const reviewAudit = audits.find(a => a.step === "review") as { identity: { model_source: string; extension: { path: string } } };
  assert.equal(reviewAudit.identity.model_source, "extension");
  assert.deepEqual(reviewAudit.identity.extension, { path: extension });
});

async function runCliWithMcp(args: string[], env: Record<string, string | undefined>,
                             respond: (request: RpcRequest) => object | undefined | Promise<object | undefined>) {
  const child = spawn(process.execPath, ["agent-runner/main.ts", ...args], {
    stdio: ["pipe", "pipe", "pipe"],
    env: { PATH: process.env.PATH, PI_RUNTIME: pi.base, PI_EXPECTED_VERSION: pi.version, ...env },
  });
  let stderr = "";
  child.stderr.on("data", chunk => { stderr += chunk.toString("utf8"); });
  const rl = createInterface({ input: child.stdout });
  rl.on("line", async line => {
    const response = await respond(JSON.parse(line));
    if (response) child.stdin.write(JSON.stringify(response) + "\n");
  });
  const code = await new Promise<number | null>((resolve, reject) => {
    child.on("error", reject);
    child.on("close", resolve);
  });
  return { code, stderr };
}

test("capital fast mode resolves only capital and ignores a broken reviewer; bad model or missing credentials name role and model", async (t) => {
  const cliDir = await mkdtemp(join(tmpdir(), "pi-cli-"));
  t.after(() => rm(cliDir, { recursive: true, force: true }));
  const brokenReviewerPath = join(cliDir, "broken-reviewer.json");
  const brokenReviewer = JSON.parse(await readFile(profilePath, "utf8"));
  brokenReviewer.roles.reviewer = { ...config, provider: "broken-provider", model: "no-such-reviewer" };
  await writeFile(brokenReviewerPath, JSON.stringify(brokenReviewer));

  const capitalResponder = mockMcpResponder({
    contextUri: capitalContext,
    context: { ...task, profile_sha256: sha256(JSON.stringify(brokenReviewer)), max_attempts: limits.capital_decision_attempts + 1 },
    toolNames: ["evaluate_legs", "submit_proposal", "record_call"],
    onToolCall: method => assert.fail(`Unexpected capital request ${method}`),
  });

  const capitalLimit = await runCliWithMcp(
    ["fast", "--task-id", "1", "--profile", brokenReviewerPath],
    { PI_AGENT_DIR: cliDir, OPENAI_API_KEY: "offline-test" },
    capitalResponder,
  );
  assert.equal(capitalLimit.code, 4, capitalLimit.stderr);
  assert.match(capitalLimit.stderr, /attempt limit/i);

  const researchBad = await runCliWithMcp(
    ["run", "--run-id", "1", "--session-dir", join(cliDir, "sessions"), "--profile", brokenReviewerPath],
    { PI_AGENT_DIR: cliDir, OPENAI_API_KEY: "offline-test" },
    capitalResponder,
  );
  assert.equal(researchBad.code, 2);
  assert.match(researchBad.stderr, /reviewer/);
  assert.match(researchBad.stderr, /broken-provider\/no-such-reviewer/);

  const missingSessionDir = await runCliWithMcp(
    ["run", "--run-id", "1", "--profile", profilePath],
    { PI_AGENT_DIR: cliDir, OPENAI_API_KEY: "offline-test" },
    capitalResponder,
  );
  assert.equal(missingSessionDir.code, 2);
  assert.match(missingSessionDir.stderr, /--session-dir/);

  const missingCreds = await runCliWithMcp(
    ["fast", "--task-id", "1", "--profile", brokenReviewerPath],
    { PI_AGENT_DIR: cliDir },
    capitalResponder,
  );
  assert.equal(missingCreds.code, 2);
  assert.match(missingCreds.stderr, /capital/);
  assert.match(missingCreds.stderr, /openai\/gpt-4\.1/);
  assert.match(missingCreds.stderr, /No configured credentials/);
});

async function runCheck(profileArg: string, env: Record<string, string | undefined>) {
  const child = spawn(process.execPath, ["agent-runner/main.ts", "check", "--profile", profileArg], {
    stdio: ["ignore", "pipe", "pipe"],
    env: { PATH: process.env.PATH, PI_RUNTIME: pi.base, PI_EXPECTED_VERSION: pi.version, ...env },
  });
  let stdout = "", stderr = "";
  child.stdout.setEncoding("utf8").on("data", chunk => { stdout += chunk; });
  child.stderr.setEncoding("utf8").on("data", chunk => { stderr += chunk; });
  const [code] = await once(child, "close");
  return { code, stdout, stderr };
}

test("check resolves all roles with credentials and reports pi version and profile identity", async (t) => {
  const checkDir = await mkdtemp(join(tmpdir(), "pi-check-"));
  t.after(() => rm(checkDir, { recursive: true, force: true }));
  const ok = await runCheck(profilePath, { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" });
  assert.equal(ok.code, 0, ok.stderr);
  assert.deepEqual(JSON.parse(ok.stdout), {
    pi_version: pi.version, profile_sha256: profile.sha256,
    classifiers: Object.fromEntries(Object.entries(profile.classifiers).map(([k, v]) => [k, { ...v, model_source: "catalog", extension: null }])),
    roles: {
      author: { provider: "openai", model: "gpt-4o", reasoning: "medium", model_source: "catalog", extension: null },
      reviewer: { provider: "openai", model: "gpt-4o-mini", reasoning: "medium", model_source: "catalog", extension: null },
      capital: { provider: "openai", model: "gpt-4.1", reasoning: "low", model_source: "catalog", extension: null },
      portfolio: { provider: "openai", model: "gpt-4.1-mini", reasoning: "low", model_source: "catalog", extension: null },
    },
  });

  const missingCreds = await runCheck(profilePath, { PI_AGENT_DIR: checkDir });
  assert.equal(missingCreds.code, 2);
  assert.equal(missingCreds.stdout, "");
  assert.match(missingCreds.stderr, /No configured credentials for author \(openai\/gpt-4o\)/);

  const brokenPath = join(checkDir, "broken-reviewer.json");
  const broken = JSON.parse(await readFile(profilePath, "utf8"));
  broken.roles.reviewer = { ...config, provider: "broken-provider", model: "no-such-reviewer" };
  await writeFile(brokenPath, JSON.stringify(broken));
  const badModel = await runCheck(brokenPath, { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" });
  assert.equal(badModel.code, 2);
  assert.match(badModel.stderr, /reviewer/);
  assert.match(badModel.stderr, /broken-provider\/no-such-reviewer/);

  // Full purpose check: overridden announcement_label + support/issues classifiers resolve against their typed catalogs.
  const fullPath = join(checkDir, "full-purpose.json");
  const fullConfig = JSON.parse(await readFile(profilePath, "utf8"));
  fullConfig.roles.announcement_label = { ...config, model: "gpt-4o-mini", reasoning: "low", max_tokens: 4000 };
  fullConfig.role_for.announcement_label = "announcement_label";
  fullConfig.classifiers = {
    support: { provider: "openai", model: "gpt-6-luna" },
    issues: { provider: "openai", model: "gpt-6-luna" },
  };
  await writeFile(fullPath, JSON.stringify(fullConfig));
  const fullOk = await runCheck(fullPath, { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" });
  assert.equal(fullOk.code, 0, fullOk.stderr);
  const fullParsed = JSON.parse(fullOk.stdout);
  assert.equal(fullParsed.roles.announcement_label.model, "gpt-4o-mini");
  assert.deepEqual(fullParsed.classifiers, {
    support: { provider: "openai", model: "gpt-6-luna", model_source: "catalog", extension: null },
    issues: { provider: "openai", model: "gpt-6-luna", model_source: "catalog", extension: null },
  });

  // Putting an LLM model into a classifier slot fails preflight naming the classifier purpose.
  const llmInClassifierPath = join(checkDir, "llm-in-classifier.json");
  const llmInClassifier = structuredClone(fullConfig);
  llmInClassifier.classifiers.support = { provider: "openai", model: "gpt-4o" };
  await writeFile(llmInClassifierPath, JSON.stringify(llmInClassifier));
  const badClassifierType = await runCheck(llmInClassifierPath, { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" });
  assert.equal(badClassifierType.code, 2);
  assert.match(badClassifierType.stderr, /support classifier/);
  assert.match(badClassifierType.stderr, /openai\/gpt-4o/);

  // Putting a classifier model into announcement_label fails check and label mode naming announcement_label,
  // while research run mode ignores the broken announcement_label override.
  const badLabelPath = join(checkDir, "bad-label.json");
  const badLabel = structuredClone(fullConfig);
  // gpt-6-luna exists as both chat and classifier; use a classifier-only catalog entry.
  badLabel.roles.announcement_label = { ...config, provider: "openrouter", model: "~liquid/d1-latest" };
  await writeFile(badLabelPath, JSON.stringify(badLabel));
  const badLabelCheck = await runCheck(badLabelPath, { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" });
  assert.equal(badLabelCheck.code, 2);
  assert.match(badLabelCheck.stderr, /announcement_label/);
  assert.match(badLabelCheck.stderr, /openrouter\/~liquid\/d1-latest/);

  const labelCliBad = await runCliWithMcp(
    ["label", "--scan-id", "1", "--profile", badLabelPath],
    { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" },
    mockMcpResponder({
      contextUri: labelContext,
      context: { ...batch, profile_sha256: sha256(JSON.stringify(badLabel)) },
      toolNames: ["record_call", "submit_labels"],
      onToolCall: method => assert.fail(`Unexpected label request ${method}`),
    }),
  );
  assert.equal(labelCliBad.code, 2);
  assert.match(labelCliBad.stderr, /announcement_label/);
  assert.match(labelCliBad.stderr, /openrouter\/~liquid\/d1-latest/);

  // Research run mode ignores broken announcement_label (passes model/classifier preflight and reaches context validation).
  const researchIgnoresLabel = await runCliWithMcp(
    ["run", "--run-id", "1", "--session-dir", join(checkDir, "sessions"), "--profile", badLabelPath],
    { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" },
    mockMcpResponder({
      contextUri: "research://run/context",
      context: { run_id: 2 },
      toolNames: [...controls, ...evidence],
      onToolCall: method => assert.fail(`Unexpected research request ${method}`),
    }),
  );
  assert.equal(researchIgnoresLabel.code, 2);
  assert.match(researchIgnoresLabel.stderr, /Research context or frozen profile mismatch/);

  // Missing credentials specifically for the issues classifier fails preflight naming `issues classifier`.
  const missingClassifierCredsPath = join(checkDir, "missing-clf-creds.json");
  fullConfig.classifiers.issues = { provider: "openrouter", model: "~liquid/d1-latest" };
  await writeFile(missingClassifierCredsPath, JSON.stringify(fullConfig));
  const env = { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" };
  const checkFail = await runCheck(missingClassifierCredsPath, env);
  const taskFail = await runCliWithMcp(
    ["run", "--run-id", "1", "--session-dir", join(checkDir, "sessions"), "--profile", missingClassifierCredsPath],
    env, mockMcpResponder({ context: {}, toolNames: [], onToolCall: method => assert.fail(method) }),
  );
  for (const failed of [checkFail, taskFail]) {
    assert.equal(failed.code, 2);
    assert.match(failed.stderr, /No configured credentials for issues classifier \(openrouter\/~liquid\/d1-latest\)/);
  }
});

test("check names the pi version and missing symbol when an internal build module moves", async (t) => {
  const release = await mkdtemp(join(tmpdir(), "pi-moved-"));
  t.after(() => rm(release, { recursive: true, force: true }));
  const scope = join(release, "node_modules/@earendil-works");
  const dist = join(scope, "pi-coding-agent/dist");
  await mkdir(join(dist, "core"), { recursive: true });
  for (const name of ["pi-agent-core", "pi-ai", "pi-mcp", "pi-schema"]) {
    await symlink(join(dirname(pi.base), name), join(scope, name), "dir");
  }
  const codingDir = join(scope, "pi-coding-agent");
  await copyFile(join(pi.base, "package.json"), join(codingDir, "package.json"));
  const real = (file: string) => JSON.stringify(pathToFileURL(join(pi.base, "dist", file)).href);
  await writeFile(
    join(dist, "index.js"),
    `export * from ${real("index.js")}; export const getPackageDir = () => ${JSON.stringify(codingDir)};`,
  );
  const env = { PI_RUNTIME: codingDir, PI_AGENT_DIR: release, OPENAI_API_KEY: "offline-test" };

  const store = await runCheck(profilePath, env);
  assert.equal(store.code, 2);
  assert.match(store.stderr, new RegExp(`Incompatible pi ${pi.version.replaceAll(".", "\\.")}: FileModelsStore .*dist/core/models-store\\.js \\(ERR_MODULE_NOT_FOUND\\)`));

  await writeFile(join(dist, "core/models-store.js"), `export * from ${real("core/models-store.js")};`);
  assert.equal((await runCheck(profilePath, env)).code, 0);
  const loader = await runCheck(profilePath, { ...env, PI_EXTENSION: join(release, "provider.mjs") });
  assert.equal(loader.code, 2);
  assert.match(loader.stderr, /Incompatible pi .*: loadExtensions .*dist\/core\/extensions\/loader\.js/);
});

for (const kind of ["research", "capital", "portfolio", "label"] as const) {
  test(`stateless MCP 2026-07-28 with the Python ${kind} session over stdio`, async () => {
    const workerDir = await mkdtemp(join(dir, kind));
    const child = spawn(".venv/bin/python", ["agent-runner/tests/stdio_worker.py", kind], {
      env: { PATH: process.env.PATH, DATA_DIR: workerDir, PYTHONPATH: process.cwd(), PI_RUNTIME: pi.base },
      timeout: 20_000,
    });
    const exited = once(child, "close");
    let stderr = "";
    child.stderr.setEncoding("utf8").on("data", chunk => { stderr += chunk; });
    try {
      await withWorker(pi, child.stdout, child.stdin, async client => {
        assert.equal(client.protocolVersion, "2026-07-28");
        const serverName = kind === "research" ? "a-share-research"
          : kind === "label" ? "a-share-announcement-labels" : "a-share-fast";
        assert.equal(client.serverInfo?.name, serverName);
        const uri = kind === "research" ? "research://run/context"
          : kind === "label" ? "announcements://batch/context" : "fast://task/context";
        assert.deepEqual((await client.listResources()).map(r => r.uri), [uri]);
        const [resource] = (await client.readResource(uri)).contents;
        assert.ok("text" in resource);
        const context = JSON.parse(resource.text);
        const idField = kind === "research" ? "run_id" : kind === "label" ? "scan_id" : "task_id";
        assert.equal(context[idField], 1);
        assert.ok(context.system_prompt && context.prompt);
        const declared = await client.listTools();
        const names = declared.map(tool => tool.name);
        for (const tool of declared) {
          if (!["record_call", "record_read", "classify_result", "finish_text"].includes(tool.name)) {
            assert.ok(tool.description?.trim(), tool.name);
          }
        }
        const errorKinds = (declared.find(tool => tool.name === "record_call")!.inputSchema as any).properties.error_kind.enum;
        assert.deepEqual(new Set(errorKinds), new Set([null, ...ERROR_KINDS]));
        const { convertResponsesTools }: typeof Responses = await import(
          pathToFileURL(join(dirname(pi.base), "pi-ai/dist/api/openai-responses-shared.js")).href);
        const strictOf = (tools: Parameters<typeof convertResponsesTools>[0]) => Object.fromEntries(
          convertResponsesTools(tools, { supportsStrictMode: true }).map(tool => {
            assert.ok(tool.type === "function");
            return [tool.name, tool.strict];
          }));
        if (kind === "research") {
          const { author, review: reviewStage } = context.stage_tools;
          assert.deepEqual(Object.keys(context.stage_tools).sort(), ["author", "review"]);
          assert.deepEqual(author.evidence, names.filter(name => !controls.includes(name)).sort());
          assert.deepEqual(author, { evidence: names.filter(name => !controls.includes(name)).sort(), submit: "submit" });
          assert.deepEqual(reviewStage, { evidence: ["calculate"], submit: "review_submit" });
          assert.deepEqual(context.workspace.author_writable, authorWritable);
          assert.ok((await stat(join(context.workspace.author, "company.md"))).isFile());
          assert.ok((await stat(join(context.workspace.review, "company.md"))).isFile());
          const visible = new Set([...author.evidence, author.submit, ...reviewStage.evidence, reviewStage.submit]);
          const modelTools = declared.filter(tool => visible.has(tool.name)).map(tool => ({
            name: tool.name, description: tool.description ?? "", parameters: tool.inputSchema,
            constrainedSampling: RESEARCH_SAMPLING,
          }));
          assert.deepEqual(strictOf(modelTools), Object.fromEntries(modelTools.map(tool => [tool.name, true])));
          const wire = convertResponsesTools(modelTools, { supportsStrictMode: true });
          const price = wire.find(tool => tool.name === "valuation");
          assert.ok(price?.type === "function");
          type ObjectField = { properties: Record<string, ObjectField>; required: string[]; additionalProperties: boolean };
          const valuation = (price.parameters as ObjectField).properties.valuation;
          assert.deepEqual(valuation.required, ["basis", "years", "scenarios", "payout_pct"]);
          const scenarios = valuation.properties.scenarios;
          assert.deepEqual(scenarios.required, ["保守", "中性", "乐观"]);
          for (const scenario of Object.values(scenarios.properties)) {
            assert.deepEqual(scenario.required, ["profit", "exit_pe", "probability"]);
            assert.equal(scenario.additionalProperties, false);
          }
          const result = await client.callTool("calculate", {
            label: "经营现金流差额", operation: "difference",
            left: { ref: "T.op_cash", period: "2025-12-31" }, right: { ref: "T.op_cash", period: "2024-12-31" },
          });
          assert.ok(!result.isError);
          const [content] = result.content;
          assert.ok(content.type === "text");
          assert.equal(JSON.parse(content.text).result.values.result, "-309.42");
          // Submitting before report.md and decision.json exist is a mechanical rejection the author can fix.
          const empty = await client.callTool("submit", {});
          assert.ok(!empty.isError);
          const emptyData = empty.structuredContent as { status: string; problems: { where: string }[] };
          assert.equal(emptyData.status, "rejected");
          assert.ok(emptyData.problems.some(p => p.where === "decision.json"));
          const recordSchema = declared.find(tool => tool.name === "record_call")?.inputSchema as { properties: Record<string, unknown> };
          assert.deepEqual(Object.keys(recordSchema.properties).sort(),
            ["error_kind", "identity", "seconds", "step", "stop_reason", "usage"]);
          const recorded = await client.callTool("record_call", {
            step: "author", usage, seconds: 0.42, error_kind: null,
            identity: { requested: { provider: "openai", model: "gpt-4o" }, pi_version: pi.version }, stop_reason: "toolUse",
          });
          assert.ok(!recorded.isError);
          await client.request("research/model_error", { kind: "incomplete:length" });
        } else if (kind === "portfolio") {
          assert.equal(context.role, "portfolio");
          assert.equal(context.step, "portfolio");
          const recordSchema = declared.find(tool => tool.name === "record_call")?.inputSchema as { properties: Record<string, unknown> };
          assert.deepEqual(Object.keys(recordSchema.properties).sort(),
            ["error_kind", "identity", "seconds", "step", "stop_reason", "usage"]);
          const active = await readProfile("a_share_research/model_profile.json", pi.schema);
          const requests: Request[] = [];
          await runFast(client, pi, role => resolveModels(pi, runtime, active, { roles: [role] }), active,
            fakeStream([{ text: "完整正文" }], requests), context.task_id);
          assert.deepEqual(requests[0].tools, ["disclosure_page", "public_data"]);
          assert.deepEqual(strictOf(pi.ai.getCurrentTools(requests[0].messages)),
            { public_data: true, disclosure_page: true });
        } else if (kind === "label") {
          assert.deepEqual(names.sort(), ["record_call", "submit_labels"]);
          const recordSchema = declared.find(tool => tool.name === "record_call")?.inputSchema as { properties: Record<string, unknown> };
          assert.deepEqual(Object.keys(recordSchema.properties).sort(),
            ["error_kind", "identity", "seconds", "step", "stop_reason", "usage"]);
          const active = await readProfile("a_share_research/model_profile.json", pi.schema);
          const labelModels = await resolveModels(pi, runtime, active, { roles: [active.role_for.announcement_label] });
          const requests: Request[] = [];
          await runLabel(client, pi, labelModels, active,
            fakeStream([[{ name: "submit_labels", args: { labels: [{ id: 1, label: "impairment" }] } }]], requests),
            context.scan_id);
          assert.deepEqual(requests[0].tools, ["submit_labels"]);
          assert.deepEqual(strictOf(pi.ai.getCurrentTools(requests[0].messages)), { submit_labels: true });
        } else {
          assert.deepEqual(names.sort(), ["evaluate_legs", "record_call", "submit_proposal"]);
          const recordSchema = declared.find(tool => tool.name === "record_call")?.inputSchema as { properties: Record<string, unknown> };
          assert.deepEqual(Object.keys(recordSchema.properties).sort(),
            ["error_kind", "identity", "messages", "response", "seconds", "step", "stop_reason", "tools", "usage"]);
          const capitalProfile = await readProfile("a_share_research/model_profile.json", pi.schema);
          assert.equal(context.role, "capital");
          const requests: Request[] = [];
          await assert.rejects(runFast(client, pi, role => resolveModels(pi, runtime, capitalProfile, { roles: [role] }), capitalProfile,
            fakeStream([{ truncated: "unfinished text" }], requests), context.task_id), incomplete);
          const tools = pi.ai.getCurrentTools(requests[0].messages);
          assert.deepEqual(strictOf(tools), { evaluate_legs: true, submit_proposal: true });
          const wireTools = convertResponsesTools(tools, { supportsStrictMode: true });
          for (const tool of wireTools) {
            assert.ok(tool.type === "function");
            assert.doesNotMatch(JSON.stringify(tool.parameters), /"framework"/);
          }
          const submitWire = wireTools.find(tool => tool.name === "submit_proposal");
          assert.ok(submitWire?.type === "function");
          // Pi makes optional fields nullable on the strict wire. Check the actual non-null limits.
          type Field = { type: string; maxItems?: number; description?: string };
          const { holdings, alternatives, keep_reason } = (submitWire.parameters as {
            properties: {
              holdings: { required: string[]; additionalProperties: boolean };
              alternatives: { anyOf: Field[] }; keep_reason: { anyOf: Field[] };
            };
          }).properties;
          const fields = declared.find(t => t.name === "submit_proposal")!.inputSchema.properties as Record<string, Field>;
          assert.ok(fields.alternatives.maxItems && fields.keep_reason.description);
          assert.equal(alternatives.anyOf.find(v => v.type === "array")?.maxItems, fields.alternatives.maxItems);
          assert.equal(keep_reason.anyOf.find(v => v.type === "string")?.description, fields.keep_reason.description);
          assert.deepEqual([holdings.required, holdings.additionalProperties], [["600519"], false]);
        }
      }, 10_000);
    } catch (error) {
      child.kill();
      await exited;
      throw new Error(`Python ${kind} session failed. ${stderr}`, { cause: error });
    }
    const [code] = await exited;
    assert.equal(code, 0, stderr);
  });
}

test("SIGTERM aborts in-flight streaming immediately and drains settleCredentialWrites and cleanupSessionResources", async (t) => {
  const researchAbort = new AbortController();
  const rRequests: Request[] = [];
  const rEvents: string[] = [];
  const rContext = {
    run_id: 1, effective_model_call_limit: 10, remaining_ms: 600_000,
    profile_sha256: profile.sha256, system_prompt: "author", prompt: "research", ...researchTools,
  };
  const researchRun = overPipe(async ({ id, method, params }) => {
    if (id === undefined) return;
    if (method === "server/discover") return { jsonrpc: "2.0", id, result: discovery };
    if (method === "resources/read") return { jsonrpc: "2.0", id, result: { contents: [{ uri: params.uri, text: JSON.stringify(rContext) }] } };
    if (method === "tools/list") return { jsonrpc: "2.0", id, result: { tools: [...controls, ...evidence]
      .map(name => ({ name, description: name, inputSchema: { type: "object", properties: {} } })) } };
    if (method === "tools/call") return { jsonrpc: "2.0", id, result: { content: [{ type: "text", text: "{}" }], structuredContent: { call_id: 1 }, isError: false } };
    return { jsonrpc: "2.0", id, result: {} };
  }, client => runResearch(client, pi, models, profile, fakeStream([{ waitForAbort: true }], rRequests),
    unusedClassifier, 1, join(dir, "sessions-sigterm-mem"), defaultClassifiers, researchAbort.signal), rEvents);
  while (rRequests.length === 0) await setImmediate();
  researchAbort.abort();
  await assert.rejects(researchRun, { code: 143, message: "SIGTERM" });

  const capitalAbort = new AbortController();
  const cRequests: Request[] = [];
  const cEvents: string[] = [];
  const capitalTask = { ...task,
    task_id: 1, profile_sha256: profile.sha256, max_attempts: 2, remaining_ms: 60_000,
    system_prompt: "capital", prompt: "decide",
  };
  const capitalRun = overPipe(async ({ id, method, params }) => {
    if (id === undefined) return;
    if (method === "server/discover") return { jsonrpc: "2.0", id, result: discovery };
    if (method === "resources/read") return { jsonrpc: "2.0", id, result: { contents: [{ uri: params.uri, text: JSON.stringify(capitalTask) }] } };
    if (method === "tools/list") return { jsonrpc: "2.0", id, result: { tools: ["evaluate_legs", "submit_proposal", "record_call"]
      .map(name => ({ name, description: name, inputSchema: { type: "object", properties: {} } })) } };
    if (method === "tools/call") return { jsonrpc: "2.0", id, result: { content: [{ type: "text", text: "{}" }], structuredContent: { attempt: 1 }, isError: false } };
  }, client => runFast(client, pi, async () => models, profile, fakeStream([{ waitForAbort: true }], cRequests), 1, capitalAbort.signal), cEvents);
  while (cRequests.length === 0) await setImmediate();
  capitalAbort.abort();
  await assert.rejects(capitalRun, { code: 143, message: "SIGTERM" });

  const sigDir = await mkdtemp(join(tmpdir(), "pi-sigterm-"));
  t.after(() => rm(sigDir, { recursive: true, force: true }));
  const traceFile = join(sigDir, "drain-trace.log");
  const startedFile = join(sigDir, "stream-started.flag");
  const preloadPath = join(sigDir, "preload.mjs");
  const realPkg = (pkg: string, file: string) => JSON.stringify(pathToFileURL(join(dirname(pi.base), pkg, "dist", file)).href);

  await writeFile(preloadPath, `
import { appendFileSync, writeFileSync } from "node:fs";
import { appendFile } from "node:fs/promises";
import { ModelRuntime } from ${realPkg("pi-coding-agent", "index.js")};
import { createAssistantMessageEventStream, fauxAssistantMessage, registerSessionResourceCleanup } from ${realPkg("pi-ai", "index.js")};

registerSessionResourceCleanup(() => {
  appendFileSync(${JSON.stringify(traceFile)}, "cleanupSessionResources\\n");
});

const origSettle = ModelRuntime.prototype.settleCredentialWrites;
ModelRuntime.prototype.settleCredentialWrites = async function() {
  await origSettle.call(this);
  await appendFile(${JSON.stringify(traceFile)}, "settleCredentialWrites\\n");
};

ModelRuntime.prototype.streamSimple = function(model, _context, options) {
  const stream = createAssistantMessageEventStream();
  writeFileSync(${JSON.stringify(startedFile)}, "1");
  options?.signal?.addEventListener("abort", () => {
    appendFileSync(${JSON.stringify(traceFile)}, "streamAborted\\n");
    stream.push({
      type: "error",
      reason: "aborted",
      error: { ...fauxAssistantMessage("", { stopReason: "aborted" }), api: model.api, provider: model.provider, model: model.id },
    });
  }, { once: true });
  return stream;
};
`);

  const sigRunContext = {
    run_id: 1, effective_model_call_limit: 10, remaining_ms: 600_000,
    profile_sha256: profile.sha256, system_prompt: "author", prompt: "analyze", ...researchTools,
  };

  const child = spawn(process.execPath, [
    "--import", pathToFileURL(preloadPath).href, "agent-runner/main.ts", "run", "--run-id", "1",
    "--session-dir", join(sigDir, "sessions"), "--profile", profilePath,
  ], {
    stdio: ["pipe", "pipe", "pipe"],
    env: {
      PATH: process.env.PATH,
      PI_RUNTIME: pi.base,
      PI_EXPECTED_VERSION: pi.version,
      PI_AGENT_DIR: sigDir,
      OPENAI_API_KEY: "offline-test",
    },
  });
  const closed = once(child, "close");
  let stderr = "";
  child.stderr.setEncoding("utf8").on("data", chunk => { stderr += chunk; });
  const rl = createInterface({ input: child.stdout });
  rl.on("line", line => {
    const { id, method, params } = JSON.parse(line) as RpcRequest;
    if (id === undefined) return;
    let result: unknown;
    if (method === "server/discover") result = discovery;
    else if (method === "resources/read") result = { contents: [{ uri: params.uri, text: JSON.stringify(sigRunContext) }] };
    else if (method === "tools/list") result = { tools: [...controls, ...evidence].map(name => ({
      name, description: name, inputSchema: { type: "object", properties: {}, additionalProperties: false },
    })) };
    else if (method === "tools/call") result = { content: [{ type: "text", text: "{}" }], structuredContent: { call_id: 1 }, isError: false };
    else if (method.startsWith("research/")) result = {};
    if (!child.stdin.destroyed) child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n");
  });

  const waitDeadline = Date.now() + 10_000;
  while (Date.now() < waitDeadline) {
    assert.equal(child.exitCode, null, `Child exited prematurely with ${child.exitCode}: ${stderr}`);
    try {
      if ((await readFile(startedFile, "utf8")) === "1") break;
    } catch {}
    await new Promise(resolve => setTimeout(resolve, 20));
  }
  const sentAt = performance.now();
  child.kill("SIGTERM");
  const [exitCode] = await closed;
  rl.close();
  child.stdin.destroy();
  const elapsedMs = performance.now() - sentAt;

  assert.equal(exitCode, 143, stderr);
  assert.equal(stderr, "");
  assert.ok(elapsedMs < 5_000, `Expected fast SIGTERM drain, took ${elapsedMs}ms`);
  const trace = (await readFile(traceFile, "utf8")).trim().split("\n");
  assert.deepEqual(trace, ["streamAborted", "settleCredentialWrites", "cleanupSessionResources"]);
});

test("research run writes 0600 author and review SessionManager JSONL while keeping cache sessionId", async () => {
  let reviews = 0;
  const w = worker([
    { error: "Connection closed." },
    ["macro"],
    ["submit"],
    ["review_submit"],
    ["submit"],
    ["review_submit"],
  ], name => {
    if (name === "macro") return { series: "US10Y", value: 4.1 };
    if (name === "submit") return review;
    return ++reviews === 1 ? reviewRejected : done;
  }, { budget: 10, memory: true });

  assert.deepEqual(await w.run(), { status: "complete" });
  assert.equal((await stat(w.sessionDir)).mode & 0o777, 0o700);

  const authorPath = join(w.sessionDir, "run-1-author.jsonl");
  const reviewPath = join(w.sessionDir, "run-1-review.jsonl");
  for (const path of [authorPath, reviewPath]) {
    assert.equal((await stat(path)).mode & 0o777, 0o600);
  }

  const authorSm = pi.SessionManager.open(authorPath, w.sessionDir);
  const authorHeader = authorSm.getHeader();
  assert.equal(authorHeader?.version, 3);
  const authorCacheId = auditedSessionId(w.audits[0]);
  assert.notEqual(authorHeader?.id, authorCacheId);
  const authorMeta = authorSm.getEntries().find(e => e.type === "custom" && e.customType === "run_meta");
  assert.ok(authorMeta?.type === "custom");
  assert.equal((authorMeta.data as { cache_session_id: string }).cache_session_id, authorCacheId);
  assert.equal((authorMeta.data as JsonObject).pi_version, pi.version);
  assert.ok(w.audits.every(a => (a.identity as JsonObject).pi_version === pi.version));
  const authorAttempts = authorSm.getEntries().filter(e => e.type === "custom" && e.customType === "model_attempt");
  assert.deepEqual(authorAttempts.map(e => e.type === "custom" ? (e.data as { error_kind: string | null }).error_kind : null),
    ["provider_error", null, null, null]);
  const authorMessages = authorSm.buildSessionContext().messages;
  assert.equal(authorMessages[0]?.role, "system");
  assert.ok(authorMessages.some(m => m.role === "user"));
  assert.ok(authorMessages.some(m => m.role === "assistant"));
  assert.ok(authorMessages.some(m => m.role === "toolResult"));

  // Both rounds run in one reviewer session: the second prompt follows the first round's decision.
  const reviewSm = pi.SessionManager.open(reviewPath, w.sessionDir);
  assert.equal(reviewSm.getHeader()?.version, 3);
  const reviewMeta = reviewSm.getEntries().filter(e => e.type === "custom" && e.customType === "run_meta");
  assert.equal(reviewMeta.length, 1);
  const reviewMessages = reviewSm.buildSessionContext().messages;
  assert.equal(reviewMessages[0]?.role, "system");
  assert.deepEqual(reviewMessages.slice(1).map(m => m.role),
    ["user", "assistant", "toolResult", "user", "assistant", "toolResult"]);
  assert.equal(new Set(w.audits.filter(a => a.step === "review").map(auditedSessionId)).size, 1);
});

test("failed provider calls never leak raw errorMessage into SessionManager JSONL", async () => {
  const secret = "Bearer sk-secret-provider-token-999";
  const w = worker([{ error: secret }], () => done, { memory: true });
  await assert.rejects(w.run, { code: 3, message: "provider_error" });

  const authorPath = join(w.sessionDir, "run-1-author.jsonl");
  assert.equal((await stat(authorPath)).mode & 0o777, 0o600);
  const raw = await readFile(authorPath, "utf8");
  assert.doesNotMatch(raw, /sk-secret-provider-token-999|Bearer/);
  const sm = pi.SessionManager.open(authorPath, w.sessionDir);
  const attempts = sm.getEntries().filter(e => e.type === "custom" && e.customType === "model_attempt");
  assert.equal(attempts.length, 1);
  assert.ok(attempts[0].type === "custom");
  assert.equal((attempts[0].data as { error_kind: string }).error_kind, "provider_error");
  const assistants = sm.buildSessionContext().messages.filter(m => m.role === "assistant");
  assert.equal(assistants.length, 1);
  assert.equal(assistants[0].errorMessage, "provider_error");
});

test("check refuses an unpinned, replaced or mixed installation before model resolution", async (t) => {
  const scope = await mkdtemp(join(tmpdir(), "mixed-"));
  t.after(() => rm(scope, { recursive: true, force: true }));
  const env = { PI_AGENT_DIR: scope, OPENAI_API_KEY: "offline-test" };
  for (const PI_EXPECTED_VERSION of [undefined, "wrong"]) {
    const result = await runCheck(profilePath, { ...env, PI_EXPECTED_VERSION });
    assert.equal(result.code, 2);
    assert.equal(result.stdout, "");
    assert.match(result.stderr, /PI_EXPECTED_VERSION|expected version/);
  }
  for (const name of ["pi-coding-agent", "pi-agent-core", "pi-ai", "pi-mcp"]) {
    await symlink(join(dirname(pi.base), name), join(scope, name), "dir");
  }
  const schema = join(scope, "pi-schema");
  await mkdir(join(schema, "dist"), { recursive: true });
  await writeFile(join(schema, "package.json"), JSON.stringify({ name: "@earendil-works/pi-schema", version: "wrong" }));
  await writeFile(join(schema, "dist/index.js"), 'throw Error("must not import");');
  const mixed = await runCheck(profilePath, { ...env, PI_RUNTIME: join(scope, "pi-coding-agent") });
  assert.equal(mixed.code, 2);
  assert.match(mixed.stderr, /pi-schema: expected version/);
});
