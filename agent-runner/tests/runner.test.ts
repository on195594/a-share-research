import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { PassThrough } from "node:stream";
import { after, test } from "node:test";
import { setImmediate } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import type { StreamFn } from "@earendil-works/pi-agent-core";
import type { AssistantMessage, JsonObject, Message } from "@earendil-works/pi-ai";
import type { McpClient } from "@earendil-works/pi-mcp";
import type * as McpTesting from "@earendil-works/pi-mcp/testing";
import { runComparisons } from "../batch.ts";
import { withWorker } from "../main.ts";
import { readProfile, sha256 } from "../profile.ts";
import type { Profile } from "../profile.ts";
import { runResearch } from "../research.ts";
import { createRuntime, loadPi, resolveModels } from "../runtime.ts";

const pi = await loadPi();
const mcpTesting: typeof McpTesting = await import(pathToFileURL(join(dirname(pi.base), "pi-mcp/dist/testing/index.js")).href);
const dir = await mkdtemp(join(tmpdir(), "agent-runner-"));
after(() => rm(dir, { recursive: true, force: true }));
const profilePath = join(dir, "profile.json");
const config = { provider: "openai", model: "gpt-4o", reasoning: "medium", max_tokens: 4000 };
const limits = { model_calls: 30, run_seconds: 60, model_call_seconds: 10,
  acquisition_seconds: 45, acquisition_rounds: 24, fetch_calls: 48, explore_tool_calls: 120,
  repair_extra_tool_calls: 48, draft_call_reserve: 4, no_progress_rounds: 2, review_rounds: 3,
  review_format_corrections: 1, full_rewrites_per_invalid_patch: 1,
  capital_decision_attempts: 4, capital_research_requests: 2 };
await writeFile(profilePath, JSON.stringify({
  roles: { author: config, reviewer: { ...config, model: "gpt-4o-mini" } },
  role_for: { explore: "author", compose: "author", repair: "author", review: "reviewer",
    capital_decide: "author" },
  limits, rationale: Object.fromEntries(Object.keys(limits).map(key => [key, "test limit"])),
}));
const profile = await readProfile(profilePath, pi.schema);
const runtime = await createRuntime({ ...pi, agentDir: dir });
const models = await resolveModels(pi, runtime, profile);
after(() => runtime.settleCredentialWrites());
const usage = { input: 7, output: 3, totalTokens: 10, cacheRead: 0, cacheWrite: 0,
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } };
const controls = ["submit_draft", "submit_patch", "review_decide", "record_call"];
const evidence = ["calculate", "macro", "peers"];
const review = { status: "review", binding: { version: 1 }, draft: { title: "bound draft" },
  system_prompt: "reviewer instructions", prompt: "review material program value" };
const repair = { status: "repair", problems: ["resolve this issue"], indexed_draft: { "answer[0]": "original" },
  system_prompt: "repair instructions", prompt: "resolve this issue answer[0] refreshed material program value" };
const done = { status: "complete", problems: [] };
const rejected = { error: "field rejected" };

interface Request { model: string; messages: Message[]; tools: string[] }
type Turn = string[] | { text: string } | { error: string } | { waitForAbort: true };

function fakeStream(turns: Turn[], requests: Request[]): StreamFn {
  return (model, context, options) => {
    const turn = turns[requests.length];
    requests.push({ model: model.id, messages: structuredClone(context.messages),
      tools: pi.ai.getCurrentTools(context.messages).map(t => t.name).sort() });
    if (!turn) throw Error("Unexpected extra model request");
    const error = "error" in turn ? turn.error : undefined;
    const stopReason = Array.isArray(turn) ? "toolUse" : error === undefined ? "stop" : "error";
    const message: AssistantMessage = { ...pi.ai.fauxAssistantMessage(Array.isArray(turn)
      ? turn.map((name, i) => pi.ai.fauxToolCall(name, {}, { id: `c${requests.length}-${i}` }))
      : "text" in turn ? turn.text : [], { stopReason, errorMessage: error }),
      api: model.api, provider: model.provider, model: model.id, usage };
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
  replay?: boolean; auditError?: boolean; budget?: number; remainingMs?: number; memory?: boolean; context?: JsonObject;
  profile?: Profile;
};

type RpcRequest = { id?: number; method: string; params?: any };

async function overPipe(respond: (request: RpcRequest) => Promise<object | undefined>,
                        work: (client: McpClient) => Promise<void>, events: string[]) {
  const input = new PassThrough(), output = new PassThrough();
  const server = (async () => {
    for await (const line of createInterface({ input: output })) {
      const response = await respond(JSON.parse(line));
      if (response) input.write(JSON.stringify(response) + "\n");
    }
    events.push("closed");
  })();
  try {
    await withWorker(pi, input, output, work, 60_000);
  } finally {
    await server;
  }
}

function worker(turns: Turn[], reply: (name: string) => object, options: WorkerOptions = {}) {
  const events: string[] = [], requests: Request[] = [], audits: JsonObject[] = [];
  const modelErrors: JsonObject[] = [];
  async function respond({ id, method, params }: RpcRequest) {
    if (id === undefined) return;
    let result;
    if (method === "initialize") {
      result = { protocolVersion: params.protocolVersion, capabilities: { tools: {}, resources: {} },
        serverInfo: { name: "test-worker", version: "1" } };
    } else if (method === "resources/read") {
      assert.equal(params.uri, "research://run/context");
      result = { contents: [{ uri: params.uri, text: JSON.stringify({ run_id: 1, question: "initial question",
        system_prompt: "author instructions", prompt: "initial question initial material", output_schema: "test report fields",
        remaining_ms: options.remainingMs ?? 60_000, effective_model_call_limit: options.budget ?? 30, mode: options.replay ? "replay" : "run",
        profile_sha256: (options.profile ?? profile).sha256, ...options.context }) }] };
    } else if (method === "tools/list") {
      result = { tools: [...controls, ...(options.replay ? [] : evidence)].map(name =>
        ({ name, description: name, inputSchema: { type: "object", properties: {} } })) };
    } else if (method === "research/acquisition_stop") {
      events.push(params.reason);
      result = {};
    } else if (method === "research/model_error") {
      modelErrors.push(params);
      events.push(method);
      result = {};
    } else {
      assert.equal(method, "tools/call");
      const name = params.name;
      events.push(name);
      let data;
      if (name === "record_call") {
        await setImmediate();
        audits.push(params.arguments);
        events.push("audit settled");
        data = options.auditError ? rejected : { call_id: audits.length };
      } else {
        data = reply(name);
      }
      result = { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data, isError: "error" in data };
    }
    return { jsonrpc: "2.0" as const, id, result };
  }
  const research = (client: McpClient) => runResearch(client, pi, models, options.profile ?? profile,
    fakeStream(turns, requests), 1);
  async function inMemory() {
    const pair = mcpTesting.createInMemoryTransportPair();
    let queue = Promise.resolve();
    pair.server.onMessage(message => {
      queue = queue.then(async () => {
        const response = await respond(message as Parameters<typeof respond>[0]);
        if (response) await pair.server.send(response);
      });
    });
    pair.server.onClose(() => events.push("closed"));
    await pair.server.start();
    const client = new pi.mcp.McpClient({ name: "a-share-agent-runner", version: "1", requestTimeoutMs: 60_000 });
    await client.connect(pair.client);
    try {
      await research(client);
    } finally {
      await client.close();
      await queue;
    }
  }
  return { events, requests, audits, modelErrors, run: options.memory ? inMemory : () => overPipe(respond, research, events) };
}

test("the profile schema accepts the shipped profile and rejects unsafe or undeclared values", async () => {
  const shipped = await readProfile("a_share_research/model_profile.json", pi.schema);
  assert.ok(shipped.rationale.model_calls);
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
  assert.equal((await read(p => { p.limits.review_format_corrections = 0; })).limits.review_format_corrections, 0);
  for (const edit of [
    (p: any) => { p.limits.model_calls = Number.MAX_SAFE_INTEGER + 1; },
    (p: any) => { p.limits.fetch_calls = 0; },
    (p: any) => { p.roles.author.max_tokens = 1.5; },
    (p: any) => { p.roles.reviewer.reasoning = "extreme"; },
    (p: any) => { p.role_for.review = "owner"; },
    (p: any) => { p.rationale = { ...p.rationale, model_calls: "" }; },
    (p: any) => { delete p.rationale; },
    (p: any) => { delete p.rationale.fetch_calls; },
    (p: any) => { p.rationale.unknown_limit = "undeclared"; },
    (p: any) => { p.extra = true; },
  ]) await assert.rejects(read(edit), { code: 2, message: /^Invalid profile \// });
});

test("whole evidence rounds change the tools declared to the model and executed by the worker", async () => {
  let reads = 0;
  const w = worker([["macro", "calculate"], ["macro", "calculate"], ["macro", "calculate"],
    ["macro", "submit_draft"], ["review_decide"]], name => {
    if (name === "submit_draft") return review;
    if (name === "review_decide") return done;
    return { result: "evidence", charged: true, evidence_delta: ++reads === 2 ? 1 : 0 };
  });
  await w.run();
  const full = [...evidence, "submit_draft"].sort();
  assert.deepEqual(w.requests.map(r => r.tools), [full, full, full, ["submit_draft"], ["review_decide"]]);
  const [system, user] = w.requests[0].messages;
  assert.equal(system.role, "system");
  assert.equal(system.content, "author instructions");
  assert.deepEqual(system.toolsAdded?.map(t => t.name).sort(), full);
  assert.deepEqual(user, { role: "user", content: [{ type: "text", text: "initial question initial material" }],
    timestamp: user.timestamp });
  // Later rounds extend the same prefix; the exhausted evidence tools leave through one declared delta.
  for (const [i, request] of w.requests.slice(1, 4).entries()) {
    assert.deepEqual(request.messages.slice(0, w.requests[i].messages.length), w.requests[i].messages);
  }
  const deltas = w.requests[3].messages.filter(m => m.role === "system").slice(1);
  assert.deepEqual(deltas.map(m => [m.content, m.toolsAdded, m.toolsRemoved?.map(t => t.name).sort()]),
    [["", undefined, evidence.slice().sort()]]);
  assert.equal(reads, 6);
  assert.equal(w.events.filter(e => e === "no_new_evidence").length, 1);
  for (const [i, audit] of w.audits.entries()) {
    assert.deepEqual(audit.messages, JSON.parse(JSON.stringify(w.requests[i].messages)));
    assert.deepEqual((audit.tools as JsonObject[]).map(t => t.name).sort(), w.requests[i].tools);
    assert.deepEqual(audit.usage, usage);
  }
});

test("nested review seals mixed batches; repair and the next review start with fresh material", async () => {
  let decisions = 0;
  const w = worker([
    ["peers"], ["calculate", "submit_draft", "macro"], ["review_decide"], ["review_decide", "review_decide"],
    ["submit_patch"], ["submit_draft", "calculate"], ["review_decide"],
  ], name => {
    if (name === "submit_draft") return review;
    if (name === "submit_patch") return rejected;
    if (name === "review_decide") return [rejected, repair, done][decisions++];
    return { result: "author-only tool output", evidence_delta: 1, charged: true };
  });
  await w.run();
  const full = [...evidence, "submit_draft"].sort();
  assert.deepEqual(w.requests.map(r => r.tools), [full, full, ["review_decide"], ["review_decide"],
    ["calculate", "macro", "submit_patch"], ["calculate", "macro", "submit_draft"], ["review_decide"]]);
  assert.deepEqual(w.audits.map(a => a.step), ["explore", "explore", "review", "review", "repair", "repair", "review"]);
  assert.deepEqual(w.requests.map(r => r.model), w.audits.map(a => a.step === "review" ? "gpt-4o-mini" : "gpt-4o"));
  for (const [i, input] of [[2, review], [4, repair], [6, review]] as const) {
    const messages = w.requests[i].messages;
    assert.deepEqual(messages.map(m => m.role), ["system", "user"]);
    assert.equal(messages[0].role === "system" && messages[0].content, input.system_prompt);
    assert.deepEqual(messages[0].role === "system" && messages[0].toolsAdded?.map(t => t.name).sort(), w.requests[i].tools);
    assert.deepEqual(messages[1].content, [{ type: "text", text: input.prompt }]);
    assert.doesNotMatch(JSON.stringify(messages), /author-only tool output|initial material|author instructions/);
  }
  // A correction is steered into the next turn, after the loadout change it causes is declared.
  const correction = (i: number) => w.requests[i].messages.slice(w.requests[i - 1].messages.length + 1);
  assert.deepEqual(correction(3).map(m => [m.role, m.content]),
    [["toolResult", w.requests[3].messages.at(-2)!.content], ["user", "请用 review_decide 提交完整、有效的本轮决议。"]]);
  const rewrite = correction(5);
  assert.deepEqual(rewrite.map(m => m.role), ["toolResult", "system", "user"]);
  assert.deepEqual(rewrite[1].role === "system" && [rewrite[1].toolsAdded?.map(t => t.name), rewrite[1].toolsRemoved?.map(t => t.name)],
    [["submit_draft"], ["submit_patch"]]);
  assert.equal(rewrite[2].content, "补丁无效，请用 submit_draft 提交一份完整修订稿。\ntest report fields");
  const repairInput = JSON.stringify(w.requests[4].messages);
  for (const text of ["resolve this issue", "answer[0]", "refreshed material", "program value"]) assert.ok(repairInput.includes(text));
  assert.deepEqual(w.events.filter(x => !["record_call", "audit settled"].includes(x)),
    ["peers", "calculate", "submit_draft", "review_decide", "review_decide", "submit_patch", "submit_draft", "review_decide", "closed"]);
  assert.deepEqual(w.events.slice(-4), ["record_call", "audit settled", "review_decide", "closed"]);
});

test("a batch admits one submission attempt and no evidence fetch past its limit", async () => {
  const limited = join(dir, "fetch-limit.json");
  const copy = JSON.parse(await readFile(profilePath, "utf8"));
  copy.limits.fetch_calls = 1;
  await writeFile(limited, JSON.stringify(copy));
  const oneFetch = await readProfile(limited, pi.schema);
  await rm(limited);
  let drafts = 0;
  const w = worker([["macro", "peers", "calculate", "submit_draft", "submit_draft"], ["submit_draft"], ["review_decide"]],
    name => {
      if (name === "submit_draft") return drafts++ ? review : rejected;
      if (name === "review_decide") return done;
      return { result: "evidence", charged: true, evidence_delta: 1 };
    }, { profile: oneFetch, memory: true });
  await w.run();
  assert.deepEqual(w.events.filter(x => !["record_call", "audit settled"].includes(x)),
    ["macro", "fetch_limit", "calculate", "submit_draft", "submit_draft", "review_decide", "closed"]);
  const results = w.requests[1].messages.filter(m => m.role === "toolResult");
  assert.deepEqual(results.map(m => [m.toolName, m.isError, m.content]), [
    ["macro", false, [{ type: "text", text: JSON.stringify({ result: "evidence", charged: true, evidence_delta: 1 }) }]],
    ["peers", true, [{ type: "text", text: "本项取证已到上限，请用已有资料完成提交。" }]],
    ["calculate", false, [{ type: "text", text: JSON.stringify({ result: "evidence", charged: true, evidence_delta: 1 }) }]],
    ["submit_draft", true, [{ type: "text", text: JSON.stringify(rejected) }]],
    ["submit_draft", true, [{ type: "text", text: "该次提交已处理，本批后续调用已关闭。" }]],
  ]);
  assert.deepEqual(w.requests.map(r => r.tools), [[...evidence, "submit_draft"].sort(), ["calculate", "submit_draft"],
    ["review_decide"]]);
});

test("replay submits the frozen draft and stops after the configured review correction", async () => {
  const w = worker([["submit_draft"], ["review_decide"], ["review_decide"]], name => name === "submit_draft" ? review : rejected, { replay: true });
  await w.run();
  assert.deepEqual(w.audits.map(a => a.step), ["compose", "review", "review"]);
  assert.deepEqual(w.requests.map(r => r.tools), [["submit_draft"], ["review_decide"], ["review_decide"]]);
});

test("the in-memory MCP transport carries the same worker protocol as the stdio pipe", async () => {
  const runs = [];
  for (const memory of [false, true]) {
    const w = worker([["submit_draft"], ["review_decide"]], name => name === "submit_draft" ? review : done,
      { replay: true, memory });
    await w.run();
    runs.push({ events: w.events, steps: w.audits.map(a => a.step), tools: w.requests.map(r => r.tools) });
  }
  assert.deepEqual(runs[1], runs[0]);
  assert.deepEqual(runs[0].events, ["record_call", "audit settled", "submit_draft", "record_call", "audit settled",
    "review_decide", "closed"]);
});

test("each provider attempt is charged to the call budget and audited before a transient error retries", async () => {
  const turns = (): Turn[] => [{ error: "Connection closed." }, ["submit_draft"], ["review_decide"]];
  const reply = (name: string) => name === "submit_draft" ? review : done;
  const attempts = (w: ReturnType<typeof worker>) =>
    w.audits.map(a => [a.step, a.error_kind, ((a.identity as JsonObject).parameters as JsonObject).attempt]);
  const transient = worker(turns(), reply, { budget: 3, replay: true, memory: true });
  await transient.run();
  assert.equal(transient.requests.length, 3);
  assert.deepEqual(transient.requests[1].messages, transient.requests[0].messages);
  assert.deepEqual(attempts(transient), [["compose", "provider_error", 1], ["compose", null, 2], ["review", null, 1]]);
  assert.deepEqual(transient.audits.map(a => a.usage), [usage, usage, usage]);
  assert.deepEqual(transient.audits.map(a => a.response === null), [true, false, false]);
  // The retry spent the call the required review needed.
  const spent = worker(turns(), reply, { budget: 2, replay: true, memory: true });
  await assert.rejects(spent.run, { code: 4 });
  assert.equal(spent.requests.length, 2);
  const unpaid = worker(turns(), reply, { budget: 1, memory: true });
  await assert.rejects(unpaid.run, { code: 3, message: "provider_error" });
  assert.equal(unpaid.requests.length, 1);
  assert.deepEqual(attempts(unpaid), [["explore", "provider_error", 1]]);
  const fatal = worker([{ error: "private vendor detail" }, ["submit_draft"]], () => done, { memory: true });
  await assert.rejects(fatal.run, { code: 3, message: "provider_error" });
  assert.equal(fatal.requests.length, 1);
  assert.deepEqual(attempts(fatal), [["explore", "provider_error", 1]]);
});

test("evidence retries spend only calls above the draft reserve", async () => {
  for (const [budget, attemptCount] of [[5, 1], [6, 2]]) {
    const w = worker([{ error: "Connection closed." }, { error: "Connection closed." }], () => done,
      { budget, memory: true });
    await assert.rejects(w.run, { code: 3, message: "provider_error" });
    assert.equal(w.requests.length, attemptCount);
    assert.ok(w.requests[0].tools.includes("macro"));
    assert.deepEqual(w.audits.map(audit => audit.error_kind), Array(attemptCount).fill("provider_error"));
  }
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
    [30, "different author instructions", "first user question"],
    [limits.draft_call_reserve, "author instructions", "first user question"],
  ] as const) {
    const w = worker([["submit_draft"]], () => done, { budget, context: { system_prompt, prompt }, memory: true });
    await w.run();
    ids.push(auditedSessionId(w.audits[0]));
  }
  assert.match(ids[0], /^[a-f0-9]{32}$/);
  assert.equal(ids[0], ids[1]);
  assert.notEqual(ids[0], ids[2]);
  assert.notEqual(ids[0], ids[3]);
});

test("audit rejection and provider errors end the process path before any tool side effect", async () => {
  const audit = worker([["submit_draft"]], () => done, { auditError: true });
  await assert.rejects(audit.run, { code: 1 });
  assert.deepEqual(audit.events, ["record_call", "audit settled", "closed"]);
  const provider = worker([{ error: "private vendor detail" }], () => done);
  await assert.rejects(provider.run, { code: 3, message: "provider_error" });
  assert.deepEqual(provider.events, audit.events);
  assert.equal(provider.audits[0].error_kind, "provider_error");
  assert.equal(provider.audits[0].response, null);
  assert.doesNotMatch(JSON.stringify(provider.audits), /private vendor detail/);
});

test("the run deadline aborts the active model and records its final usage", async () => {
  const w = worker([{ waitForAbort: true }], () => done, { remainingMs: 80 });
  await assert.rejects(w.run, { code: 3, message: "timeout" });
  assert.equal(w.audits[0].stop_reason, "aborted");
  assert.equal(w.requests.length, 1);
  assert.deepEqual(w.audits[0].usage, usage);
  assert.deepEqual(w.events, ["record_call", "audit settled", "closed"]);
});

test("the effective budget reserves submission and distinguishes an unreviewed draft from a failed check", async () => {
  const insufficient = worker([["submit_draft"]], () => review, { budget: 1 });
  await assert.rejects(insufficient.run, { code: 4 });
  assert.deepEqual(insufficient.requests.map(r => r.tools), [["submit_draft"]]);
  const mechanical = worker([["submit_draft"]], () => repair, { budget: 1 });
  await mechanical.run();
  assert.deepEqual(mechanical.requests.map(r => r.tools), [["submit_draft"]]);
});

test("review_rounds counts independent reviews, not drafts the mechanical check sent back", async () => {
  // Runs 154, 163, 231 and 275 ended after one review when a check failure used up a round.
  const patches = [review, repair, review, review];
  const w = worker([["submit_draft"], ["submit_patch"], ["review_decide"], ["submit_patch"], ["submit_patch"],
    ["review_decide"], ["submit_patch"], ["review_decide"]], name => {
    if (name === "submit_draft") return repair;
    if (name === "submit_patch") return patches.shift()!;
    return repair;
  });
  await w.run();
  assert.deepEqual(w.audits.map(a => a.step),
    ["explore", "repair", "review", "repair", "repair", "review", "repair", "review"]);
});

test("every worker prompt must carry non-empty instructions", async () => {
  const context = worker([], () => done, { context: { system_prompt: "" }, memory: true });
  await assert.rejects(context.run, { code: 2 });
  assert.equal(context.requests.length, 0);
  const receipt = worker([["submit_draft"]], () => ({ ...review, system_prompt: undefined }), { memory: true });
  await assert.rejects(receipt.run, { code: 1 });
  assert.deepEqual(receipt.events, ["record_call", "audit settled", "submit_draft", "closed"]);
});

const task = { status: "task", task_id: 1, task: "capital_decide", tool: "submit_proposal",
  system_prompt: "capital instructions", prompt: "frozen materials", profile_sha256: profile.sha256,
  max_attempts: 4, remaining_ms: 60_000 };

function capitalWorker(turns: Turn[], {
  tasks = [task] as object[],
  rejectFirstSubmit = false,
  evaluateReply = (() => ({ legs: [], comparison: {} })) as (callNumber: number) => object,
  auditError = false,
} = {}) {
  const events: string[] = [], requests: Request[] = [], audits: JsonObject[] = [];
  const tools = ["next_comparison", "record_call", "evaluate_legs", "submit_proposal"];
  let taskIndex = 0, attempt = 0, submissions = 0, evaluations = 0;
  async function respond({ id, method, params }: RpcRequest) {
    if (id === undefined) return;
    let result;
    if (method === "initialize") {
      result = { protocolVersion: params.protocolVersion, capabilities: { tools: {} },
        serverInfo: { name: "test-capital-worker", version: "1" } };
    } else if (method === "tools/list") {
      result = { tools: tools.map(name => ({ name, description: name,
        inputSchema: { type: "object", properties: {}, additionalProperties: false } })) };
    } else {
      assert.equal(method, "tools/call");
      const name = params.name;
      events.push(name);
      let data;
      if (name === "next_comparison") {
        attempt = 0;
        data = tasks[taskIndex++] ?? { status: "done" };
      } else if (name === "record_call") {
        await setImmediate();
        audits.push(params.arguments);
        events.push("audit settled");
        data = auditError ? rejected : { attempt: ++attempt };
      } else if (name === "evaluate_legs") {
        data = evaluateReply(++evaluations);
      } else {
        assert.ok(tools.includes(name));
        data = ++submissions === 1 && rejectFirstSubmit ? rejected : { status: "accepted" };
      }
      result = { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data, isError: "error" in data };
    }
    return { jsonrpc: "2.0", id, result };
  }
  const work = (client: McpClient) => runComparisons(client, pi, models, profile, fakeStream(turns, requests), 1);
  return { events, requests, audits, run: () => overPipe(respond, work, events) };
}

test("capital corrections keep the frozen materials and expose evaluate_legs and submit_proposal", async () => {
  const w = capitalWorker([[task.tool], [task.tool]], { rejectFirstSubmit: true });
  await w.run();
  assert.deepEqual(w.requests.map(r => r.tools), [["evaluate_legs", task.tool], ["evaluate_legs", task.tool]]);
  assert.deepEqual(w.requests[1].messages.slice(0, 2), w.requests[0].messages);
  assert.equal(w.requests[1].messages.at(-1)!.role, "toolResult");
  assert.deepEqual(w.audits.map(a => a.step), [task.task, task.task]);
});

test("capital supports multi-turn evaluate_legs, error recovery, and seals on accepted submit_proposal", async () => {
  // Multi-turn evaluate_legs -> error recovery -> evaluate_legs + submit_proposal -> sealed blocks trailing calls.
  const w = capitalWorker(
    [["evaluate_legs"], ["evaluate_legs"], ["submit_proposal", "evaluate_legs"], ["evaluate_legs", "submit_proposal"]],
    {
      evaluateReply: n => n === 1 ? { error: "invalid leg code" } : { legs: [{ status: "executable" }] },
      rejectFirstSubmit: true,
    },
  );
  await w.run();
  assert.equal(w.requests.length, 4);
  assert.deepEqual(w.audits.map(a => a.step), Array(4).fill(task.task));
  assert.deepEqual(w.events.filter(e => !["record_call", "audit settled"].includes(e)), [
    "next_comparison",
    "evaluate_legs",
    "evaluate_legs",
    "submit_proposal",
    "evaluate_legs",
    "evaluate_legs",
    "submit_proposal",
    "next_comparison",
    "closed",
  ]);
  const results = w.requests[3].messages.filter(m => m.role === "toolResult");
  assert.deepEqual(results.map(m => [m.toolName, m.isError]), [
    ["evaluate_legs", true],
    ["evaluate_legs", false],
    ["submit_proposal", true],
    ["evaluate_legs", false],
  ]);

  // Once submit_proposal succeeds, sealed terminates the turn and prevents any trailing tool calls.
  const sealed = capitalWorker([[task.tool, "evaluate_legs", task.tool]]);
  await sealed.run();
  assert.equal(sealed.requests.length, 1);
  assert.deepEqual(sealed.events.filter(e => !["record_call", "audit settled"].includes(e)), [
    "next_comparison",
    task.tool,
    "next_comparison",
    "closed",
  ]);

  // Penultimate attempt calling only evaluate_legs steers the final attempt to call submit_proposal directly.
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
  assert.match(String(lastTurnMsgs.at(-1)!.content), /下一次为最后一次调用.*submit_proposal/);
});

test("capital stops with a protocol error on audit rejection or an invalid task", async () => {
  const rejected = capitalWorker([[task.tool]], { auditError: true });
  await assert.rejects(rejected.run, { code: 1, message: "record_call failed" });
  assert.deepEqual(rejected.events, ["next_comparison", "record_call", "audit settled", "closed"]);

  const invalid = capitalWorker([], { tasks: [{ ...task, system_prompt: "" }] });
  await assert.rejects(invalid.run, { code: 1, message: "Invalid comparison task" });
  assert.deepEqual(invalid.events, ["next_comparison", "closed"]);
});

test("PI_RUNTIME accepts a release root and loads all sibling packages", async (t) => {
  const release = await mkdtemp(join(tmpdir(), "pi-release-"));
  t.after(() => rm(release, { recursive: true, force: true }));
  const modules = join(release, "node_modules");
  await mkdir(modules);
  await symlink(dirname(pi.base), join(modules, "@earendil-works"), "dir");
  const previous = process.env.PI_RUNTIME;
  process.env.PI_RUNTIME = release;
  t.after(() => {
    if (previous === undefined) delete process.env.PI_RUNTIME;
    else process.env.PI_RUNTIME = previous;
  });

  const loaded = await loadPi();
  assert.equal(loaded.base, join(modules, "@earendil-works/pi-coding-agent"));
  for (const name of ["codingAgent", "core", "ai", "mcp", "schema"] as const) {
    assert.equal(loaded[name], pi[name]);
  }
});

test("custom reviewer model resolves through PI_EXTENSION and audits extension sha256", async (t) => {
  const extDir = await mkdtemp(join(tmpdir(), "pi-ext-"));
  t.after(() => rm(extDir, { recursive: true, force: true }));
  const extension = join(extDir, "provider.mjs");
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
  const prevOpenAi = process.env.OPENAI_API_KEY;
  const prevOffline = process.env.OFFLINE_KEY;
  process.env.PI_EXTENSION = extension;
  process.env.OPENAI_API_KEY = "offline-test";
  process.env.OFFLINE_KEY = "offline-test";
  t.after(() => {
    for (const [key, value] of [["PI_EXTENSION", prevExt], ["OPENAI_API_KEY", prevOpenAi], ["OFFLINE_KEY", prevOffline]] as const) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });

  const extRuntime = await createRuntime({ ...pi, agentDir: extDir });
  t.after(() => extRuntime.settleCredentialWrites());
  const resolved = await resolveModels(pi, extRuntime, extProfile, { roles: ["author", "reviewer"], checkAuth: true });
  assert.equal(resolved.author!.model.id, models.author!.model.id);
  assert.equal(resolved.author!.model_source, "catalog");
  assert.equal(resolved.author!.extension, null);
  assert.equal(resolved.reviewer!.model.id, "offline-review");
  assert.equal(resolved.reviewer!.model_source, "extension");
  assert.equal(resolved.reviewer!.extension!.sha256, sha256(await readFile(extension)));

  // Audit records emitted during review carry the resolved extension source and SHA.
  const audits: JsonObject[] = [];
  const requests: Request[] = [];
  const events: string[] = [];
  const tools = [...controls, ...evidence];
  const runContext = {
    run_id: 1, mode: "run", effective_model_call_limit: 10, remaining_ms: 60_000,
    profile_sha256: extProfile.sha256, system_prompt: "author", prompt: "research", output_schema: "{}",
  };
  await overPipe(async ({ id, method, params }) => {
    if (id === undefined) return;
    if (method === "initialize") return { jsonrpc: "2.0", id, result: { protocolVersion: params.protocolVersion, capabilities: { tools: {}, resources: {} }, serverInfo: { name: "ext-test", version: "1" } } };
    if (method === "resources/read") return { jsonrpc: "2.0", id, result: { contents: [{ uri: params.uri, text: JSON.stringify(runContext) }] } };
    if (method === "tools/list") return { jsonrpc: "2.0", id, result: { tools: tools.map(name => ({ name, description: name, inputSchema: { type: "object", properties: {}, additionalProperties: false } })) } };
    if (method === "tools/call") {
      const data = params.name === "record_call" ? (audits.push(params.arguments), { call_id: audits.length })
        : params.name === "submit_draft" ? review : done;
      return { jsonrpc: "2.0", id, result: { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data, isError: false } };
    }
  }, client => runResearch(client, pi, resolved, extProfile, fakeStream([["submit_draft"], ["review_decide"]], requests), 1), events);
  const reviewAudit = audits.find(a => a.step === "review") as { identity: { model_source: string; extension: { sha256: string } } };
  assert.equal(reviewAudit.identity.model_source, "extension");
  assert.equal(reviewAudit.identity.extension.sha256, sha256(await readFile(extension)));
});

async function runCliWithMcp(args: string[], env: Record<string, string | undefined>,
                             respond: (request: RpcRequest) => object | undefined) {
  const child = spawn(process.execPath, ["agent-runner/main.ts", ...args], {
    stdio: ["pipe", "pipe", "pipe"],
    env: { PATH: process.env.PATH, PI_RUNTIME: pi.base, ...env },
  });
  let stderr = "";
  child.stderr.on("data", chunk => { stderr += chunk.toString("utf8"); });
  const rl = createInterface({ input: child.stdout });
  rl.on("line", line => {
    const response = respond(JSON.parse(line));
    if (response) child.stdin.write(JSON.stringify(response) + "\n");
  });
  const code = await new Promise<number | null>((resolve, reject) => {
    child.on("error", reject);
    child.on("close", resolve);
  });
  return { code, stderr };
}

test("capital mode resolves only author and ignores a broken reviewer; bad model or missing credentials name role and model", async (t) => {
  const cliDir = await mkdtemp(join(tmpdir(), "pi-cli-"));
  t.after(() => rm(cliDir, { recursive: true, force: true }));
  const brokenReviewerPath = join(cliDir, "broken-reviewer.json");
  const brokenReviewer = JSON.parse(await readFile(profilePath, "utf8"));
  brokenReviewer.roles.reviewer = { ...config, provider: "broken-provider", model: "no-such-reviewer" };
  await writeFile(brokenReviewerPath, JSON.stringify(brokenReviewer));

  const capitalResponder = ({ id, method, params }: RpcRequest) => {
    if (id === undefined) return;
    if (method === "initialize") return { jsonrpc: "2.0", id, result: { protocolVersion: params.protocolVersion, capabilities: { tools: {} }, serverInfo: { name: "cli-test", version: "1" } } };
    if (method === "tools/list") return { jsonrpc: "2.0", id, result: { tools: [{ name: "next_comparison", description: "next", inputSchema: { type: "object", properties: {} } }] } };
    if (method === "tools/call") return { jsonrpc: "2.0", id, result: { content: [{ type: "text", text: '{"status":"done"}' }], structuredContent: { status: "done" }, isError: false } };
  };

  // Capital decision uses only author -> broken reviewer must NOT block it.
  const capitalOk = await runCliWithMcp(
    ["capital", "--task-id", "1", "--profile", brokenReviewerPath],
    { PI_AGENT_DIR: cliDir, OPENAI_API_KEY: "offline-test" },
    capitalResponder,
  );
  assert.equal(capitalOk.code, 0, capitalOk.stderr);

  // Research mode DOES use reviewer -> exits 2 naming role, model and reason.
  const researchBad = await runCliWithMcp(
    ["run", "--run-id", "1", "--profile", brokenReviewerPath],
    { PI_AGENT_DIR: cliDir, OPENAI_API_KEY: "offline-test" },
    capitalResponder,
  );
  assert.equal(researchBad.code, 2);
  assert.match(researchBad.stderr, /reviewer/);
  assert.match(researchBad.stderr, /broken-provider\/no-such-reviewer/);

  // Missing credentials on the role used by capital -> exits 2 naming role, model and reason.
  const missingCreds = await runCliWithMcp(
    ["capital", "--task-id", "1", "--profile", brokenReviewerPath],
    { PI_AGENT_DIR: cliDir },
    capitalResponder,
  );
  assert.equal(missingCreds.code, 2);
  assert.match(missingCreds.stderr, /author/);
  assert.match(missingCreds.stderr, /openai\/gpt-4o/);
  assert.match(missingCreds.stderr, /No configured credentials/);
});
